"""What uses the CPU and RAM of this machine, one row per service, app and terminal tab.

The kernel keeps totals for each of these (a "unit", through cgroup v2), and they count
processes that have ended: a build made of one-second processes shows up here, and a list
of processes misses it. A model gets a row of its own, taken out of Ollama's.

The dashboard and ``bastion diagnose`` read the machine with this, with the permissions of
the person who sits there. The broker does not import it. It is asked only for what it
alone knows: which models are loaded, and what each program holds on the card.

The rules were tried on a real machine on 2026-12-23. The rows added up to 4.99 of the
4.97 cores in use.
"""

from __future__ import annotations

import os
import re
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import psutil  # type: ignore[import-untyped]

from bastion.hostproc import clean_name, machine_fingerprint, process_name
from bastion.process_story import model_file, unit_path

ROOT = "/sys/fs/cgroup"
REST = "in no program"
_UNSEEN = "(not visible from here)"
_clock = time.monotonic
_TOO_SOON = 0.5  # seconds after a reading in which a rate would be mostly rounding

# What starts other programs, and so does not name a terminal tab.
_SHELLS = frozenset({
    "bash", "sh", "zsh", "fish", "dash", "env", "sudo", "su", "bwrap", "timeout", "nice",
    "tmux", "screen", "script", "systemd-run",
})
_HEX = "[0-9a-f]"
_UUID = rf"{_HEX}{{8}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{12}}"
_OUTER_UNIT = re.compile(
    r"((?:/[^/]+)*?/(?!user@\d+\.service(?:/|$))[^/]+\.(?:service|scope))(?:/.*)?"
)


@dataclass(frozen=True)
class Process:
    """One process, with figures of its own. Memory it shares is counted in each sharer."""

    pid: int
    name: str
    ppid: int
    started: float  # tells a process from a later one with the same PID
    cpu_seconds: float
    ram: int
    unit: str  # the path of its unit, "" when unknown
    cores: float | None = None


@dataclass(frozen=True)
class LoadedModel:
    """A model that is loaded in the Ollama behind the broker. ``None``: no figure."""

    name: str
    size: int | None  # on the card and in RAM together
    on_card: int | None
    file: str | None = None  # its name in Ollama's store, "sha256-…"

    @property
    def in_ram(self) -> int | None:
        if self.size is None or self.on_card is None:
            return None
        return max(0, self.size - self.on_card)


@dataclass(frozen=True)
class BrokerView:
    """What only the broker knows. The PIDs are of this machine, or left out."""

    roles: dict[int, str] = field(default_factory=dict)  # "ollama", "runner", "bastion"
    models: list[LoadedModel] = field(default_factory=list)
    card: dict[int, int] = field(default_factory=dict)  # PID to bytes on the card
    elsewhere: bool = False  # the broker runs on another machine or in a container
    too_old: bool = False  # it answers, but doesn't say which machine its PIDs belong to


def broker_view(
    status: dict[str, Any] | None,
    processes: dict[str, Any] | None,
    files: Mapping[str, str | None] | None = None,
) -> BrokerView:
    """The broker's answers to ``/broker/status`` and ``/broker/processes``, for the reader.

    *files* maps a model to its file. A broker on another machine, or in a container, has
    other PIDs and other programs, so of its answers nothing is used here.
    """
    if not processes:
        return BrokerView()
    if processes.get("machine") is None:
        return BrokerView(too_old=True)
    if processes["machine"] != machine_fingerprint():
        return BrokerView(elsewhere=True)
    # Whatever answers on the port: what is not of the expected kind is left out.
    owned = processes.get("own_pids")
    roles = {
        int(pid): str(role) for pid, role in (owned if isinstance(owned, dict) else {}).items()
        if str(pid).isdecimal()
    }
    models = [
        LoadedModel(
            name=str(model.get("name", "?")),
            size=_whole(model.get("size_bytes")) or None,
            on_card=_whole(model.get("size_vram")),
            file=(files or {}).get(str(model.get("name"))),
        )
        for model in _dicts((status or {}).get("loaded_models"))
    ]
    card = {
        pid: held * 2**20 for row in _dicts(processes.get("gpu_processes"))
        if (pid := _whole(row.get("pid"))) and (held := _whole(row.get("vram_mb")))
    }
    return BrokerView(roles=roles, models=models, card=card)


def _dicts(rows: Any) -> list[dict[str, Any]]:
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _whole(value: Any) -> int | None:
    return value if type(value) is int else None


