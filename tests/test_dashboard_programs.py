"""The program view inside the real dashboard: the panel, ``[c]``, the alerts and pop-ups.

The machine is read for real. What a test machine does not have (a model in RAM, a second
runner) comes from a stub broker.
"""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from rich.console import Console
from textual.widgets import Static

import bastion.dashboard.app as app_module
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.client import BastionClient
from bastion.dashboard.screen_programs import ProgramsScreen
from bastion.hostproc import machine_fingerprint
from bastion.programs import Program, Reading

GB = 2**30
BLOB = "sha256-" + "ab12" * 16
pytestmark = pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="Linux only")

SPLIT = {"name": "qwen3.8:27b", "size_bytes": int(19.5 * GB), "size_vram": int(15.4 * GB)}
SMALL = {"name": "nomic:latest", "size_bytes": GB, "size_vram": GB}


def client(models: list[dict[str, Any]], roles: dict[str, str] | None = None) -> Any:
    made = AsyncMock()
    made.poll.return_value = {
        "gpu": {}, "gpu_state": "ok", "vram_state": "ok", "state": "running",
        "loaded_models": models,
    }
    made.get_processes.return_value = {
        "machine": machine_fingerprint(), "own_pids": roles or {}, "gpu_processes": [],
    }
    made.get_recent.return_value = []
    made.show_model.return_value = {"modelfile": f"FROM /m/blobs/{BLOB}\n"}
    for name in ("health", "vram_ledger", "watchdog", "queue", "counters", "thrashing",
                 "snapshot", "version"):
        getattr(made, f"get_{name}").return_value = {}
    return made


def dashboard(broker: Any) -> BastionDashboard:
    app = BastionDashboard(url="http://t", interval=3600.0, auto_fan=False)
    app._client = broker
    return app


def text_of(app: BastionDashboard, panel: str) -> str:
    out = io.StringIO()
    shown = app.query_one(f"#{panel}").content
    Console(file=out, width=100, no_color=True).print(shown)
    return out.getvalue()


def story(app: BastionDashboard, part: str = "story") -> str:
    return str(app.screen.query_one(f"#programs-{part}", Static).content)


@pytest.mark.asyncio
async def test_a_model_in_ram_is_seen_everywhere_it_should_be() -> None:
    """This test process plays the runner, so the row is one the reader really found."""
    app = dashboard(client([SPLIT], {str(os.getpid()): "runner"}))
    async with app.run_test(size=(200, 70)) as pilot:
        for _ in range(3):  # the roles come with the first poll, a rate with the second reading
            await app.refresh_data()
        await pilot.pause()
        assert "4.1 of 19.5 GB runs from RAM" in text_of(app, "models")
        assert "qwen3.8:27b runs partly from RAM" in text_of(app, "alerts")
        pops = [n.message for n in app._notifications if "runs partly from RAM" in n.message]
        assert len(pops) == 1  # it pops up once, though it was found three times
        assert app._reading is not None
        row = next(one for one in app._reading.programs if one.kind == "model")
        assert row.name == "qwen3.8:27b" and row.ollamas_figure

        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, ProgramsScreen)
        assert "Ollama's own figure" in story(app, "title")
        keys = [one.key for one in app._reading.programs]
        for _ in range(keys.index(row.key)):
            await pilot.press("down")
        await pilot.pause()
        assert f"PID {os.getpid()}" in story(app) and "Started by" in story(app)
        await app.refresh_data()  # a new reading reaches the open screen
        await pilot.pause()
        assert f"PID {os.getpid()}" in story(app)
        await pilot.press("c")
        await pilot.pause()
        assert not isinstance(app.screen, ProgramsScreen)


@pytest.mark.asyncio
async def test_a_warning_that_comes_and_goes_does_not_nag() -> None:
    broker = client([SPLIT])
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)) as pilot:
        async def poll(model: dict[str, Any]) -> int:
            broker.poll.return_value = {**broker.poll.return_value, "loaded_models": [model]}
            await app.refresh_data()
            await pilot.pause()
            return len([n for n in app._notifications if "runs partly from RAM" in n.message])

        assert await poll(SPLIT) == 1
        assert await poll(SMALL) == 1
        assert "runs partly" not in text_of(app, "alerts")
        assert await poll(SPLIT) == 1  # back within seconds: on the panel, no second pop-up
        assert "runs partly" in text_of(app, "alerts")
        await poll(SMALL)
        for key in app._popped_up:
            when, events = app._popped_up[key]
            app._popped_up[key] = (when - app_module._POP_UP_AGAIN_S - 1, events)
        assert await poll(SPLIT) == 2


