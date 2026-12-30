"""Watchdog: Ollama process monitor + systemd sd_notify integration.

Two responsibilities:
  1. **Systemd watchdog** — sends sd_notify heartbeats (READY, WATCHDOG,
     STOPPING, STATUS) via the NOTIFY_SOCKET Unix datagram socket.
  2. **Process monitor** — periodically checks Ollama health (HTTP ping)
     and GPU responsiveness (nvidia-smi timeout detection).  Integrates
     with the scheduler: when Ollama is unreachable or GPU is locked up
     the monitor sets ``is_healthy=False`` so the scheduler can pause
     scheduling.

All sd_notify functions are safe no-ops when not running under systemd.

Reference: https://www.freedesktop.org/software/systemd/man/sd_notify.html
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Systemd sd_notify (unchanged from original)
# ---------------------------------------------------------------------------

_socket: socket.socket | None = None
_notify_addr: str | None = None


def init_watchdog() -> bool:
    """Initialize the sd_notify socket.

    Returns True if NOTIFY_SOCKET is set and the socket was created,
    False otherwise (not running under systemd, or no watchdog configured).
    """
    global _socket, _notify_addr

    notify_path = os.environ.get("NOTIFY_SOCKET")
    if not notify_path:
        logger.debug("NOTIFY_SOCKET not set — watchdog disabled")
        return False

    try:
        _socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        # Abstract socket (starts with @) — replace @ with null byte
        _notify_addr = "\x00" + notify_path[1:] if notify_path.startswith("@") else notify_path
        logger.info("Watchdog initialized (NOTIFY_SOCKET=%s)", notify_path)
        return True
    except Exception as e:
        logger.warning("Failed to create watchdog socket: %s", e)
        _socket = None
        return False


def notify_ready() -> None:
    """Send READY=1 to systemd (service is fully started)."""
    _send("READY=1")


def notify_watchdog() -> None:
    """Send WATCHDOG=1 heartbeat to systemd."""
    _send("WATCHDOG=1")


def notify_stopping() -> None:
    """Send STOPPING=1 to systemd (service is shutting down)."""
    _send("STOPPING=1")


def notify_status(status: str) -> None:
    """Send STATUS=<text> to systemd (human-readable status line)."""
    _send(f"STATUS={status}")


def _send(message: str) -> None:
    """Send a message to the NOTIFY_SOCKET."""
    if _socket is None or _notify_addr is None:
        return
    try:
        _socket.sendto(message.encode(), _notify_addr)
    except Exception as e:
        logger.debug("Failed to send sd_notify '%s': %s", message, e)


_DEFAULT_WATCHDOG_INTERVAL_SECONDS = 10.0


def watchdog_interval_seconds() -> float:
    """Compute the heartbeat interval from systemd's WATCHDOG_USEC.

    Systemd sets ``WATCHDOG_USEC`` (microseconds) when ``WatchdogSec=`` is
    configured on the unit. Heartbeat at ~3x that frequency (period/3) so a
    single missed tick never trips the watchdog. Falls back to a fixed
    10s cadence when the env var is absent, empty, or malformed (not
    running under systemd, or watchdog not configured on the unit).
    """
    raw = os.environ.get("WATCHDOG_USEC")
    if not raw:
        return _DEFAULT_WATCHDOG_INTERVAL_SECONDS
    try:
        usec = int(raw)
    except ValueError:
        logger.debug("Malformed WATCHDOG_USEC=%r — using default interval", raw)
        return _DEFAULT_WATCHDOG_INTERVAL_SECONDS
    if usec <= 0:
        return _DEFAULT_WATCHDOG_INTERVAL_SECONDS
    return usec / 3_000_000


# ---------------------------------------------------------------------------
# Process monitor types
# ---------------------------------------------------------------------------


class OllamaState(StrEnum):
    """Ollama backend state as seen by the watchdog."""
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    UNKNOWN = "unknown"


class GPUState(StrEnum):
    """GPU state as seen by the watchdog."""
    RESPONSIVE = "responsive"
    TIMEOUT = "timeout"                  # nvidia-smi hung: possible lockup
    DRIVER_MISMATCH = "driver_mismatch"  # driver updated without a reboot
    FAILED = "failed"                    # nvidia-smi ran and reported an error
    UNAVAILABLE = "unavailable"


# Shown in the log, the drain 503 and /broker/health.  A reboot loads the
# matching kernel module; until then every nvidia-smi call fails.
DRIVER_MISMATCH_REASON = (
    "NVIDIA driver updated without reboot; reboot to restore GPU monitoring"
)


_GPU_FAULTS = frozenset({"gpu", "gpu_driver_mismatch"})


def _gpu_fault_kind(cause: str) -> str:
    """Which GPU fault a failed reading's text describes."""
    return "gpu_driver_mismatch" if "version mismatch" in cause.lower() else "gpu"