def file_of_model(shown: Any) -> str | None:
    """The model's file in Ollama's answer to ``/api/show``."""
    text = shown.get("modelfile") if isinstance(shown, dict) else None
    found = re.search(r"^FROM .*?(sha256-[0-9a-f]{64})\s*$", str(text), re.MULTILINE)
    return found[1] if found else None


@dataclass
class Program:
    """One row. Its totals belong to the group, not to any one of its processes."""

    key: str
    name: str
    kind: str
    cores: float | None = None  # None until there are two readings to compare
    ram: int | None = None
    cpu_seconds: float | None = None
    card: int | None = None
    processes: list[Process] = field(default_factory=list)
    ollamas_figure: bool = False  # its RAM is what Ollama says, not what the kernel says
    kills: int | None = None  # how often the kernel ended a process in it for lack of RAM
    path: str = ""


@dataclass(frozen=True)
class Reading:
    """The whole machine at one moment. The last program is always the unexplained rest."""

    programs: list[Program]
    cores: float | None
    threads: int
    ram_total: int
    ram_available: int
    kills: int | None = None  # how often the kernel ended a program for lack of RAM, ever


@dataclass(frozen=True)
class _Unit:
    path: str
    inode: int  # a restarted service has a new folder under the old name
    cpu_seconds: float
    ram: int | None  # None: the kernel keeps no memory totals here
    kills: int | None


# ---------------------------------------------------------------------------
# Reading the kernel
# ---------------------------------------------------------------------------


def _busy_seconds() -> float:
    """CPU time of the whole machine, without idling and without waiting for a disk."""
    times = psutil.cpu_times()
    idle = times.idle + getattr(times, "iowait", 0.0)
    # Linux counts the time of guests in "user" already.
    guests = getattr(times, "guest", 0.0) + getattr(times, "guest_nice", 0.0)
    return sum(times) - idle - guests


def _memory() -> tuple[int, int]:
    memory = psutil.virtual_memory()
    return memory.total, memory.available


def _all_kills() -> int | None:
    """The machine's own count. It outlives a service that is started again."""
    try:
        with open("/proc/vmstat") as lines:
            for line in lines:
                if line.startswith("oom_kill "):
                    return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def _outer_unit(path: str) -> str:
    """The outermost unit a cgroup path lies in: the first one below a slice."""
    found = _OUTER_UNIT.fullmatch(path)
    return found[1] if found else ""


def scan_processes() -> list[Process]:
    """Every process that can be seen from here."""
    seen: list[Process] = []
    for proc in psutil.process_iter(["ppid", "cpu_times", "memory_info", "create_time"]):
        info = proc.info
        try:
            times, memory = info.get("cpu_times"), info.get("memory_info")
            seen.append(Process(
                pid=proc.pid,
                name=process_name(proc),
                ppid=info.get("ppid") or 0,
                started=info.get("create_time") or 0.0,
                cpu_seconds=times.user + times.system if times else 0.0,
                ram=memory.rss if memory else 0,
                unit=unit_path(proc.pid),
            ))
        except psutil.Error:
            continue  # it ended during the scan
    return seen


def _figures(file: str) -> dict[str, int]:
    with open(file) as lines:
        return {key: int(value) for key, value in (line.split() for line in lines)}


def _units() -> Iterator[_Unit]:
    """Every outermost unit with its totals. One that ends meanwhile is left out."""
    for folder, below, _files in os.walk(ROOT):
        path = folder[len(ROOT):]
        if not path or _outer_unit(path) != path:
            continue
        below[:] = []  # what lies inside is in the totals already
        try:
            unit = _Unit(
                path=path,
                inode=os.stat(folder).st_ino,
                cpu_seconds=_figures(f"{folder}/cpu.stat")["usage_usec"] / 1e6,
                ram=_unit_ram(folder),
                kills=_kills(folder),
            )
        except (OSError, KeyError, ValueError):
            continue
        yield unit


def _unit_ram(folder: str) -> int | None:
    """Private memory, and the larger of shared memory and mapped files.

    Mapped files count: a private llama-server holds its model that way. They overlap with
    shared memory, so it is the larger of the two and not the sum. Plain file cache does
    not count, because it is free for the taking.
    """
    try:
        memory = _figures(f"{folder}/memory.stat")
    except FileNotFoundError:
        return None
    return memory["anon"] + max(memory["shmem"], memory["file_mapped"])


def _kills(folder: str) -> int | None:
    try:
        return _figures(f"{folder}/memory.events").get("oom_kill")
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _plain(name: str) -> str:
    return re.sub(rf"\\x({_HEX}{{2}})", lambda m: chr(int(m[1], 16)), name)


