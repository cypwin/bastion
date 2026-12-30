"""What uses the CPU and RAM: one row per service, app and terminal tab, plus the models.

The kernel's per-unit files are made up here (a folder that looks like ``/sys/fs/cgroup``),
because a test can't start services. The rules they check were tried on a real machine on
2026-12-23: the rows added up to 4.99 of 4.97 cores in use.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import bastion.programs as programs
from bastion.programs import BrokerView, LoadedModel, Process, ProgramReader

GB = 1024**3
USER = "user.slice/user-1000.slice/user@1000.service"
TAB = f"{USER}/app.slice/vte-spawn-12345678-1234-1234-1234-123456789abc.scope"
OLLAMA = "system.slice/ollama.service"


class Machine:
    """A made-up machine: units with totals, processes, and a clock the test moves."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.now = 1000.0
        self.busy = 0.0
        self.memory = (64 * GB, 48 * GB)
        self.processes: list[Process] = []
        (root / "cgroup.controllers").write_text("cpu memory")

    def unit(
        self, path: str, cpu: float, anon: float = 0, shmem: float = 0, mapped: float = 0,
        cache: float = 0, kills: int = 0,
    ) -> None:
        folder = self.root / path
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cpu.stat").write_text(f"usage_usec {int(cpu * 1e6)}\nuser_usec 1\n")
        (folder / "memory.stat").write_text(
            f"anon {int(anon * GB)}\nfile {int((cache + mapped) * GB)}\n"
            f"shmem {int(shmem * GB)}\nfile_mapped {int(mapped * GB)}\n"
        )
        (folder / "memory.events").write_text(f"low 0\noom 0\noom_kill {kills}\n")

    def process(
        self, pid: int, name: str, unit: str, cpu: float = 0.0, ram: float = 0.0,
        ppid: int = 1, started: float = 0.0,
    ) -> None:
        self.processes = [one for one in self.processes if one.pid != pid]
        self.processes.append(Process(
            pid=pid, name=name, ppid=ppid, started=started or float(pid),
            cpu_seconds=cpu, ram=int(ram * GB), unit="/" + unit,
        ))


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    made = Machine(tmp_path)
    monkeypatch.setattr(programs, "ROOT", str(tmp_path))
    monkeypatch.setattr(programs, "_clock", lambda: made.now)
    monkeypatch.setattr(programs, "_busy_seconds", lambda: made.busy)
    monkeypatch.setattr(programs, "_memory", lambda: made.memory)
    monkeypatch.setattr(programs, "scan_processes", lambda: list(made.processes))
    return made


def by_name(reading: programs.Reading) -> dict[str, programs.Program]:
    return {one.name: one for one in reading.programs}


def test_the_first_reading_shows_no_cores(machine: Machine) -> None:
    """One reading gives no rate, and 0.0 would be a false figure."""
    machine.unit("system.slice/a.service", cpu=100)
    reader = ProgramReader()
    first = reader.read()
    assert by_name(first)["a"].cores is None
    assert first.cores is None
    machine.now, machine.busy = 1002.0, 3.0
    machine.unit("system.slice/a.service", cpu=102)
    second = reader.read()
    assert by_name(second)["a"].cores == pytest.approx(1.0)
    assert second.cores == pytest.approx(1.5)


def test_nested_units_are_counted_once(machine: Machine) -> None:
    machine.unit(f"{USER}", cpu=50)
    machine.unit(TAB, cpu=10)
    machine.unit("system.slice/docker.service", cpu=9)
    machine.unit("system.slice/docker.service/inner.service", cpu=8)
    names = [one.path for one in ProgramReader().read().programs if one.path]
    assert sorted(names) == ["/system.slice/docker.service", f"/{TAB}"]


def test_a_restarted_service_starts_again(machine: Machine) -> None:
    """It keeps its name and gets a new folder, whose counters begin at zero."""
    machine.unit("system.slice/a.service", cpu=100)
    reader = ProgramReader()
    reader.read()
    (machine.root / "system.slice/a.service").rename(machine.root / "old")
    machine.now, machine.busy = 1002.0, 1.0
    machine.unit("system.slice/a.service", cpu=1)
    assert by_name(reader.read())["a"].cores is None


def test_ram_is_private_memory_and_the_larger_of_shared_and_mapped(machine: Machine) -> None:
    machine.unit("system.slice/a.service", cpu=0, anon=1, shmem=2, mapped=3, cache=15)
    assert by_name(ProgramReader().read())["a"].ram == 4 * GB