class WatchdogStatus(BaseModel):
    """Snapshot of watchdog checks — returned by /broker/watchdog."""
    ollama_state: OllamaState = OllamaState.UNKNOWN
    gpu_state: GPUState = GPUState.UNAVAILABLE
    ollama_latency_ms: float | None = None
    gpu_query_latency_ms: float | None = None
    last_check: float = Field(default_factory=time.time)
    consecutive_ollama_failures: int = 0
    consecutive_gpu_timeouts: int = 0
    # Runs that exited with an error (incl. driver mismatch) since the last
    # responsive probe.  Kept apart from timeouts: only a hang means lockup.
    consecutive_gpu_failures: int = 0
    gpu_error: str | None = None  # first line nvidia-smi printed on failure
    scheduler_paused: bool = False
    unhealthy_reason: str | None = None
    # True while an operator has resumed scheduling during the current fault.
    operator_override: bool = False


# ---------------------------------------------------------------------------
# ProcessMonitor — the async background task
# ---------------------------------------------------------------------------


class ProcessMonitor:
    """Async background task that checks Ollama health and GPU responsiveness.

    Parameters
    ----------
    ollama_url : str
        Base URL of the Ollama backend (e.g. ``http://127.0.0.1:11435``).
    check_interval : float
        Seconds between health checks.
    ollama_timeout : float
        HTTP timeout for the Ollama health ping.
    gpu_timeout : int
        Subprocess timeout for nvidia-smi, in seconds.
    failure_threshold : int
        Number of consecutive failures before declaring unhealthy.
    on_unhealthy : callable, optional
        Async callback invoked with a one-line reason when the monitor
        transitions to unhealthy.
    on_healthy : callable, optional
        Async callback invoked when the monitor transitions back to healthy.
    """

    def __init__(
        self,
        ollama_url: str = "http://127.0.0.1:11435",
        check_interval: float = 10.0,
        ollama_timeout: float = 5.0,
        gpu_timeout: int = 5,
        failure_threshold: int = 3,
        on_unhealthy: Callable[[str], Awaitable[None]] | None = None,
        on_healthy: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._ollama_url = ollama_url
        self._check_interval = check_interval
        self._ollama_timeout = ollama_timeout
        self._gpu_timeout = gpu_timeout
        self._failure_threshold = failure_threshold
        self._on_unhealthy = on_unhealthy
        self._on_healthy = on_healthy

        self._status = WatchdogStatus()
        self._running = False
        self._task: asyncio.Task | None = None
        self._is_healthy = True
        # Faults behind the last health verdict, and the set an operator resumed
        # through (see acknowledge_operator_resume).
        self._last_faults: frozenset[str] = frozenset()
        self._override_faults: frozenset[str] | None = None
        # Set when a good reading ended the GPU part of a resume, so the next
        # check that still finds the card gone drains again.
        self._gpu_cover_ended = False

    @property
    def is_healthy(self) -> bool:
        """True when both Ollama and GPU are considered operational."""
        return self._is_healthy

    @property
    def status(self) -> WatchdogStatus:
        """Return latest watchdog status snapshot."""
        return self._status

    async def start(self) -> None:
        """Start the background health-check loop."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="bastion-watchdog")
        logger.info(
            "Process monitor started (interval=%.1fs, threshold=%d)",
            self._check_interval,
            self._failure_threshold,
        )

    async def stop(self) -> None:
        """Stop the background health-check loop."""
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        """Main loop: check Ollama + GPU, update status, fire callbacks."""
        while self._running:
            try:
                await self._check_ollama()
                await self._check_gpu()
                self._status.last_check = time.time()
                await self._evaluate_health()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Watchdog loop error: %s", e, exc_info=True)

            try:
                await asyncio.sleep(self._check_interval)
            except asyncio.CancelledError:
                break

    @property
    def gpu_override_active(self) -> bool:
        """True while an operator's resume covers a GPU fault: work may run blind."""
        return bool(self._override_faults and self._override_faults & _GPU_FAULTS)

    def acknowledge_operator_resume(self, gpu_unreadable: str | None = None) -> None:
        """Record that an operator resumed scheduling during a fault.

        The override covers the faults behind the last health verdict, not the
        counters mid-check, so a resume that lands while a check is running
        cannot cover a fault that was never evaluated.  The watchdog drains
        again when a fault outside that set appears (say, a GPU hang during an
        Ollama outage, or a driver mismatch becoming a hang), or when a fault
        comes back after a recovery.  A no-op while healthy.

        *gpu_unreadable* is the cause when the card can't be read now.  The
        scheduler pauses on that well before this monitor's third failed check,
        and a resume must win then too, so it counts as a fault already seen.
        """
        faults = self._last_faults
        if gpu_unreadable:
            # Added even when the last verdict holds a GPU fault: the kind may
            # have changed since, and the operator resumes through what shows now.
            faults |= {_gpu_fault_kind(gpu_unreadable)}
        if not faults:
            return
        self._override_faults = faults
        self._gpu_cover_ended = False
        self._status.operator_override = True
        self._status.scheduler_paused = False
        logger.warning(
            "Watchdog: operator resumed scheduling during a fault (%s); "
            "draining again only if a new fault appears or this one comes back",
            self._status.unhealthy_reason or gpu_unreadable,
        )

    def note_gpu_readable(self) -> None:
        """The card answered, so a resume no longer covers a GPU fault (ADR-014).

        Called on every good reading, whoever took it. The next loss is a new
        one, even when it comes before this monitor's next check.
        """
        if not self.gpu_override_active:
            return
        assert self._override_faults is not None  # noqa: S101 — see the property
        self._override_faults = (self._override_faults - _GPU_FAULTS) or None
        self._status.operator_override = self._override_faults is not None
        self._gpu_cover_ended = True
        logger.info("Watchdog: the GPU was read again, which ends the resume for it")

    async def _evaluate_health(self) -> None:
        """Derive overall health from the latest checks and fire transition callbacks."""
        was_healthy = self._is_healthy
        faults = self._active_faults()
        reason = self._unhealthy_reason()
        self._is_healthy = not faults
        self._last_faults = faults
        self._status.unhealthy_reason = reason
        # A fault outside the overridden set is a new fault: drain again.
        # Each fault leaves the override when it is gone, counting one that is
        # still short of the threshold as present; it is new if it comes back.
        refault = self._gpu_cover_ended and bool(faults & _GPU_FAULTS)
        self._gpu_cover_ended = False
        if self._override_faults is not None:
            refault = refault or bool(faults - self._override_faults)
            still_there = self._override_faults & (faults | self._budding_faults())
            self._override_faults = None if refault else still_there or None
        self._status.operator_override = self._override_faults is not None
        self._status.scheduler_paused = bool(faults) and self._override_faults is None

        if faults and (was_healthy or refault):
            logger.warning(
                "Watchdog: system UNHEALTHY — %s "
                "(ollama_failures=%d, gpu_timeouts=%d, gpu_failures=%d)",
                reason,
                self._status.consecutive_ollama_failures,
                self._status.consecutive_gpu_timeouts,
                self._status.consecutive_gpu_failures,
            )
            # A fault the operator resumed through before it tripped stays theirs.
            if self._on_unhealthy and reason and self._override_faults is None:
                await self._on_unhealthy(reason)
        elif not was_healthy and self._is_healthy:
            logger.info("Watchdog: system recovered to HEALTHY")
            if self._on_healthy:
                await self._on_healthy()

    def _budding_faults(self) -> frozenset[str]:
        """Faults seen at least once and not yet cleared by a good check."""
        from bastion.health import unreadable_cause

        status = self._status
        faults: set[str] = set()
        if status.consecutive_ollama_failures:
            faults.add("ollama")
        cause = unreadable_cause()
        if cause is not None:
            faults.add(_gpu_fault_kind(cause))
        if status.consecutive_gpu_timeouts + status.consecutive_gpu_failures:
            mismatch = status.gpu_state == GPUState.DRIVER_MISMATCH
            faults.add("gpu_driver_mismatch" if mismatch else "gpu")
        return frozenset(faults)

    def _active_faults(self) -> frozenset[str]:
        """Faults past their threshold: ``"ollama"``, ``"gpu_driver_mismatch"``, ``"gpu"``.

        Hangs and failed runs share ``"gpu"``, so a card that flips between
        them is one fault, not a new one at every flip.
        """
        status = self._status
        faults: set[str] = set()
        if status.consecutive_ollama_failures >= self._failure_threshold:
            faults.add("ollama")
        gpu_problems = status.consecutive_gpu_timeouts + status.consecutive_gpu_failures
        if gpu_problems >= self._failure_threshold:
            mismatch = status.gpu_state == GPUState.DRIVER_MISMATCH
            faults.add("gpu_driver_mismatch" if mismatch else "gpu")
        return frozenset(faults)

    def _unhealthy_reason(self) -> str | None:
        """One-line cause for every fault past its threshold, else ``None``.

        Hangs and failed runs add up toward the GPU threshold, so a card that
        alternates between the two still trips it.  The GPU part names the
        latest kind, because only a hang points at a lockup.  It is recomputed
        every check; the server reports this live value while unhealthy.
        """
        status = self._status
        parts: list[str] = []
        if status.consecutive_ollama_failures >= self._failure_threshold:
            parts.append(
                f"Ollama unreachable ({status.consecutive_ollama_failures} failed checks)"
            )
        gpu_problems = status.consecutive_gpu_timeouts + status.consecutive_gpu_failures
        if gpu_problems >= self._failure_threshold:
            if status.gpu_state == GPUState.DRIVER_MISMATCH:
                parts.append(DRIVER_MISMATCH_REASON)
            elif status.gpu_state == GPUState.FAILED:
                parts.append(f"nvidia-smi failing: {status.gpu_error}")
            elif status.gpu_state == GPUState.TIMEOUT:
                parts.append(
                    "GPU query timed out — possible GPU lockup "
                    f"({gpu_problems} bad checks in a row)"
                )
            else:
                parts.append(f"GPU checks failing ({gpu_problems} bad checks in a row)")
        return "; ".join(parts) or None

    async def _check_ollama(self) -> None:
        """Ping Ollama's root endpoint to verify it's responsive."""
        start = time.monotonic()
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=self._ollama_timeout) as client:
                resp = await client.get(f"{self._ollama_url}/")
                elapsed_ms = (time.monotonic() - start) * 1000
                self._status.ollama_latency_ms = round(elapsed_ms, 1)
                if resp.status_code == 200:
                    self._status.ollama_state = OllamaState.HEALTHY
                    self._status.consecutive_ollama_failures = 0
                else:
                    self._status.ollama_state = OllamaState.UNHEALTHY
                    self._status.consecutive_ollama_failures += 1
                    logger.warning(
                        "Ollama health check: HTTP %d (%.0fms)",
                        resp.status_code, elapsed_ms,
                    )
        except Exception as e:
            elapsed_ms = (time.monotonic() - start) * 1000
            self._status.ollama_latency_ms = round(elapsed_ms, 1)
            self._status.ollama_state = OllamaState.UNHEALTHY
            self._status.consecutive_ollama_failures += 1
            logger.warning("Ollama health check failed (%.0fms): %s", elapsed_ms, e)

    async def _check_gpu(self) -> None:
        """Check GPU responsiveness via the GPU backend.

        A lockup (query hangs > gpu_timeout seconds) is a strong signal
        the GPU driver is wedged, which often precedes or accompanies a
        GPU crash.  A query that exits with an error is counted apart from
        a hang and logged with nvidia-smi's own message, once per episode.
        """
        from bastion.gpu import get_backend
        from bastion.gpu.nvidia import NvidiaBackend, ProbeOutcome
        from bastion.health import note_gpu_reading

        backend = get_backend()
        start = time.monotonic()

        if isinstance(backend, NvidiaBackend):
            probe, reading = await backend.read(self._gpu_timeout)
            # The same answer counts for the gate: when the snapshot loop hangs,
            # this check may be the one that takes the second reading.
            note_gpu_reading(reading)
            elapsed_ms = (time.monotonic() - start) * 1000
            self._status.gpu_query_latency_ms = round(elapsed_ms, 1)
            previous = self._status.gpu_state

            if probe.outcome is ProbeOutcome.RESPONSIVE:
                self._status.gpu_state = GPUState.RESPONSIVE
                self._status.consecutive_gpu_timeouts = 0
                self._status.consecutive_gpu_failures = 0
                self._status.gpu_error = None
            elif probe.outcome is ProbeOutcome.TIMEOUT:
                self._status.gpu_state = GPUState.TIMEOUT
                self._status.consecutive_gpu_timeouts += 1
                logger.warning(
                    "GPU query timed out after %ds \u2014 possible GPU lockup",
                    self._gpu_timeout,
                )
            elif probe.outcome is ProbeOutcome.DRIVER_MISMATCH:
                self._status.gpu_state = GPUState.DRIVER_MISMATCH
                self._status.consecutive_gpu_failures += 1
                self._status.gpu_error = probe.detail
                if previous != GPUState.DRIVER_MISMATCH:
                    logger.error("%s (nvidia-smi: %s)", DRIVER_MISMATCH_REASON, probe.detail)
            elif probe.outcome is ProbeOutcome.FAILED:
                self._status.gpu_state = GPUState.FAILED
                self._status.consecutive_gpu_failures += 1
                self._status.gpu_error = probe.detail
                if previous != GPUState.FAILED:
                    logger.warning("GPU query failed: %s", probe.detail)
            else:
                # This backend is only chosen when nvidia-smi was there at startup,
                # so its absence now is a failure, not "no GPU monitoring".
                self._status.gpu_state = GPUState.FAILED
                self._status.consecutive_gpu_failures += 1
                self._status.gpu_error = "nvidia-smi is no longer installed"
                if previous != GPUState.FAILED:
                    logger.warning("GPU query failed: %s", self._status.gpu_error)
        else:
            # Stub or other backend — no GPU monitoring
            self._status.gpu_state = GPUState.UNAVAILABLE
            self._status.gpu_query_latency_ms = None