def _label(path: str) -> tuple[str, str]:
    """The name and kind of a unit. "" as the name: its main process names it better."""
    unit = path.rpartition("/")[2]
    base, _, suffix = unit.rpartition(".")
    of_user = "/user@" in path
    if unit == "init.scope":
        return "systemd", "your desktop session" if of_user else "the system itself"
    if re.fullmatch(rf"run-[ru]?{_HEX}+", base):
        # The description of such a unit is its whole command line, so it is never read.
        return "", "started by systemd-run"
    if m := re.fullmatch(rf"(?:docker|libpod|cri-containerd|crio)-({_HEX}{{64}})", base):
        return m[1][:12], "container"
    if suffix == "service":
        name = re.sub(r"^app-(?:gnome-)?", "", _plain(base.partition("@")[0]))
        return name, "desktop service" if of_user else "system service"
    if m := re.fullmatch(rf"snap\.([^.]+)\..+?-{_UUID}", base):
        return m[1], "app"
    if re.fullmatch(rf"(?:vte|tmux)-spawn-{_UUID}", base):
        return "", "terminal tab"
    if re.fullmatch(r"session-c?\d+", base):
        return "", "login session"
    if m := re.fullmatch(r"app-(?:flatpak-|gnome-|kde-)?(.+?)-\d+", base):
        return _plain(m[1]), "app"
    return _plain(base), "other"


def _main_process(processes: list[Process]) -> str:
    """The oldest process that is not a shell names the group."""
    by_age = sorted(processes, key=lambda one: (one.started, one.pid))
    for one in by_age:
        # A sandbox may start its program through an open file, whose name is a number.
        if one.name not in _SHELLS and not one.name.isdigit():
            return one.name
    return by_age[0].name if by_age else _UNSEEN


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _match_models(
    runners: list[Process], models: list[LoadedModel],
) -> dict[int, list[LoadedModel]]:
    """Which models each runner may be serving. More than one: nobody can say which."""
    if len(runners) == 1 and len(models) == 1:
        return {runners[0].pid: models}
    found: dict[int, list[LoadedModel]] = {}
    for runner in runners:
        file = model_file(runner.pid)
        found[runner.pid] = [one for one in models if file and one.file == file]
    known = {model.name for matched in found.values() for model in matched}
    left = [model for model in models if model.name not in known]
    return {pid: matched or left for pid, matched in found.items()}


def _model_row(
    runner: Process, models: list[LoadedModel], card: int | None, only_runner: bool,
) -> Program:
    """*only_runner* is false when another runner may serve the same model, as during a swap."""
    names = " or ".join(clean_name(model.name) for model in models)
    row = Program(
        key=f"model:{runner.pid}:{runner.started}",
        name=names or f"a model ({runner.name})",
        kind="model",
        cores=runner.cores,
        ram=runner.ram,
        cpu_seconds=runner.cpu_seconds,
        card=card,
        processes=[runner],
        path=runner.unit,
    )
    if len(models) == 1 and only_runner and (in_ram := models[0].in_ram) is not None:
        row.card = models[0].on_card
        # The card's driver charges its own memory to no program, so the kernel's figure
        # for a split model can be far too low. Ollama knows what it put where. A model on
        # the card still has a runner that needs RAM of its own, which only the kernel sees.
        if in_ram > runner.ram:
            row.ram, row.ollamas_figure = in_ram, True
    return row


# ---------------------------------------------------------------------------
# Figures as text, the same on the screen and in a terminal
# ---------------------------------------------------------------------------


def gb(size: float | None) -> str:
    return "-" if size is None else f"{size / 2**30:.1f} GB"