@pytest.mark.asyncio
async def test_the_list_works_without_a_broker() -> None:
    broker = client([])
    broker.poll.side_effect = httpx.ConnectError("connection refused")
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)) as pilot:
        await app.refresh_data()
        await pilot.press("c")
        await pilot.pause()
        assert "The broker gives no answer" in story(app, "title")
        assert app.screen.query_one("#programs-table").row_count > 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_broker_elsewhere_is_said_and_lends_no_model_row() -> None:
    broker = client([SPLIT], {str(os.getpid()): "runner"})
    broker.get_processes.return_value["machine"] = "another"
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)) as pilot:
        for _ in range(2):
            await app.refresh_data()
        await pilot.press("c")
        await pilot.pause()
        assert "another machine or in a container" in story(app, "title")
        assert app._reading is not None
        assert not any(one.kind == "model" for one in app._reading.programs)


@pytest.mark.asyncio
async def test_a_failed_reading_is_said_and_stops_nothing_else() -> None:
    app = dashboard(client([SPLIT]))
    async with app.run_test(size=(200, 70)) as pilot:
        with patch.object(app._programs, "read", side_effect=OSError("boom")):
            await app.refresh_data()
        assert "15.4GB" in text_of(app, "models")  # the rest of the screen is there
        await pilot.press("c")
        await pilot.pause()
        assert "could not be read (OSError)" in story(app, "title")


@pytest.mark.asyncio
async def test_model_files_are_asked_for_once_and_only_when_there_are_two() -> None:
    broker = client([SPLIT])
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)):
        await app.refresh_data()
        broker.show_model.assert_not_called()
        broker.poll.return_value = {**broker.poll.return_value, "loaded_models": [SPLIT, SMALL]}
        await app.refresh_data()
        await app.refresh_data()
        assert broker.show_model.await_count == 2
        assert app._model_files == {SPLIT["name"]: BLOB, SMALL["name"]: BLOB}
        broker.poll.return_value = {**broker.poll.return_value, "loaded_models": []}
        await app.refresh_data()
        assert app._model_files == {}


def made_up(ram_left: float = 48.0, cores: float = 4.8) -> Reading:
    row = Program(key="a", name="prog-a", kind="app", cores=cores, ram=9 * GB, kills=0)
    rest = Program(key="rest", name="in no program", kind="", cores=0.0, ram=GB)
    return Reading([row, rest], 5.0, 24, 64 * GB, int(ram_left * GB))


def pop_ups(app: BastionDashboard) -> str:
    return " | ".join(note.message for note in app._notifications)


@pytest.mark.asyncio
async def test_this_machine_is_watched_while_no_broker_ever_answered() -> None:
    broker = client([])
    broker.poll.side_effect = httpx.ConnectError("connection refused")
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)) as pilot:
        with patch.object(app._programs, "read", return_value=made_up(ram_left=0.5)):
            await app.refresh_data()
            await app.refresh_data()  # inside the pause between two tries
        await pilot.pause()
        assert broker.poll.await_count == 1
        assert "RAM is short" in text_of(app, "alerts") and "RAM is short" in pop_ups(app)
        assert "connection refused" in text_of(app, "status-bar")
        assert "prog-a" in text_of(app, "cpu")


@pytest.mark.asyncio
async def test_a_lost_broker_leaves_no_old_models_and_no_old_figures_behind() -> None:
    broker = client([SPLIT, SMALL], {str(os.getpid()): "runner"})
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)):
        await app.refresh_data()
        assert "runs partly from RAM" in text_of(app, "alerts")
        asked = broker.show_model.await_count
        broker.poll.side_effect = httpx.ConnectError("connection refused")
        broker.get_processes.return_value = {}
        app._model_files.clear()
        await app.refresh_data()
        with patch.object(app._programs, "read", return_value=made_up(cores=1.1)) as read:
            await app.refresh_data()  # inside the pause between two tries
        assert read.call_args.args[0].models == [] and read.call_args.args[0].roles == {}
        assert "runs partly from RAM" not in text_of(app, "alerts")
        assert "1.1 cores" in text_of(app, "cpu")
        assert broker.show_model.await_count == asked


@pytest.mark.asyncio
async def test_the_card_warning_gets_its_ledger_and_the_ram_warning_its_pressure() -> None:
    broker = client([])
    broker.poll.return_value["gpu"] = {"vram_used_mb": 9 * 1024, "vram_total_mb": 32768}
    broker.get_vram_ledger.return_value = {
        "total_bytes": 32 * GB, "safety_margin_bytes": 3 * GB, "allocated_bytes": 0,
        "reserved_bytes": 0, "available_bytes": 27 * GB,
    }
    listed = broker.get_processes.return_value
    listed["gpu_processes"] = [{"pid": 10**8, "name": "trainer", "vram_mb": 8 * 1024}]
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)):
        with patch.object(app_module, "memory_pressure", return_value=33.0):
            for at in (1.0, 2.0):
                listed["gpu_collected_at"] = at
                await app.refresh_data()
        alerts = " ".join(text_of(app, "alerts").split())
        assert "trainer" in alerts and "holds 8.0 GB" in alerts
        assert "Programs wait for it 33 %" in alerts