def test_the_rest_is_in_no_program(machine: Machine) -> None:
    machine.unit("system.slice/a.service", cpu=0, anon=2)
    reader = ProgramReader()
    reader.read()
    machine.now, machine.busy = 1001.0, 3.0
    machine.unit("system.slice/a.service", cpu=1, anon=2)
    rest = reader.read().programs[-1]
    assert (rest.name, rest.ram, rest.cores) == ("in no program", 14 * GB, pytest.approx(2.0))
    # More than the whole machine is a rounding matter, never a negative row.
    machine.unit("system.slice/a.service", cpu=9, anon=20)
    machine.now, machine.busy = 1002.0, 3.5
    rest = reader.read().programs[-1]
    assert (rest.ram, rest.cores) == (0, 0.0)


@pytest.mark.parametrize(("path", "name", "kind"), [
    ("system.slice/ollama.service", "ollama", "system service"),
    ("system.slice/system-getty.slice/getty@tty1.service", "getty", "system service"),
    (f"{USER}/app.slice/ollama.service", "ollama", "desktop service"),
    (f"{USER}/app.slice/app-gnome-org.gnome.Evolution\\x2dalarm-7176.scope",
     "org.gnome.Evolution-alarm", "app"),
    (f"{USER}/app.slice/snap.firefox.firefox-12345678-1234-1234-1234-123456789abc.scope",
     "firefox", "app"),
    ("system.slice/docker-" + "ab" * 32 + ".scope", "abababababab", "container"),
    (f"{USER}/init.scope", "systemd", "your desktop session"),
    ("init.scope", "systemd", "the system itself"),
    (f"{USER}/app.slice/odd\\x1b[31m[x].service", "odd\ufffd[31m[x]", "desktop service"),
])
def test_what_a_unit_is_called(machine: Machine, path: str, name: str, kind: str) -> None:
    machine.unit(path, cpu=0)
    found = ProgramReader().read().programs[0]
    assert (found.name, found.kind) == (name, kind)


def test_a_terminal_tab_is_named_by_what_runs_in_it(machine: Machine) -> None:
    machine.unit(TAB, cpu=0)
    machine.process(10, "bash", TAB)
    assert by_name(ProgramReader().read())["bash"].kind == "terminal tab"
    machine.process(11, "claude", TAB, ppid=10)
    machine.process(12, "pytest", TAB + "/deeper", ppid=11)
    found = by_name(ProgramReader().read())["claude"]
    assert [one.pid for one in found.processes] == [10, 11, 12]


def test_a_transient_unit_never_shows_its_own_text(machine: Machine) -> None:
    machine.unit(f"{USER}/claude.slice/run-r45fe.scope", cpu=0)
    found = ProgramReader().read().programs[0]
    assert (found.name, found.kind) == ("(not visible from here)", "started by systemd-run")


def test_a_process_carries_its_own_cores(machine: Machine) -> None:
    machine.unit(TAB, cpu=10)
    machine.process(11, "claude", TAB, cpu=5)
    machine.process(12, "pytest", TAB, cpu=5)
    reader = ProgramReader()
    reader.read()
    machine.now, machine.busy = 1002.0, 4.0
    machine.unit(TAB, cpu=14)  # one-second processes came and went in between
    machine.process(11, "claude", TAB, cpu=6)
    machine.process(12, "pytest", TAB, cpu=0.5, started=999.0)  # another process, same PID
    tab = by_name(reader.read())["claude"]
    assert tab.cores == pytest.approx(2.0)
    assert {one.pid: one.cores for one in tab.processes} == {11: pytest.approx(0.5), 12: None}


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

QWEN = LoadedModel(name="qwen3.8:27b", size=int(19.5 * GB), on_card=int(15.4 * GB))
NOMIC = LoadedModel(name="nomic-embed-text:latest", size=GB, on_card=GB)


def with_runners(machine: Machine, *pids: int) -> None:
    machine.unit(OLLAMA, cpu=100, anon=3)
    machine.process(812, "ollama", OLLAMA, cpu=4, ram=0.5)
    for pid in pids:
        machine.process(pid, "llama-server", OLLAMA, cpu=20, ram=1, ppid=812)


