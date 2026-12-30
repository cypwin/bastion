"""Four things about this machine that you would want to be told, in plain sentences.

A model that runs from RAM, RAM that is running short, a program that the kernel ended for
lack of RAM, and a program outside Ollama that holds the card's memory. Each check answers
yes, no or "not checked": a reading that failed is never shown as fine.

The limits are shares of the machine they run on, so they fit any machine.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from bastion.hostproc import clean_name, machine_fingerprint, start_ticks
from bastion.programs import REST, Reading, gb

GB = 2**30
MB = 2**20

# A model counts as running from RAM when this much of it is off the card.
MODEL_IN_RAM_BYTES = GB
MODEL_IN_RAM_SHARE = 0.05
# RAM is short under a tenth of it or 4 GB, whichever is less, or when programs wait for it.
RAM_LEFT_SHARE = 0.10
RAM_LEFT_BYTES = 4 * GB
PRESSURE_PERCENT = 10.0
# Another program holds the card when this much more than your reserve is gone.
CARD_BYTES = GB
# A kill is over in a moment, so it stays on the screen for a while.
KILL_SHOWN_SECONDS = 600.0
# So long after a kill, a unit that goes away is taken to go because of it.
STOPPING_SECONDS = 5.0
# The CPU counts as contested from this share of its threads on.
CPU_BUSY_SHARE = 0.8

Verdict = Literal["warn", "ok", "unknown"]


@dataclass(frozen=True)
class Check:
    """One answer. The key is made of the kind and its subject and of nothing that changes,
    so a warning whose numbers move is still the same warning."""

    key: str
    verdict: Verdict
    text: str
    events: int = 0  # rises when the same thing happened again, not when a figure moves


def memory_pressure() -> float | None:
    """How much of the last minute some program waited for memory, in percent."""
    try:
        text = Path("/proc/pressure/memory").read_text()
    except OSError:
        return None
    found = re.search(r"^some .*?avg60=([\d.]+)", text, re.MULTILINE)
    return float(found[1]) if found else None


def in_ram(size_gb: float, on_card_gb: float) -> bool:
    """Whether so much of a model is off the card that it is worth saying."""
    off = size_gb - on_card_gb
    return off * GB >= MODEL_IN_RAM_BYTES and off >= MODEL_IN_RAM_SHARE * size_gb


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class MachineWarnings:
    """Runs the four checks, and remembers what a single reading can't tell.

    With *once* there is only this one look, as in ``bastion diagnose``: nothing can be
    compared with before, so a first high reading counts, and old kills are told as such.
    """

    def __init__(self, once: bool = False, clock: Callable[[], float] = time.monotonic) -> None:
        self._once = once
        self._clock = clock
        self._kills: dict[str, int] | None = None
        self._all_kills: int | None = None
        self._explained_early = 0  # kills a unit told before the machine's count did
        self._suspects: set[str] = set()  # units that went away with a kill nobody can place
        self._units: dict[str, str] = {}  # by path, the key of a unit at the last reading
        self._counted: Reading | None = None  # the last reading whose kills were counted
        self._killed: dict[str, _Killed] = {}
        self._reserve: float | None = None
        self._card_read_at: float | None = None
        self._card_high = 0  # readings in a row

    def check(
        self,
        reading: Reading,
        status: dict[str, Any] | None = None,
        processes: dict[str, Any] | None = None,
        ledger: dict[str, Any] | None = None,
        pressure: float | None = None,
    ) -> list[Check]:
        """All four, in the order of the module's first lines.

        *status*, *processes* and *ledger* are the broker's answers to ``/broker/status``,
        ``/broker/processes`` and ``/broker/vram``; ``None`` or empty when it gave none.
        """
        processes = processes or {}
        machine = processes.get("machine")
        away = machine is not None and machine != machine_fingerprint()
        return [
            *(_there(check, away) for check in self._models_in_ram(reading, status or {})),
            self._ram_short(reading, pressure),
            *self._killed_for_ram(reading),
            _there(self._card_held(status or {}, processes, ledger or {}, away), away),
        ]

    # 1 ----------------------------------------------------------------------

    def _models_in_ram(self, reading: Reading, status: dict[str, Any]) -> list[Check]:
        kind = "model-in-ram"
        if not status:
            return [Check(kind, "unknown", "Models in RAM: not checked, the broker gave no answer")]
        if status.get("gpu_state") == "unmonitored":
            return [Check(kind, "ok", "Models in RAM: this machine has no card to compare with")]
        if status.get("vram_state") == "unknown":
            return [Check(kind, "unknown", "Models in RAM: not checked, Ollama gave no answer")]
        checks: list[Check] = []
        for model in status.get("loaded_models") or []:
            name = clean_name(str(model.get("name", "?")))
            size, on_card = _number(model.get("size_bytes")), _number(model.get("size_vram"))
            if not size or on_card is None:
                checks.append(Check(
                    f"{kind}:{name}", "unknown", f"{name}: Ollama gave no figure for where it runs",
                ))
                continue
            if in_ram(size / GB, on_card / GB):
                where = "runs fully from RAM" if on_card <= 0 else (
                    f"runs partly from RAM: {gb(size - on_card)} of {gb(size)}"
                )
                checks.append(Check(
                    f"{kind}:{name}", "warn",
                    f"{name} {where}, so the CPU does that work.{_rivals(reading, name)}",
                ))
        if not checks:
            some = bool(status.get("loaded_models"))
            checks.append(Check(
                kind, "ok", "Every loaded model is on the card" if some else "No model is loaded",
            ))
        return checks

    # 2 ----------------------------------------------------------------------

    def _ram_short(self, reading: Reading, pressure: float | None) -> Check:
        if reading.ram_total <= 0:
            return Check("ram-short", "unknown", "RAM: not checked, it could not be read")
        left = f"{gb(reading.ram_available)} of {gb(reading.ram_total)}"
        low = reading.ram_available < min(RAM_LEFT_SHARE * reading.ram_total, RAM_LEFT_BYTES)
        waiting = pressure is not None and pressure >= PRESSURE_PERCENT
        if not low and not waiting:
            unread = "" if pressure is not None else " (memory pressure can't be read here)"
            return Check("ram-short", "ok", f"Enough RAM is left: {left}{unread}")
        rows = [row for row in reading.programs if row.name != REST and row.ram]
        rows.sort(key=lambda row: row.ram or 0, reverse=True)
        biggest = ", ".join(f"{row.name} {gb(row.ram)}" for row in rows[:3])
        slowed = f" Programs wait for it {pressure:.0f} % of the time." if waiting else ""
        users = f" The biggest users: {biggest}." if biggest else ""
        return Check("ram-short", "warn", f"RAM is short: {left} is left.{slowed}{users}")

    # 3 ----------------------------------------------------------------------

    def _killed_for_ram(self, reading: Reading) -> list[Check]:
        kind = "killed"
        rows = {row.key: row for row in reading.programs if row.kills is not None}
        if not rows and reading.kills is None:
            return [Check(kind, "unknown", "Programs ended for lack of RAM: not checked here")]
        now = self._clock()
        if reading is not self._counted:  # a slow machine shows us the same one again
            self._counted = reading
            self._count_kills(reading, {key: row.kills or 0 for key, row in rows.items()}, now)
        self._killed = {
            key: one for key, one in self._killed.items() if now - one.at < KILL_SHOWN_SECONDS
        }
        if self._killed:
            return [
                Check(key, "warn", _kill_text(one, self._once), one.count)
                for key, one in self._killed.items()
            ]
        return [Check(kind, "ok", "The system ended no program for lack of RAM")]

    def _count_kills(self, reading: Reading, counts: dict[str, int], now: float) -> None:
        rows = {row.key: row for row in reading.programs}
        explained = 0
        for key, count in counts.items():
            if self._once:
                before = 0
            elif self._kills is None:
                before = count  # the first look: these happened before we came
            else:
                before = self._kills.get(key, 0)  # a unit that is new started at zero
            if count > before:
                explained += count - before
                row = rows[key]
                self._note(now, f"killed:{row.path}", count - before, f"{row.name} ({row.kind})")
        # A unit whose count can't be read this time keeps the one it had.
        self._kills = {k: n for k, n in (self._kills or {}).items() if k in rows} | counts

        # systemd stops a service whose program was ended, and starts it again under a new
        # folder with a count of zero. Only the machine's own count still knows.
        units = {row.path: key for key, row in rows.items() if key.startswith("unit:")}
        gone = self._units.keys() - units.keys()
        replaced = {path for path, key in units.items() if self._units.get(path, key) != key}
        self._units = units
        ever = reading.kills
        if ever is None:
            self._explained_early += explained
            return
        rise = ever - (0 if self._once else ever if self._all_kills is None else self._all_kills)
        self._all_kills = ever
        early = self._explained_early  # told by a unit before the machine's count had it
        self._explained_early = max(0, explained - max(0, rise - early))
        if rise - explained - early > 0:
            self._note(now, "killed", rise - explained - early, _restarted(replaced))
            self._suspects = set(gone)
            return
        unnamed = self._killed.get("killed")
        if unnamed is None or unnamed.place:
            return
        # The unit went away with the kill, and is there again now.
        soon = now - unnamed.at < STOPPING_SECONDS
        if back := _restarted(self._suspects & units.keys() | (replaced if soon else set())):
            self._killed["killed"] = replace(unnamed, place=back)
        elif soon:
            self._suspects |= gone  # to stop a service takes a moment

    def _note(self, now: float, key: str, count: int, place: str) -> None:
        """Kills in one place add up while they are shown."""
        old = self._killed.get(key)
        self._killed[key] = _Killed(now, count + (old.count if old else 0), place or (
            old.place if old else ""
        ))

    # 4 ----------------------------------------------------------------------

    def _card_held(
        self,
        status: dict[str, Any],
        processes: dict[str, Any],
        ledger: dict[str, Any],
        away: bool,
    ) -> Check:
        if status.get("gpu_state") == "unmonitored":
            return Check("card", "ok", "The card's other users: this machine has no card")
        used = _number((status.get("gpu") or {}).get("vram_used_mb"))
        read_at = _number(processes.get("gpu_collected_at"))
        self._learn_reserve(ledger)
        if used is None or read_at is None or self._reserve is None:
            self._card_high = 0
            return Check("card", "unknown", "The card's other users: not checked, no reading")

        listed = processes.get("gpu_processes")
        rows = [
            row for row in (listed if isinstance(listed, list) else [])
            if isinstance(row, dict) and _number(row.get("vram_mb"))
            # The list is up to half a minute old. Here we can see who has ended since.
            and (away or not _has_ended(row))
        ]
        ollamas = sum(row["vram_mb"] for row in rows if row.get("role"))
        models = sum(_number(m.get("size_vram")) or 0 for m in status.get("loaded_models") or [])
        outside = max(0.0, used * MB - max(ollamas * MB, models))
        if outside < self._reserve + CARD_BYTES:
            self._card_high = 0
            self._card_read_at = read_at
            return Check("card", "ok", f"Outside Ollama, {gb(outside)} of the card is used")
        # The list of programs on the card is renewed twice a minute. Counting those
        # readings, and not ours, keeps a model that is just loading from looking like two.
        if read_at != self._card_read_at:
            self._card_read_at = read_at
            self._card_high += 1
        if self._card_high < 2 and not self._once:
            return Check(
                "card", "ok", "The card's other users: one high reading, looking again",
            )
        # Nobody outside can hold more than all of them together: such a row is a runner
        # that ended since the list was made, and has lost its role.
        strangers = [
            row for row in rows if not row.get("role") and row["vram_mb"] * MB <= outside
        ]
        biggest = max(strangers, key=lambda row: row["vram_mb"], default=None)
        reserve = f"Your reserve for them is {gb(self._reserve)}"
        if biggest is not None and biggest["vram_mb"] * MB >= CARD_BYTES:
            name = clean_name(str(biggest.get("name") or "a program"))
            pid = "" if away else f" (PID {biggest.get('pid')})"
            return Check(f"card:{name}", "warn", (
                f"{name}{pid} holds {gb(biggest['vram_mb'] * MB)} of the card. "
                f"All programs outside Ollama hold {gb(outside)}. {reserve}."
            ))
        return Check("card", "warn", (
            f"Programs outside Ollama hold {gb(outside)} of the card. {reserve}."
        ))

    def _learn_reserve(self, ledger: dict[str, Any]) -> None:
        """``gpu.non_ollama_reserve_gb``, worked out from the ledger: the part of the card
        that is in none of its rows. While nothing is available the sum can't tell."""
        parts = [_number(ledger.get(f"{part}_bytes")) for part in (
            "total", "safety_margin", "allocated", "reserved", "available",
        )]
        if None not in parts and parts[4]:
            total, *taken = [part or 0.0 for part in parts]
            self._reserve = max(0.0, total - sum(taken))