def _cpu_time(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.0f} s"
    hours, minutes = divmod(int(seconds // 60), 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def who(row: Program) -> str:
    """The PID of a single process, or how many there are."""
    if len(row.processes) == 1:
        return f"PID {row.processes[0].pid}"
    return str(len(row.processes)) if row.processes else "-"


HEADINGS = ("Program", "Processes", "Cores", "RAM", "Card", "CPU time")


def cells(row: Program) -> tuple[str, str, str, str, str, str]:
    """One row under :data:`HEADINGS`. A star marks a figure that is Ollama's own."""
    return (
        row.name,
        who(row),
        "-" if row.cores is None else f"{row.cores:.1f}",
        gb(row.ram) + ("*" if row.ollamas_figure else ""),
        gb(row.card),
        _cpu_time(row.cpu_seconds),
    )


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Past:
    """What a later reading is compared with."""

    at: float = 0.0
    busy: float = 0.0
    units: dict[tuple[str, int], float] = field(default_factory=dict)
    processes: dict[tuple[int, float], float] = field(default_factory=dict)


class ProgramReader:
    """Reads the machine, and compares with its last reading to say how many cores are in use."""

    def __init__(self) -> None:
        self._past: list[_Past] = []  # the last two readings, the older one first

    def read(self, broker: BrokerView | None = None) -> Reading:
        """The machine now. The first reading has no cores: a rate needs two."""
        broker = broker or BrokerView()
        now, busy = _clock(), _busy_seconds()
        kills = _all_kills()  # before the units: what falls in between, they explain
        # The kernel counts in steps of 10 ms. Right after a reading, as with [r], the one
        # before it gives a steadier rate.
        fresh = bool(self._past) and now - self._past[-1].at < _TOO_SOON
        last = (self._past[0] if fresh else self._past[-1]) if self._past else _Past()
        elapsed = now - last.at if self._past else 0.0

        def rate(current: float, before: float | None) -> float | None:
            if before is None or elapsed <= 0:
                return None
            return max(0.0, (current - before) / elapsed)

        processes = [
            replace(one, cores=rate(one.cpu_seconds, last.processes.get((one.pid, one.started))))
            for one in scan_processes()
        ]
        runners = [one for one in processes if broker.roles.get(one.pid) == "runner"]
        others = [one for one in processes if broker.roles.get(one.pid) != "runner"]
        matched = _match_models(runners, broker.models)
        served = Counter(model.name for models in matched.values() for model in models)
        rows = [
            _model_row(
                runner, matched[runner.pid], broker.card.get(runner.pid),
                only_runner=all(served[model.name] == 1 for model in matched[runner.pid]),
            )
            for runner in runners
        ]

        units = list(_units()) if os.path.exists(f"{ROOT}/cgroup.controllers") else []
        rows += self._unit_rows(units, others, runners, rate, last)
        # What runs in no unit gets a row by itself: everything in a container or on a Mac,
        # and the helpers of a mounted drive. The kernel's own threads hold no RAM.
        paths = {unit.path for unit in units}
        rows += [
            Program(
                key=f"process:{one.pid}:{one.started}", name=one.name, kind="process",
                cores=one.cores, ram=one.ram, cpu_seconds=one.cpu_seconds, processes=[one],
            )
            for one in others if one.ram and _outer_unit(one.unit) not in paths
        ]
        for row in rows:
            held = [broker.card[one.pid] for one in row.processes if one.pid in broker.card]
            if held and row.kind != "model":
                row.card = sum(held)

        total, available = _memory()
        cores = rate(busy, last.busy)
        rows.sort(key=lambda row: (row.cores or 0.0, row.ram or 0), reverse=True)
        rows.append(Program(
            key="rest", name=REST, kind="",
            # The kernel itself, the driver, and what can't be seen from here.
            cores=None if cores is None else max(0.0, cores - sum(r.cores or 0.0 for r in rows)),
            ram=max(0, total - available - sum(r.ram or 0 for r in rows)),
        ))

        if not fresh:
            self._past = [*self._past[-1:], _Past(
                now, busy,
                {(unit.path, unit.inode): unit.cpu_seconds for unit in units},
                {(one.pid, one.started): one.cpu_seconds for one in processes},
            )]
        return Reading(rows, cores, os.cpu_count() or 1, total, available, kills)

    def _unit_rows(self, units, others, runners, rate, last) -> Iterator[Program]:  # type: ignore[no-untyped-def]
        inside: dict[str, list[Process]] = defaultdict(list)
        for one in others:
            inside[_outer_unit(one.unit)].append(one)
        served: dict[str, list[Process]] = defaultdict(list)
        for one in runners:
            served[_outer_unit(one.unit)].append(one)
        for unit in units:
            name, kind = _label(unit.path)
            members = sorted(inside[unit.path], key=lambda one: one.pid)
            # The runners have rows of their own, so their part comes out of Ollama's.
            models = served[unit.path]
            cores = rate(unit.cpu_seconds, last.units.get((unit.path, unit.inode)))
            if cores is not None:
                cores = max(0.0, cores - sum(one.cores or 0.0 for one in models))
            yield Program(
                key=f"unit:{unit.path}:{unit.inode}",
                name=clean_name(name) if name else _main_process(members),
                kind=kind,
                cores=cores,
                ram=None if unit.ram is None
                else max(0, unit.ram - sum(one.ram for one in models)),
                cpu_seconds=max(0.0, unit.cpu_seconds - sum(one.cpu_seconds for one in models)),
                processes=members,
                kills=unit.kills,
                path=unit.path,
            )
