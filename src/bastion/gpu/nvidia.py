"""NVIDIA GPU backend — queries nvidia-smi for GPU health metrics.

All queries use async subprocess with configurable
timeouts and graceful fallbacks.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
from collections import deque
from dataclasses import dataclass
from enum import StrEnum

from bastion.models import GPUReading, GPUStatus

logger = logging.getLogger(__name__)

# Fixed throttle-reason vocabulary (spec 5.1).  The ``clocks_throttle_reasons.*``
# boolean columns are queried in this order; the Prometheus counter stays bounded
# because any future backend maps its vendor reasons onto this same set.
_THROTTLE_REASONS: tuple[str, ...] = (
    "sw_thermal_slowdown",   # clocks_throttle_reasons.sw_thermal_slowdown
    "hw_thermal_slowdown",   # clocks_throttle_reasons.hw_thermal_slowdown
    "hw_power_brake_slowdown",  # clocks_throttle_reasons.hw_power_brake_slowdown
    "sw_power_cap_slowdown",  # clocks_throttle_reasons.sw_power_cap
    "gpu_idle",              # clocks_throttle_reasons.gpu_idle
)

# Matches a kernel ``NVRM: Xid (PCI:0000:01:00): 79, ...`` line.  The Xid literal
# lives only inside this backend (Constraint #7c).  Group 1 is the device tag,
# group 2 the numeric code.
_XID_RE = re.compile(r"NVRM:\s*Xid\s*\(([^)]*)\)\s*:?\s*(\d+)")

# nvidia-smi output when the driver files on disk are newer than the loaded
# kernel module (an apt upgrade without a reboot).  The usual text is
# "Failed to initialize NVML: Driver/library version mismatch"; some errors go
# to stdout rather than stderr, so both are searched.  Not yet confirmed against
# a live capture: the one saved report of a real mismatch (2026-11-09) holds
# only the kernel's "NVRM: API mismatch" journal lines, not nvidia-smi's output.
_DRIVER_MISMATCH_RE = re.compile(r"version mismatch", re.IGNORECASE)

# How long to wait for a killed, hung nvidia-smi or dmesg to exit (_kill_hung).
_KILL_WAIT_SECONDS = 2.0

# Bound on the rising-edge dedup memory (spec 4.3 / constraint #1): the dedup set
# derives from this bounded deque so long uptime cannot grow it.
_RECENT_XIDS_MAXLEN = 20


# The status query's columns. The first five are the safety fields: the ones the
# limits are checked against.
_SAFETY_FIELDS: tuple[str, ...] = (
    "temperature.gpu", "memory.used", "memory.free", "memory.total", "power.draw",
)
_EXTRA_FIELDS: tuple[str, ...] = (
    "utilization.gpu", "utilization.memory", "clocks.sm", "clocks.gr", "clocks.mem",
    "fan.speed", "temperature.memory",
    "pcie.link.gen.current", "pcie.link.gen.max",
    "pcie.link.width.current", "pcie.link.width.max",
    "power.limit",
)

# The status query, longest first. A driver that rejects a column is asked the next
# one from then on. The second keeps the card's power limit, because a broker that
# started while the card could not be read is still waiting for that figure.
_STATUS_QUERIES: tuple[tuple[str, ...], ...] = (
    _SAFETY_FIELDS + _EXTRA_FIELDS,
    (*_SAFETY_FIELDS, "power.limit"),
    _SAFETY_FIELDS,
)

# How nvidia-smi says "this card does not report that". Anything else that is not
# a number ("[Unknown Error]", "[GPU is lost]", "ERR!", a sentence) is a failure.
_NOT_REPORTED = frozenset({"", "[n/a]", "n/a", "[not supported]", "not supported"})

_REJECTED_FIELD_RE = re.compile(r"not a valid field to query", re.IGNORECASE)

# The card that every query is about: nvidia-smi's own number for it (gpu.index).
_card = 0


def watch_card(index: int) -> None:
    """Choose the card to watch. One broker process watches one card."""
    global _card
    _card = index


def ask_card(*arguments: str) -> list[str]:
    """The nvidia-smi command that asks about the watched card and no other."""
    return ["nvidia-smi", *arguments, "-i", str(_card)]


def unwatched_cards(names: list[str]) -> str | None:
    """What a user with several cards has to know, or ``None`` when there is only one.

    A small card for the screens is often the first one. Its size is then the budget,
    and the card that does the work can overheat unseen.
    """
    if names and _card >= len(names):
        return f"gpu.index is {_card}, but the highest card number here is {len(names) - 1}"
    if len(names) < 2:
        return None
    return (
        f"Found {len(names)} NVIDIA cards, watching only card {_card} ({names[_card]}). "
        "The limits do not cover the others"
    )


class ProbeOutcome(StrEnum):
    """What one nvidia-smi status query came back with."""
    RESPONSIVE = "responsive"
    TIMEOUT = "timeout"                  # hung past the timeout: possible lockup
    DRIVER_MISMATCH = "driver_mismatch"  # driver updated, old module still loaded
    FAILED = "failed"                    # exited with an error, or printed nothing
    UNAVAILABLE = "unavailable"          # nvidia-smi is not installed


@dataclass(frozen=True)
class GPUProbe:
    """Result of a responsiveness probe.

    ``detail`` holds the first line nvidia-smi printed when the run failed, so
    a log or dashboard can show the real cause instead of a guess.
    """
    outcome: ProbeOutcome
    detail: str = ""


def _first_line(text: str) -> str:
    """First non-blank line of *text*, capped for log and API use."""
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


class NvidiaBackend:
    """GPU backend using nvidia-smi."""

    def __init__(self) -> None:
        # Bounded ring of recently-seen Xid ``(timestamp, code)`` keys.  The
        # rising-edge dedup set is *derived* from this deque (never an unbounded
        # set), so it cannot grow across long uptime (spec constraint #1).
        self._recent_xids: deque[tuple[str, int]] = deque(maxlen=_RECENT_XIDS_MAXLEN)
        self.xid_count_since_start: int = 0
        # Why the last Xid scan could not read the kernel log, else None. An empty
        # scan result alone would read as "no GPU errors".
        self.xid_scan_error: str | None = None
        # Which of _STATUS_QUERIES this driver answers, as far as it is known.
        self._status_query: int = 0
        # A hung nvidia-smi that ignored the kill, usually stuck in the kernel.
        # The status query keeps its own: a process list that hangs does not make
        # a card that still answers unreadable.
        self._stuck_status: asyncio.subprocess.Process | None = None
        self._stuck_other: asyncio.subprocess.Process | None = None
        # Every NVIDIA card here, by name; empty until list_cards got an answer.
        self.card_names: list[str] = []

    def _status_stuck(self) -> bool:
        """True while a hung status query can't be killed.

        Another one would hang the same way. At one every two seconds the broker
        would run out of file descriptors in half an hour.
        """
        return self._stuck_status is not None and self._stuck_status.returncode is None

    def _any_stuck(self) -> bool:
        """True while any hung nvidia-smi can't be killed. Side queries then wait."""
        stuck = self._stuck_other
        return self._status_stuck() or (stuck is not None and stuck.returncode is None)

    async def _give_up_on(
        self, proc: asyncio.subprocess.Process, *, status_query: bool = False,
    ) -> None:
        """Kill a hung nvidia-smi, and remember it when the kill did not work."""
        await _kill_hung(proc)
        if proc.returncode is not None:
            return
        if status_query:
            self._stuck_status = proc
        else:
            self._stuck_other = proc

    async def query_status(self, timeout_seconds: float = 5) -> GPUStatus:
        """Query all GPU metrics in a single nvidia-smi call.

        Uses ``asyncio.create_subprocess_exec()`` to avoid blocking the
        event loop.  One call fills the five safety fields and the eleven
        fast-path :class:`GPUStatus` signals (observability spec Section 5.1).
        Parsing is **per-field**: a driver returning fewer columns, or
        ``[N/A]`` in any column, leaves that field ``None`` rather than dropping
        every field after the first gap.  The nvidia-smi field names live only
        here inside ``NvidiaBackend`` (protocol seam, Constraint #7c).

        ``reading`` says whether the answer can be used. It is ``unknown`` when
        the query failed, hung or vanished, or when a safety field came back as
        an error text (see :meth:`read`).
        """
        _probe, status = await self.read(timeout_seconds)
        return status

    async def read(self, timeout_seconds: float) -> tuple[GPUProbe, GPUStatus]:
        """Run the status query once and judge the answer.

        The scheduler's reading and the watchdog's probe both come from here, so
        the two cannot judge the same output differently.
        """
        for number in range(self._status_query, len(_STATUS_QUERIES)):
            columns = _STATUS_QUERIES[number]
            probe, output = await self._run_status_query(columns, timeout_seconds)
            if probe.outcome is not ProbeOutcome.FAILED or not _REJECTED_FIELD_RE.search(
                probe.detail,
            ):
                break
            if number + 1 < len(_STATUS_QUERIES) and self._status_query <= number:
                logger.warning(
                    "nvidia-smi rejected a status field (%s); asking for %s only from now on",
                    probe.detail, ", ".join(_STATUS_QUERIES[number + 1]),
                )
                self._status_query = number + 1
        if probe.outcome is not ProbeOutcome.RESPONSIVE:
            cause = probe.detail or _OUTCOME_TEXT.get(probe.outcome, probe.outcome.value)
            if _card:  # a wrong number gives "No devices were found", which explains little
                cause += f" (asked for card {_card}, as gpu.index says)"
            logger.debug("GPU reading failed: %s", cause)
            return probe, GPUStatus(
                reading=GPUReading.UNKNOWN, reading_error=cause, gpu_index=_card,
            )

        first = _first_line(output)
        said = dict(zip(columns, (part.strip() for part in first.split(",")), strict=False))
        safety = [said[column] for column in _SAFETY_FIELDS if column in said]
        if any(_is_error_token(token) for token in safety):
            return (
                GPUProbe(ProbeOutcome.FAILED, first),
                GPUStatus(reading=GPUReading.UNKNOWN, reading_error=first, gpu_index=_card),
            )

        def _int(column: str) -> int | None:
            return _safe_int(said[column]) if column in said else None

        def _float(column: str) -> float | None:
            return _safe_float(said[column]) if column in said else None

        measured = any(_safe_float(token) is not None for token in safety)
        return probe, GPUStatus(
            reading=GPUReading.OK if measured else GPUReading.UNMONITORED,
            gpu_index=_card,
            cards_found=len(self.card_names) or None,
            temperature_c=_int("temperature.gpu"),
            vram_used_mb=_int("memory.used"),
            vram_free_mb=_int("memory.free"),
            vram_total_mb=_int("memory.total"),
            power_draw_watts=_float("power.draw"),
            compute_utilization_pct=_int("utilization.gpu"),
            memory_bandwidth_utilization_pct=_int("utilization.memory"),
            sm_clock_mhz=_int("clocks.sm"),
            gr_clock_mhz=_int("clocks.gr"),
            mem_clock_mhz=_int("clocks.mem"),
            fan_speed_pct=_int("fan.speed"),
            memory_junction_temp_c=_int("temperature.memory"),
            pcie_link_gen_current=_int("pcie.link.gen.current"),
            pcie_link_gen_max=_int("pcie.link.gen.max"),
            pcie_link_width_current=_int("pcie.link.width.current"),
            pcie_link_width_max=_int("pcie.link.width.max"),
            power_limit_watts=_float("power.limit"),
        )

    async def _run_status_query(
        self, columns: tuple[str, ...], timeout_seconds: float,
    ) -> tuple[GPUProbe, str]:
        """Run nvidia-smi for these columns; return how it went and its output."""
        if self._status_stuck():
            return GPUProbe(ProbeOutcome.TIMEOUT), ""
        try:
            proc = await asyncio.create_subprocess_exec(
                *ask_card("--query-gpu=" + ",".join(columns), "--format=csv,noheader,nounits"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return GPUProbe(ProbeOutcome.UNAVAILABLE), ""
        except OSError as exc:
            return GPUProbe(ProbeOutcome.FAILED, f"nvidia-smi could not start: {exc}"), ""
        try:
            stdout, stderr = await _answer(proc, timeout_seconds)
        except TimeoutError:
            await self._give_up_on(proc, status_query=True)
            return GPUProbe(ProbeOutcome.TIMEOUT), ""

        text = stdout.decode(errors="replace")
        if proc.returncode == 0 and text.strip():
            return GPUProbe(ProbeOutcome.RESPONSIVE), text
        everything = stderr.decode(errors="replace") + "\n" + text
        detail = _first_line(everything) or f"exit code {proc.returncode}, no output"
        if _DRIVER_MISMATCH_RE.search(everything):
            return GPUProbe(ProbeOutcome.DRIVER_MISMATCH, detail), ""
        return GPUProbe(ProbeOutcome.FAILED, detail), ""

    async def get_vram_free_gb(self) -> float | None:
        """Query free VRAM in GB via nvidia-smi."""
        status = await self.query_status()
        if status.vram_free_mb is not None:
            return status.vram_free_mb / 1024.0
        return None

    async def list_cards(self, timeout_seconds: float = 5) -> list[str]:
        """The name of every NVIDIA card here, in nvidia-smi's order, and remember them.

        The other queries ask about one card, so they can't tell how many there are.
        Empty when nvidia-smi does not say.
        """
        if self._any_stuck():
            return []
        try:
            proc = await asyncio.create_subprocess_exec(
                "nvidia-smi", "--query-gpu=name", "--format=csv,noheader",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            logger.debug("Can't list the NVIDIA cards: %s", exc)
            return []
        try:
            stdout, _stderr = await _answer(proc, timeout_seconds)
        except TimeoutError:
            await self._give_up_on(proc)
            logger.debug("nvidia-smi hung while listing the cards")
            return []
        if proc.returncode == 0:
            lines = stdout.decode(errors="replace").splitlines()
            self.card_names = [line.strip() for line in lines if line.strip()]
        return self.card_names

    async def query_processes(self, timeout_seconds: int = 5) -> list[dict[str, str]]:
        """List GPU compute processes via nvidia-smi (async).

        Async-converted (observability spec 5.3): uses
        ``asyncio.create_subprocess_exec`` exactly like :meth:`query_status` so
        the 10s slow tick of ``_machine_snapshot_loop`` never blocks the event
        loop for up to 5s on a synchronous ``subprocess.run``.  Returns one dict
        per compute process with keys ``pid``, ``name``, ``vram_mb`` (string
        values, mirroring the prior contract).  Any failure (non-zero exit,
        timeout, missing binary) degrades to ``[]``.
        """
        if self._any_stuck():
            return []
        try:
            proc = await asyncio.create_subprocess_exec(
                *ask_card(
                    "--query-compute-apps=pid,process_name,used_memory",
                    "--format=csv,noheader,nounits",
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _stderr = await _answer(proc, timeout_seconds)
            except TimeoutError:
                await self._give_up_on(proc)
                logger.debug("nvidia-smi compute-apps query timed out")
                return []

            if proc.returncode != 0:
                logger.debug(
                    "nvidia-smi compute-apps query returned no data (rc=%s)",
                    proc.returncode,
                )
                return []
        except FileNotFoundError:
            logger.debug("nvidia-smi not found (compute-apps query)")
            return []

        processes: list[dict[str, str]] = []
        for line in stdout.decode(errors="replace").strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                processes.append({
                    "pid": parts[0],
                    "name": parts[1],
                    "vram_mb": parts[2],
                })
        return processes

    async def query_process_utilization(self, timeout_seconds: int = 5) -> list[dict]:
        """Per-PID GPU utilization via ``nvidia-smi pmon -s u -c 1`` (async, 10s).

        Returns one dict per process with keys ``pid`` (int), ``name`` (str),
        and ``sm_pct``/``mem_pct``/``enc_pct``/``dec_pct`` (int | None).  ``pmon``
        emits two ``#``-prefixed header lines then one space-delimited row per
        process: ``gpu_idx pid type sm mem enc dec command``.  Older/headless
        drivers may omit the ``enc``/``dec`` columns, and an idle GPU reports
        ``-``/``[N/A]`` cells — both degrade **per field** to ``None`` (never a
        misleading ``0``); the row is still returned with whatever it has.

        Graceful degradation (Constraint #4): ``pmon`` unsupported on old drivers
        (non-zero exit), timeout, or a missing binary all yield ``[]``.  The
        ``pmon`` column layout lives only here inside ``NvidiaBackend``
        (Constraint #7c).
        """
        if self._any_stuck():
            return []
        try:
            proc = await asyncio.create_subprocess_exec(
                *ask_card("pmon", "-s", "u", "-c", "1"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _stderr = await _answer(proc, timeout_seconds)
            except TimeoutError:
                await self._give_up_on(proc)
                logger.debug("nvidia-smi pmon query timed out")
                return []

            if proc.returncode != 0 or not stdout.strip():
                logger.debug(
                    "nvidia-smi pmon query returned no data (rc=%s)",
                    proc.returncode,
                )
                return []
        except FileNotFoundError:
            logger.debug("nvidia-smi not found (pmon query)")
            return []

        return _parse_pmon(stdout.decode(errors="replace"))

    async def check_gpu_responsive(self, timeout_seconds: float = 5.0) -> GPUProbe:
        """Check if nvidia-smi gives a usable answer in time, and how it failed if not.

        A hang (``TIMEOUT``) is the lockup signal.  A run that exits with an
        error is ``FAILED``, or ``DRIVER_MISMATCH`` when the driver was updated
        without a reboot; neither means the GPU is wedged.  ``UNAVAILABLE``
        means nvidia-smi is not installed.  An error text where a safety field
        belongs is ``FAILED`` too, whatever the exit code.
        """
        probe, _status = await self.read(timeout_seconds)
        return probe

    # ------------------------------------------------------------------
    # Slow-path signals (spec 5.1: throttle reasons 10s, PCIe tx/rx 10s,
    # Xid dmesg scan 30s).  Each is individually try/except-wrapped and
    # degrades to an empty/None value, never an exception (Constraint #4).
    # ------------------------------------------------------------------

    async def query_throttle_reasons(self, timeout_seconds: int = 5) -> list[str]:
        """Parse active ``clocks_throttle_reasons.*`` columns (second call).

        Issues a *separate* ``nvidia-smi`` query (boolean throttle columns
        mis-align with the numeric :meth:`query_status` fields in one CSV pass)
        and collapses the ``Active`` columns into :data:`_THROTTLE_REASONS`.
        Any failure (non-zero exit, timeout, missing binary, ``[N/A]``) yields
        ``[]``.
        """
        if self._any_stuck():
            return []
        try:
            proc = await asyncio.create_subprocess_exec(
                *ask_card(
                    "--query-gpu="
                    "clocks_throttle_reasons.sw_thermal_slowdown,"
                    "clocks_throttle_reasons.hw_thermal_slowdown,"
                    "clocks_throttle_reasons.hw_power_brake_slowdown,"
                    "clocks_throttle_reasons.sw_power_cap,"
                    "clocks_throttle_reasons.gpu_idle",
                    "--format=csv,noheader,nounits",
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _stderr = await _answer(proc, timeout_seconds)
            except TimeoutError:
                await self._give_up_on(proc)
                logger.debug("nvidia-smi throttle query timed out")
                return []

            if proc.returncode != 0 or not stdout.strip():
                logger.debug(
                    "nvidia-smi throttle query returned no data (rc=%s)",
                    proc.returncode,
                )
                return []

            first = stdout.decode().strip().split("\n")[0]
            cols = [c.strip() for c in first.split(",")]
            reasons: list[str] = []
            for i, name in enumerate(_THROTTLE_REASONS):
                if i < len(cols) and cols[i].lower() == "active":
                    reasons.append(name)
            return reasons
        except FileNotFoundError:
            logger.debug("nvidia-smi not found (throttle query)")
            return []

    async def query_pcie_throughput(
        self, timeout_seconds: int = 5,
    ) -> tuple[int | None, int | None]:
        """Return ``(pcie_tx_kb_s, pcie_rx_kb_s)`` from ``pcie.tx/rx_util``.

        ``[N/A]`` (pre-R418 / virtualized) and any failure degrade each element
        to ``None`` — never a misleading ``0``.
        """
        if self._any_stuck():
            return (None, None)
        try:
            proc = await asyncio.create_subprocess_exec(
                *ask_card(
                    "--query-gpu=pcie.tx_util,pcie.rx_util", "--format=csv,noheader,nounits",
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _stderr = await _answer(proc, timeout_seconds)
            except TimeoutError:
                await self._give_up_on(proc)
                logger.debug("nvidia-smi pcie query timed out")
                return (None, None)

            if proc.returncode != 0 or not stdout.strip():
                logger.debug(
                    "nvidia-smi pcie query returned no data (rc=%s)",
                    proc.returncode,
                )
                return (None, None)

            first = stdout.decode().strip().split("\n")[0]
            cols = [c.strip() for c in first.split(",")]
            tx = _safe_int(cols[0]) if len(cols) > 0 else None
            rx = _safe_int(cols[1]) if len(cols) > 1 else None
            return (tx, rx)
        except FileNotFoundError:
            logger.debug("nvidia-smi not found (pcie query)")
            return (None, None)

    async def query_xid_errors(self, timeout_seconds: int = 5) -> list[dict]:
        """Scan ``dmesg`` for new ``NVRM: Xid`` lines (rising-edge, bounded).

        Returns one dict per *newly-seen* ``(timestamp, xid_code)`` with keys
        ``timestamp``, ``xid_code``, ``raw_message``.  The dedup memory is the
        bounded :attr:`_recent_xids` deque (maxlen 20), so it cannot grow across
        long uptime.

        A log that can't be read gives ``[]`` too, and then
        :attr:`xid_scan_error` says why. Most hosts keep ``dmesg`` from ordinary
        users (``dmesg_restrict=1``), so that is a common case.
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                "dmesg",
                "--time-format", "iso",
                "--since", "30 seconds ago",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return self._xid_scan_failed("dmesg is not installed")
        except OSError as exc:
            return self._xid_scan_failed(f"dmesg could not start: {exc}")
        try:
            stdout, stderr = await _answer(proc, timeout_seconds)
        except TimeoutError:
            await _kill_hung(proc)
            return self._xid_scan_failed("dmesg hung")

        # A non-zero exit with data still counts as read: some dmesg builds exit 1
        # on --since. With no data it means the log could not be read.
        if proc.returncode != 0 and not stdout.strip():
            words = _first_line(stderr.decode(errors="replace"))
            return self._xid_scan_failed(words or f"dmesg: exit code {proc.returncode}, no output")
        self.xid_scan_error = None
        return self._parse_xid_lines(stdout.decode(errors="replace"))

    def _xid_scan_failed(self, why: str) -> list[dict]:
        """Note why the kernel log could not be read, and return no events."""
        if why != self.xid_scan_error:
            logger.info("Can't scan the kernel log for GPU errors (Xid): %s", why)
        self.xid_scan_error = why
        return []

    def _parse_xid_lines(self, output: str) -> list[dict]:
        """Extract new Xid events from dmesg text, with bounded rising-edge dedup."""
        seen = set(self._recent_xids)
        new_events: list[dict] = []
        for line in output.splitlines():
            m = _XID_RE.search(line)
            if not m:
                continue
            code = _safe_int(m.group(2))
            if code is None:
                continue
            timestamp = _dmesg_timestamp(line)
            key = (timestamp, code)
            if key in seen:
                continue
            seen.add(key)
            self._recent_xids.append(key)
            self.xid_count_since_start += 1
            new_events.append({
                "timestamp": timestamp,
                "xid_code": code,
                "raw_message": line.strip(),
            })
        return new_events


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# What to call an outcome that has no text of its own from nvidia-smi.
_OUTCOME_TEXT: dict[ProbeOutcome, str] = {
    ProbeOutcome.TIMEOUT: "nvidia-smi hung",
    ProbeOutcome.UNAVAILABLE: "nvidia-smi is no longer installed",
}


async def _kill_hung(proc: asyncio.subprocess.Process) -> None:
    """Kill a hung process and wait for it, but not forever.

    One stuck in an uninterruptible kernel wait ignores SIGKILL. An unbounded
    wait here would hold the scheduler tick, or the watchdog, with it.
    """
    with contextlib.suppress(Exception):
        proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=_KILL_WAIT_SECONDS)


async def _answer(
    proc: asyncio.subprocess.Process, timeout_seconds: float,
) -> tuple[bytes, bytes]:
    """What the program printed. One that nobody waits for any more is not left behind.

    A stop cancels a reading halfway. The process would go on by itself, and complain in
    the log once the event loop is gone.
    """
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            proc._transport.close()  # type: ignore[attr-defined]  # kills it, waits for nothing
        raise


def _is_error_token(token: str) -> bool:
    """True for a CSV cell that is neither a number nor "not reported"."""
    return token.lower() not in _NOT_REPORTED and _safe_float(token) is None


def _safe_int(s: str) -> int | None:
    try:
        return int(float(s.strip()))
    except (ValueError, AttributeError, OverflowError):
        return None


def _safe_float(s: str) -> float | None:
    try:
        value = float(s.strip())
    except (ValueError, AttributeError):
        return None
    # "nan" and "inf" parse, and then compare as under every limit.
    return value if math.isfinite(value) else None


def _parse_pmon(output: str) -> list[dict]:
    """Parse ``nvidia-smi pmon -s u -c 1`` text into per-PID utilization dicts.

    Skips the ``#``-prefixed header lines and parses each whitespace-delimited
    row as ``gpu_idx pid type sm mem [enc dec] command``.  ``sm``/``mem`` are at
    fixed offsets 3/4; ``enc``/``dec`` (offsets 5/6) are absent on older/headless
    drivers, in which case those fields are ``None``.  Non-numeric cells (``-`` /
    ``[N/A]`` on an idle GPU) degrade per field to ``None``.  The trailing
    command token is the process name; a row with no parseable integer PID is
    skipped.
    """
    rows: list[dict] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cols = stripped.split()
        if len(cols) < 4:
            continue
        pid = _safe_int(cols[1])
        if pid is None:
            continue
        sm = _safe_int(cols[3]) if len(cols) > 3 else None
        mem = _safe_int(cols[4]) if len(cols) > 4 else None
        # enc/dec exist only when the row carries the full 8-column layout
        # (gpu pid type sm mem enc dec command); a 6-column row (…sm mem command)
        # has the name in cols[5], so enc/dec must stay None.
        has_enc_dec = len(cols) >= 8
        enc = _safe_int(cols[5]) if has_enc_dec else None
        dec = _safe_int(cols[6]) if has_enc_dec else None
        name = cols[-1]
        rows.append({
            "pid": pid,
            "name": name,
            "sm_pct": sm,
            "mem_pct": mem,
            "enc_pct": enc,
            "dec_pct": dec,
        })
    return rows


def _dmesg_timestamp(line: str) -> str:
    """Extract the leading ISO timestamp from a ``dmesg --time-format iso`` line.

    Such lines begin with e.g. ``2026-06-19T14:32:07,000000+00:00 host ...``.
    The first whitespace-delimited token is the timestamp; if the line is not
    iso-prefixed (older util-linux without ``--since``, ``[  123.456]`` clock
    format) the raw first token is still returned as a best-effort key — the
    rising-edge dedup only needs a stable string, not a parsed datetime.
    """
    stripped = line.strip()
    if not stripped:
        return ""
    return stripped.split(maxsplit=1)[0]
