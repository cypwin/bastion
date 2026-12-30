"""The program list on ``[c]``, and ``bastion diagnose`` in a terminal."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from textual.app import App
from textual.widgets import DataTable, Static

import bastion.diagnose as diagnose
from bastion.dashboard.screen_programs import ProgramsScreen, about
from bastion.hostproc import machine_fingerprint
from bastion.programs import (
    BrokerView,
    LoadedModel,
    Process,
    Program,
    Reading,
    broker_view,
    file_of_model,
)

GB = 2**30
pytestmark = pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="Linux only")


def process(pid: int, name: str, cores: float | None = 0.0, ppid: int = 1) -> Process:
    return Process(pid, name, ppid, time.time() - 720, 60.0, GB, "", cores)


def reading(*rows: Program, cores: float | None = 12.0) -> Reading:
    rest = Program(key="rest", name="in no program", kind="", cores=0.1, ram=8 * GB)
    return Reading([*rows, rest], cores, 24, 64 * GB, 48 * GB)


CLAUDE = Program(
    key="claude", name="claude", kind="terminal tab", cores=2.1, ram=GB, cpu_seconds=4320,
    processes=[process(10**8, "claude", 0.5), process(os.getpid(), "pytest", 1.6, ppid=10**8)],
)
ODD = Program(key="odd", name="x[/x]", kind="app", cores=1.0, ram=GB, processes=[])


class Host(App[None]):
    def __init__(self, first: Reading | None, note: str = "") -> None:
        super().__init__()
        self.programs = ProgramsScreen(first, note)

    def on_mount(self) -> None:
        self.push_screen(self.programs)

    def text(self, part: str) -> str:
        return str(self.programs.query_one(f"#programs-{part}", Static).content)


@pytest.mark.asyncio
async def test_the_list_and_the_story_of_the_chosen_program() -> None:
    # CLAUDE's times are from the import, minutes ago in a slow run of the whole suite.
    fresh = [replace(one, started=time.time() - 720) for one in CLAUDE.processes]
    app = Host(reading(replace(CLAUDE, processes=fresh), ODD), note="a note")
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        table = app.programs.query_one(DataTable)
        assert [str(cell) for cell in table.get_row("claude")] == [
            "claude", "2", "2.1", "1.0 GB", "-", "1 h 12 min",
        ]
        assert "12.0 of 24 cores, 16.0 GB of 64.0 GB RAM" in app.text("title")
        assert "a note" in app.text("title")
        story = app.text("story")
        assert "claude: terminal tab, 2 processes" in story
        assert f"> PID {os.getpid()}" in story and "started 12 min ago by claude" in story
        assert "Command" in story  # the busiest one is told about

        await pilot.press("n")
        assert "PID 100000000 has ended" in app.text("story")
        await pilot.press("down")
        await pilot.pause()
        assert "x[/x]: app. Its processes are not visible" in app.text("story")
        await pilot.press("down")
        await pilot.pause()
        assert "the card's driver" in app.text("story")


def group(first: float, second: float) -> Program:
    pair = [process(10**8 + 1, "one", first), process(10**8 + 2, "two", second)]
    return Program(key="g", name="g", kind="app", cores=2.0, ram=GB, processes=pair)


@pytest.mark.asyncio
async def test_the_chosen_process_stays_chosen_when_the_order_changes() -> None:
    before = group(1.5, 0.5)
    app = Host(reading(before, CLAUDE))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("n")
        assert "> PID 100000002" in app.text("story")
        same = [replace(one, cores=cores)
                for one, cores in zip(before.processes, (0.5, 1.5), strict=True)]
        app.programs.show(reading(replace(before, processes=same), CLAUDE))
        await pilot.pause()
        assert "> PID 100000002" in app.text("story")
        await pilot.press("n")
        assert "> PID 100000001" in app.text("story")
        await pilot.press("down")  # another program starts at its busiest process again
        await pilot.pause()
        assert f"> PID {os.getpid()}" in app.text("story")


@pytest.mark.asyncio
async def test_a_small_window_shows_the_story_before_the_list_of_processes() -> None:
    many = [process(10**8 + i, f"cc{i}", 0.1) for i in range(12)]
    me = process(os.getpid(), "pytest", 5.0)
    row = Program(key="m", name="make", kind="app", cores=6.0, ram=GB, processes=[*many, me])
    app = Host(reading(row))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        box = app.programs.query_one("#programs-below").region
        lines = app.text("story").splitlines()
        place = next(i for i, line in enumerate(lines) if "Started by" in line)
        assert place < box.height


@pytest.mark.asyncio
async def test_a_new_reading_stays_on_the_chosen_program() -> None:
    app = Host(reading(CLAUDE, ODD))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        app.programs.show(reading(ODD, CLAUDE))  # it became the busiest
        await pilot.pause()
        assert app.programs.query_one(DataTable).cursor_row == 0
        assert "x[/x]" in app.text("story")
        app.programs.show(reading(CLAUDE))  # and then it ended
        await pilot.pause()
        assert "claude" in app.text("story")
        app.programs.show(None)
        await pilot.pause()
        assert app.text("story") == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["c", "escape"])
async def test_it_closes_with_the_key_that_opened_it(key: str) -> None:
    app = Host(None)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press(key)
        await pilot.pause()
        assert app.screen is not app.programs


def test_a_large_group_is_cut() -> None:
    many = Program(key="m", name="make", kind="app", processes=[
        process(10**8 + i, f"cc{i}", float(i)) for i in range(40)
    ])
    told = about(many)
    assert "make: app, 40 processes" in told[0]
    assert "  and 28 more" in told
    assert "PID 100000039" in told[1]  # the busiest is told about


# ---------------------------------------------------------------------------
# What the broker's answers are turned into
# ---------------------------------------------------------------------------


STATUS = {"loaded_models": [
    {"name": "qwen3.8:27b", "size_bytes": 19 * GB, "size_vram": 15 * GB},
    {"name": "b:1b", "size_bytes": 0, "size_vram": None},
]}


def processes(machine: str | None) -> dict[str, Any]:
    return {
        "machine": machine, "own_pids": {"812": "ollama", "4711": "runner"},
        "gpu_processes": [{"pid": 4711, "name": "llama-server", "vram_mb": 1024}, {"pid": 5}],
    }


def test_the_brokers_answers_on_this_machine() -> None:
    view = broker_view(STATUS, processes(machine_fingerprint()), {"qwen3.8:27b": "sha256-q"})
    assert view == BrokerView(
        roles={812: "ollama", 4711: "runner"},
        models=[
            LoadedModel("qwen3.8:27b", 19 * GB, 15 * GB, "sha256-q"),
            LoadedModel("b:1b", None, None),
        ],
        card={4711: GB},
    )


def test_a_broker_elsewhere_lends_no_pids() -> None:
    assert broker_view(STATUS, processes("another")) == BrokerView(elsewhere=True)
    assert broker_view(STATUS, processes(None)) == BrokerView(too_old=True)
    for unknown in ({}, None):
        assert broker_view(STATUS, unknown) == BrokerView()


@pytest.mark.parametrize("odd", [
    {"own_pids": ["812"]}, {"own_pids": {"12.5": "runner", "x": "ollama"}},
    {"gpu_processes": {"pid": 1}}, {"gpu_processes": ["x", {}, {"pid": "7", "vram_mb": 1}]},
    {"gpu_processes": [{"pid": 7.5, "vram_mb": 1}, {"pid": 7, "vram_mb": "1"}]},
])
def test_an_odd_answer_is_left_out_and_not_an_error(odd: dict[str, Any]) -> None:
    status = {"loaded_models": ["x", {"name": "a:1b", "size_bytes": "9", "size_vram": 1.5}]}
    view = broker_view(status, {"machine": machine_fingerprint(), **odd})
    assert view == BrokerView(models=[LoadedModel("a:1b", None, None)])


def test_the_file_of_a_model() -> None:
    blob = "sha256-" + "ab12" * 16
    text = f'# FROM x:latest\n\nFROM /usr/share/ollama/.ollama/models/blobs/{blob}\nTEMPLATE "x"\n'
    assert file_of_model({"modelfile": text}) == blob
    for odd in ({}, {"modelfile": "FROM x"}, {"error": "no"}, [], None):
        assert file_of_model(odd) is None


# ---------------------------------------------------------------------------
# bastion diagnose
# ---------------------------------------------------------------------------


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagnose, "_BETWEEN_READINGS", 0.05)


def answering(answers: dict[str, Any]) -> Any:
    """A broker (and the Ollama behind it) made of *answers*, by path."""
    def reply(request: httpx.Request) -> httpx.Response:
        body = answers.get(request.url.path)
        return httpx.Response(404) if body is None else httpx.Response(200, json=body)

    real = httpx.Client

    def client(**kwargs: Any) -> httpx.Client:
        return real(transport=httpx.MockTransport(reply), **kwargs)

    return patch.multiple(
        diagnose, httpx=type("H", (), {
            "Client": staticmethod(client), "HTTPError": httpx.HTTPError,
        }), _detect_admin_url=lambda url: url,
    )


def test_diagnose_names_the_model_in_ram(quick: None, capsys: pytest.CaptureFixture[str]) -> None:
    me = {**processes(machine_fingerprint()), "own_pids": {str(os.getpid()): "runner"}}
    status = {**STATUS, "gpu_state": "ok", "vram_state": "ok", "gpu": {}}
    with answering({"/broker/status": status, "/broker/processes": me, "/broker/vram": {}}):
        assert diagnose.main([]) == 0
    out = capsys.readouterr().out
    assert "[!]  qwen3.8:27b runs partly from RAM: 4.0 GB of 19.0 GB" in out
    assert "[?]  b:1b: Ollama gave no figure" in out
    assert "the whole machine" in out and "was not read" not in out


def test_diagnose_lists_the_busiest_the_largest_and_every_model() -> None:
    rows = [
        Program(key=f"p{n}", name=f"p{n}", kind="app", cores=20.0 - n, ram=n * GB)
        for n in range(20)
    ] + [Program(key="m", name="idle:1b", kind="model", cores=0.0, ram=0)]
    names = [row.split()[0] for row in diagnose.table(reading(*rows))[1:]]
    busiest, largest = [f"p{n}" for n in range(8)], ["p19", "p18", "p17", "p16"]
    assert names == [*busiest, *largest, "idle:1b", "in", "the"]


def test_diagnose_without_a_broker_says_what_it_did_not_check(quick, capsys) -> None:
    with patch.object(diagnose, "_detect_admin_url", lambda url: url):
        assert diagnose.main(["--url", "http://127.0.0.1:9"]) == 0
    out = capsys.readouterr().out
    assert "was not read: connection refused" in out
    assert "[?]  Models in RAM: not checked" in out
    assert "in no program" in out
    assert "last minute" not in out  # it looks once


def test_diagnose_says_when_the_broker_is_elsewhere(quick, capsys) -> None:
    with answering({"/broker/status": STATUS, "/broker/processes": processes("another")}):
        diagnose.main([])
    assert "another machine or in a container" in capsys.readouterr().out


def test_diagnose_tells_the_story_of_one_process(capsys) -> None:
    assert diagnose.main([str(os.getpid())]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"PID {os.getpid()}") and "Started by" in out
    assert diagnose.main([str(10**8)]) == 1
    assert "no process" in capsys.readouterr().err


def test_the_command_line_knows_diagnose_and_needs_no_dashboard_extra() -> None:
    code = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in {'rich', 'textual'}: raise ModuleNotFoundError(name)\n"
        "sys.meta_path.insert(0, Block())\n"
        f"sys.argv = ['bastion', 'diagnose', '{os.getpid()}']\n"
        "from bastion.__main__ import main\nmain()\n"
    )
    src = Path(diagnose.__file__).resolve().parents[1]
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False,
        env={**os.environ, "PYTHONPATH": str(src)},
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert f"PID {os.getpid()}" in done.stdout


def test_the_broker_never_imports_the_reader_of_command_lines() -> None:
    code = (
        "import sys, bastion.server, bastion.dashboard.collectors\n"
        "print([m for m in sys.modules if m in "
        "('bastion.process_story', 'bastion.programs', 'bastion.diagnose')])"
    )
    src = Path(diagnose.__file__).resolve().parents[1]
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True,
        env={**os.environ, "PYTHONPATH": str(src)},
    )
    assert json.loads(done.stdout) == []