@pytest.mark.asyncio
async def test_a_warning_keeps_its_time_and_its_odd_name() -> None:
    odd = {**SPLIT, "name": "m[/x][b]"}
    app = dashboard(client([odd]))
    async with app.run_test(size=(200, 70)) as pilot:
        await app.refresh_data()
        key = next(iter(app._warned))
        app._warned[key] = 1000.0
        await app.refresh_data()
        await pilot.pause()
        assert app._warned == {key: 1000.0}
        assert "m[/x][b] runs partly" in pop_ups(app)


@pytest.mark.asyncio
async def test_a_slow_reading_holds_nothing_up() -> None:
    """On a machine that swaps, a reading may take seconds. The broker is still asked."""
    import threading

    let_go = threading.Event()

    def slow(_view: Any) -> Reading:
        let_go.wait(20)
        return made_up()

    broker = client([SPLIT])
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)) as pilot:
        with (
            patch.object(app._programs, "read", side_effect=slow) as read,
            patch.object(app_module, "_WAIT_FOR_READING_S", 0.02),
        ):
            try:
                await app.refresh_data()
                await app.refresh_data()
                assert broker.poll.await_count == 2 and read.call_count == 1
                await pilot.press("c")
                await pilot.pause()
                assert "reading it" in story(app, "title")
            finally:
                let_go.set()
            assert app._reading_task is not None
            await app._reading_task
            await pilot.pause()
            assert "5.0 of 24 cores" in story(app, "title")


@pytest.mark.asyncio
async def test_an_old_list_says_how_old_it_is() -> None:
    app = dashboard(client([]))
    app._interval = 2.0
    async with app.run_test(size=(200, 70)):
        await app.refresh_data()
        assert app._programs_note() == ""
        app._read_at -= 60
        assert "This list is 60 s old" in app._programs_note()


@pytest.mark.asyncio
async def test_a_failed_reading_leaves_no_old_list() -> None:
    app = dashboard(client([]))
    async with app.run_test(size=(200, 70)):
        await app.refresh_data()
        assert app._reading is not None
        with patch.object(app._programs, "read", side_effect=OSError("boom")):
            await app.refresh_data()
        assert app._reading is None


@pytest.mark.asyncio
async def test_what_the_list_says_about_the_broker() -> None:
    broker = client([SPLIT])
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)):
        assert app._programs_note() == ""  # nobody has asked it yet
        await app.refresh_data()
        assert app._programs_note() == ""
        broker.get_processes.return_value = {"own_pids": {}, "gpu_processes": []}
        await app.refresh_data()
        assert "too old" in app._programs_note()
        broker.get_processes.return_value = {}
        await app.refresh_data()
        assert "gives no answer" in app._programs_note()


@pytest.mark.asyncio
async def test_two_runners_of_one_model_are_asked_about() -> None:
    broker = client([SPLIT], {"4711": "runner", "4712": "runner"})
    app = dashboard(broker)
    async with app.run_test(size=(200, 70)):
        await app.refresh_data()
    assert app._model_files == {SPLIT["name"]: BLOB}


@pytest.mark.asyncio
async def test_a_small_rest_off_the_card_is_not_worth_a_line() -> None:
    near = {"name": "a:1b", "size_bytes": 10 * GB, "size_vram": int(9.9 * GB)}
    app = dashboard(client([near]))
    async with app.run_test(size=(200, 70)):
        await app.refresh_data()
        assert "runs from RAM" not in text_of(app, "models")


@pytest.mark.asyncio
async def test_two_refreshes_at_once_take_turns() -> None:
    """[r] while a timed reading runs: the reader compares with its last reading."""
    app = dashboard(client([]))
    running = most = 0

    def read(_view: Any) -> Reading:
        nonlocal running, most
        running += 1
        most = max(most, running)
        import time

        time.sleep(0.05)
        running -= 1
        return Reading([Program(key="rest", name="in no program", kind="")], 1.0, 4, GB, GB)

    async with app.run_test(size=(200, 70)):
        with patch.object(app._programs, "read", side_effect=read):
            await asyncio.gather(app.refresh_data(), app.refresh_data())
    assert most == 1


@pytest.mark.asyncio
async def test_a_two_port_broker_is_asked_for_models_on_its_other_port() -> None:
    asked: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json={"modelfile": "FROM x"})

    made = BastionClient("http://localhost:9999", proxy_url="http://localhost:11434/")
    made._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    assert await made.show_model("a:1b") == {"modelfile": "FROM x"}
    assert asked == ["http://localhost:11434/api/show"]
    made._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(404, json={"error": "no"})),
    )
    assert await made.show_model("a:1b") == {}


def test_the_dashboard_passes_both_addresses_on() -> None:
    from bastion.dashboard import main

    with (
        patch("bastion.dashboard._detect_admin_url", return_value="http://h:9999"),
        patch.object(app_module, "BastionDashboard") as made,
    ):
        made.return_value.release_fan.return_value = None
        main(["--url", "http://h:11434"])
    assert made.call_args.kwargs["url"] == "http://h:9999"
    assert made.call_args.kwargs["proxy_url"] == "http://h:11434"