def _rivals(reading: Reading, model: str) -> str:
    """Who else wants the CPU, when the model runs on this machine and the CPU is busy."""
    here = any(row.kind == "model" and model in row.name for row in reading.programs)
    if not here or reading.cores is None or reading.cores < CPU_BUSY_SHARE * reading.threads:
        return ""
    others = [row for row in reading.programs if row.kind != "model" and row.name != REST]
    rival = max(others, key=lambda row: row.cores or 0.0, default=None)
    if rival is None or (rival.cores or 0.0) < 1.0:
        return ""
    return f" Others want the CPU too: {rival.name} uses {rival.cores:.1f} cores."


@dataclass(frozen=True)
class _Killed:
    at: float
    count: int
    place: str  # where, or "" when nobody can say


def _restarted(paths: Iterable[str]) -> str:
    name = min(paths, default="").rpartition("/")[2]
    return f"probably {clean_name(name)}, which has restarted" if name else ""


def _kill_text(one: _Killed, ever: bool) -> str:
    what = "a program" if one.count == 1 else f"{one.count} programs"
    where = f" in {one.place}" if one.place and not one.place.startswith("probably") else ""
    text = f"The system ended {what}{where} for lack of RAM"
    if one.place and not where:
        text += f": {one.place}"
    if ever:
        text += " since it started" if where else " since this machine started"
    return f"{text}."


def _has_ended(row: dict[str, Any]) -> bool:
    """Whether this machine's kernel no longer knows the program of a row."""
    pid, ticks = row.get("pid"), row.get("start_ticks")
    return type(pid) is int and ticks is not None and start_ticks(pid) != ticks


def _there(check: Check, away: bool) -> Check:
    """A check of the broker's machine, said to be so when that is not this one."""
    if not away or check.verdict == "ok":
        return check
    return replace(check, text=f"On the broker's machine: {check.text}")