def test_a_model_gets_a_row_of_its_own(machine: Machine) -> None:
    with_runners(machine, 4711)
    view = BrokerView(roles={812: "ollama", 4711: "runner"}, models=[QWEN], card={4711: 16 * GB})
    reader = ProgramReader()
    reader.read(view)
    machine.now, machine.busy = 1002.0, 25.0
    machine.unit(OLLAMA, cpu=120, anon=3)
    machine.process(812, "ollama", OLLAMA, cpu=5, ram=0.5)
    machine.process(4711, "llama-server", OLLAMA, cpu=39, ram=1, ppid=812)
    rows = by_name(reader.read(view))
    model, server = rows["qwen3.8:27b"], rows["ollama"]
    assert model.cores == pytest.approx(9.5)
    assert model.ram == QWEN.size - QWEN.on_card and model.ollamas_figure
    assert model.card == QWEN.on_card
    assert [one.pid for one in model.processes] == [4711]
    # What the runner used is not counted a second time under the server.
    assert server.cores == pytest.approx(0.5)
    assert server.ram == 2 * GB
    assert [one.pid for one in server.processes] == [812]


def test_a_model_on_the_card_still_has_a_runner_in_ram(machine: Machine) -> None:
    machine.unit(OLLAMA, cpu=1, anon=8.5)
    machine.process(812, "ollama", OLLAMA, ram=0.5)
    machine.process(4711, "llama-server", OLLAMA, ram=8, ppid=812)
    view = BrokerView(roles={4711: "runner"}, models=[LoadedModel("q", 20 * GB, 20 * GB)])
    rows = by_name(ProgramReader().read(view))
    assert (rows["q"].ram, rows["q"].ollamas_figure, rows["q"].card) == (8 * GB, False, 20 * GB)
    assert rows["ollama"].ram == GB // 2
    assert rows[programs.REST].ram == 16 * GB - 8 * GB - GB // 2


def test_one_model_and_two_runners_is_not_counted_twice(machine: Machine, monkeypatch) -> None:
    """During a swap the old runner is still there, and nobody can say which is which."""
    monkeypatch.setattr(programs, "model_file", lambda _pid: None)
    with_runners(machine, 4711, 4712)
    view = BrokerView(roles={4711: "runner", 4712: "runner"}, models=[QWEN])
    rows = [one for one in ProgramReader().read(view).programs if one.kind == "model"]
    assert [(one.name, one.ram, one.ollamas_figure) for one in rows] == [
        ("qwen3.8:27b", GB, False)] * 2


def test_two_runners_are_told_apart_by_their_model_file(machine: Machine, monkeypatch) -> None:
    with_runners(machine, 4711, 4712)
    files = {4711: "sha256-n", 4712: "sha256-q"}
    monkeypatch.setattr(programs, "model_file", files.get)
    view = BrokerView(roles={812: "ollama", 4711: "runner", 4712: "runner"}, models=[
        LoadedModel(QWEN.name, QWEN.size, QWEN.on_card, file="sha256-q"),
        LoadedModel(NOMIC.name, NOMIC.size, NOMIC.on_card, file="sha256-n"),
    ])
    rows = by_name(ProgramReader().read(view))
    assert [one.pid for one in rows["qwen3.8:27b"].processes] == [4712]
    assert [one.pid for one in rows["nomic-embed-text:latest"].processes] == [4711]


def test_two_names_for_one_file_are_both_shown(machine: Machine, monkeypatch) -> None:
    with_runners(machine, 4711, 4712)
    monkeypatch.setattr(programs, "model_file", {4711: "sha256-q", 4712: "sha256-n"}.get)
    view = BrokerView(roles={4711: "runner", 4712: "runner"}, models=[
        LoadedModel("qwen3.8:27b", 9 * GB, 9 * GB, file="sha256-q"),
        LoadedModel("qwen3.8:27b-128k", 9 * GB, 9 * GB, file="sha256-q"),
        LoadedModel(NOMIC.name, NOMIC.size, NOMIC.on_card, file="sha256-n"),
    ])
    rows = by_name(ProgramReader().read(view))
    both = rows["qwen3.8:27b or qwen3.8:27b-128k"]
    assert not both.ollamas_figure  # whose figure would it be?
    assert both.ram == GB


def test_runners_nobody_can_tell_apart_carry_both_names(machine: Machine, monkeypatch) -> None:
    with_runners(machine, 4711, 4712)
    monkeypatch.setattr(programs, "model_file", lambda _pid: None)
    view = BrokerView(roles={4711: "runner", 4712: "runner"}, models=[QWEN, NOMIC])
    names = [one.name for one in ProgramReader().read(view).programs if one.kind == "model"]
    assert names == ["qwen3.8:27b or nomic-embed-text:latest"] * 2


def test_a_runner_without_a_known_model_is_called_so(machine: Machine) -> None:
    with_runners(machine, 4711)
    rows = ProgramReader().read(BrokerView(roles={4711: "runner"})).programs
    assert [one.name for one in rows if one.kind == "model"] == ["a model (llama-server)"]


def test_a_missing_figure_is_not_a_zero(machine: Machine) -> None:
    with_runners(machine, 4711)
    unknown = LoadedModel("qwen3.8:27b", 9 * GB, None)
    view = BrokerView(roles={4711: "runner"}, models=[unknown])
    row = by_name(ProgramReader().read(view))["qwen3.8:27b"]
    assert (row.ram, row.ollamas_figure, row.card) == (GB, False, None)


def test_a_private_llama_server_is_no_model_of_the_brokers(machine: Machine) -> None:
    machine.unit(TAB, cpu=1, mapped=5)
    machine.process(77, "llama-server", TAB, ram=5)
    rows = by_name(ProgramReader().read(BrokerView(models=[QWEN], card={77: 6 * GB})))
    assert rows["llama-server"].kind == "terminal tab"
    assert rows["llama-server"].card == 6 * GB


# ---------------------------------------------------------------------------
# Without the kernel's units, and for real
# ---------------------------------------------------------------------------


def without(machine: Machine, file: str) -> None:
    """As if the kernel had no such file: it is moved out of the way."""
    (machine.root / file).rename(machine.root / "elsewhere")


def test_without_units_there_is_one_row_per_process(machine: Machine) -> None:
    without(machine, "cgroup.controllers")
    machine.process(11, "claude", "", cpu=5, ram=2)
    machine.process(4711, "llama-server", "", cpu=5, ram=1)
    reader = ProgramReader()
    view = BrokerView(roles={4711: "runner"}, models=[QWEN])
    reader.read(view)
    machine.now, machine.busy = 1002.0, 4.0
    machine.process(11, "claude", "", cpu=7, ram=2)
    rows = by_name(reader.read(view))
    assert rows["claude"].cores == pytest.approx(1.0)
    assert rows["claude"].ram == 2 * GB
    assert rows["qwen3.8:27b"].kind == "model"
    assert rows["in no program"].cores == pytest.approx(1.0)


def test_a_unit_that_ends_during_the_reading_is_left_out(machine: Machine) -> None:
    machine.unit("system.slice/a.service", cpu=1)
    machine.unit("system.slice/b.service", cpu=1)
    without(machine, "system.slice/b.service/cpu.stat")
    assert "b" not in by_name(ProgramReader().read())


def test_a_unit_without_memory_totals_is_kept_with_an_unknown(machine: Machine) -> None:
    machine.unit("system.slice/a.service", cpu=1)
    without(machine, "system.slice/a.service/memory.stat")
    assert by_name(ProgramReader().read())["a"].ram is None


def test_what_runs_in_no_unit_gets_a_row_of_its_own(machine: Machine) -> None:
    """Everything in a container, and the helper of a mounted drive."""
    machine.unit("system.slice/a.service", cpu=1, anon=1)
    machine.process(5, "python", "", ram=2)
    machine.process(6, "mount.ntfs-3g", "system.slice/mnt-data.mount", ram=1)
    machine.process(7, "kworker/0:1", "", ram=0)  # the kernel's own
    rows = by_name(ProgramReader().read())
    assert (rows["python"].ram, rows["mount.ntfs-3g"].ram) == (2 * GB, GB)
    assert rows["python"].kind == "process"
    assert "kworker/0:1" not in rows
    assert rows[programs.REST].ram == 12 * GB


def test_a_second_look_right_away_keeps_the_steady_rate(machine: Machine) -> None:
    """[r] a moment after a timed reading: the kernel counts in steps of 10 ms."""
    machine.unit("system.slice/a.service", cpu=100)
    reader = ProgramReader()
    reader.read()
    machine.now, machine.busy = 1002.0, 2.0
    machine.unit("system.slice/a.service", cpu=102)
    reader.read()
    machine.now, machine.busy = 1002.01, 2.01
    machine.unit("system.slice/a.service", cpu=102.01)
    soon = reader.read()
    assert soon.cores == pytest.approx(1.0, abs=0.02)
    assert by_name(soon)["a"].cores == pytest.approx(1.0, abs=0.02)
    machine.now, machine.busy = 1004.0, 2.01
    assert reader.read().cores == pytest.approx(0.005, abs=0.001)  # against the timed one


def test_the_machines_own_count_of_kills_comes_along(machine: Machine, monkeypatch) -> None:
    monkeypatch.setattr(programs, "_all_kills", lambda: 7)
    assert ProgramReader().read().kills == 7


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux only")
def test_this_machine_can_be_read() -> None:
    reader = ProgramReader()
    reader.read()
    reading = reader.read()
    assert reading.ram_total > reading.ram_available > 0
    assert reading.programs[-1].name == "in no program"
    assert any(one.pid for program in reading.programs for one in program.processes)
