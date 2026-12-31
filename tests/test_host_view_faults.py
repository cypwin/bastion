"""What BASTION shows and sends about the other programs on the machine.

Nine faults were found here on 2026-12-23, and most had one cause: each side was tested
alone, with hand-made data, and nobody tested them joined. So these tests start real
(sleeping) processes and go through the real reader, route and panel wherever they can.
Made-up readings stand in only for what a test machine does not have: a card, Ollama, a
full swap. Nothing here loads the machine.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import psutil
import pytest
from rich.console import Console

import bastion.dashboard.collectors as collectors
import bastion.gpu as gpu
import bastion.hostproc as hostproc
import bastion.programs as programs
import bastion.server as server
from bastion.auth import is_local_request, make_admin_key_dependency
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.client import BastionClient
from bastion.dashboard.collectors import SystemDataCollector
from bastion.dashboard.modals import ConfirmGPUKillModal, GPUProcessListModal
from bastion.dashboard.panels_correlation import CorrelationPanel
from bastion.dashboard.panels_gpu import ModelsPanel, on_card_gb
from bastion.dashboard.panels_system import MemoryPanel
from bastion.models import (
    AuthConfig,
    BrokerConfig,
    CorrelationState,
    MachineSnapshot,
    ModelInfo,
    ObservabilityConfig,
    ProcessSnapshot,
    RiskIndexResult,
)
from bastion.vram import VRAMTracker
from tests.routes import routes_of

GB = 1024**3
SECRET = "PLANTED-SECRET"
ROOT = Path(__file__).resolve().parents[1]
ANY_REQUEST: Any = SimpleNamespace(query_params={})

pytestmark = pytest.mark.skipif(
    not Path("/proc/self/comm").exists(), reason="reads /proc, so Linux only"
)


FULL_SWAP = SimpleNamespace(used=6 * GB, total=8 * GB, percent=75.0)


def text_of(renderable: Any, width: int = 90) -> str:
    out = io.StringIO()
    Console(file=out, width=width, no_color=True).print(renderable)
    return out.getvalue()


@contextmanager
def sleeping(
    comm: bytes, title: str = "python3", *args: str, cwd: Path | None = None,
) -> Iterator[subprocess.Popen[bytes]]:
    """A sleeping process with this kernel name and this title (what ``ps`` shows)."""
    code = f"import ctypes,time; ctypes.CDLL(None).prctl(15, {comm!r}, 0, 0, 0); time.sleep(60)"
    proc = subprocess.Popen([title, "-c", code, *args], executable=sys.executable, cwd=cwd)
    try:
        deadline = time.monotonic() + 10
        while Path(f"/proc/{proc.pid}/comm").read_bytes() != comm[:15] + b"\n":
            assert time.monotonic() < deadline, "the helper process never took its name"
            time.sleep(0.02)
        yield proc
    finally:
        proc.kill()
        proc.wait()


@contextmanager
def only_these(*procs: subprocess.Popen[bytes]) -> Iterator[None]:
    """The reader sees no other process: this machine may run an Ollama of its own."""
    scan = psutil.process_iter
    pids = {proc.pid for proc in procs}

    def some(attrs: list[str]) -> Iterator[Any]:
        return (proc for proc in scan(attrs) if proc.pid in pids)

    with patch.object(collectors.psutil, "process_iter", side_effect=some):
        yield


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Give the broker's own reader a fresh start, watching the PIDs a test names."""

    def watch(*pids: int, **observability: Any) -> None:
        config = BrokerConfig(
            observability=ObservabilityConfig(
                process_watchlist=[f"pid:{pid}" for pid in pids], **observability,
            ),
        )
        monkeypatch.setattr(server, "_config", config)
        monkeypatch.setattr(server, "_system_collector", None)
        monkeypatch.setattr(server, "_process_snapshot_latest", None)
        monkeypatch.setattr(server, "_gpu_extended_latest", None)
        server._machine_snapshot_deque.clear()

    yield watch
    server._machine_snapshot_deque.clear()


class Card(gpu.StubBackend):
    """A card whose tool names programs the way nvidia-smi does: by path, or by title."""

    def __init__(self, *rows: tuple[int, str]) -> None:
        super().__init__()
        self.rows = rows

    async def query_processes(self) -> list[dict[str, str]]:
        return [{"pid": str(pid), "name": name, "vram_mb": "9000"} for pid, name in self.rows]

    async def query_process_utilization(self) -> list[dict[str, Any]]:
        return [{"pid": pid, "name": name, "sm_pct": 5} for pid, name in self.rows]


# ---------------------------------------------------------------------------
# 1 and 9. Names: the kernel's own, and nothing that breaks an answer
# ---------------------------------------------------------------------------


def test_the_port_names_a_program_by_its_kernel_name(broker) -> None:
    """psutil completes a name of 15 letters from the title, arguments and all."""
    with sleeping(b"report-worker-n", f"report-worker-nightly --api-key={SECRET}") as proc:
        assert SECRET in psutil.Process(proc.pid).name()  # the trap is really set
        broker(proc.pid)
        body = json.loads(asyncio.run(server._handle_processes(ANY_REQUEST)).body)
    assert [row["name"] for row in body["watchlist_hits"]] == ["report-worker-n"]
    assert SECRET not in json.dumps(body)


def test_a_burst_of_new_programs_is_named_the_same_way() -> None:
    reader = SystemDataCollector()
    with sleeping(b"report-worker-n", f"report-worker-nightly --api-key={SECRET}") as proc:
        reader._update_churn(set(), threshold=0)
        reader._update_churn({proc.pid}, threshold=0)
    assert [event.new_names for event in reader._churn_events] == [["report-worker-n"]]


def test_a_gpu_program_is_named_by_its_pid_not_by_nvidia_smi() -> None:
    with sleeping(b"trainer") as proc:
        gone = proc.pid + 10**7  # no process has this number
        card = Card(
            (proc.pid, f"/opt/me/env/bin/python --key {SECRET}"), (gone, f"/opt/{SECRET}/x"),
        )
        with patch.object(gpu, "_backend", card):
            rows = asyncio.run(SystemDataCollector()._collect_gpu_rows({}))
    assert [(row.pid, row.name) for row in rows] == [(proc.pid, "trainer"), (gone, "")]


@pytest.mark.parametrize(("raw", "shown"), [
    (b"llama-server", "llama-server"),
    ("zażółć".encode(), "zażółć"),
    ("zażółć-gęślą-jaźń".encode()[:15], "zażółć-gę\ufffd"),
    (b"x[/x]", "x[/x]"),
    (b"a\x1b[31mred\nb\x7f", "a\ufffd[31mred\ufffdb\ufffd"),
    ("right\u202eleft\u2028end", "right\ufffdleft\ufffdend"),
    ("half\udcc5", "half\ufffd"),
    (b"y" * 300, "y" * 64),
])
def test_a_name_is_cleaned_in_one_place(raw: bytes | str, shown: str) -> None:
    cleaned = hostproc.clean_name(raw)
    assert cleaned == shown
    cleaned.encode()  # so no answer can fail on it


def test_a_name_cut_inside_a_letter_breaks_no_route(broker) -> None:
    with sleeping("zażółć-gęślą-jaźń".encode()[:15]) as proc:
        broker(proc.pid)
        processes = asyncio.run(server._handle_processes(ANY_REQUEST))
        whole = asyncio.run(server._handle_snapshot(ANY_REQUEST))
    assert json.loads(processes.body)["watchlist_hits"][0]["name"] == "zażółć-gę\ufffd"
    assert whole.status_code == 200


def test_a_long_name_in_the_watchlist_still_matches() -> None:
    """The kernel keeps 15 letters, and people write the name they know."""
    config = BrokerConfig(
        observability=ObservabilityConfig(process_watchlist=["Report-Worker-Nightly"]),
    )
    with sleeping(b"report-worker-n") as proc:
        snap = asyncio.run(SystemDataCollector().collect_process_snapshot(config))
    assert [row.pid for row in snap.watchlist_hits] == [proc.pid]


def test_without_proc_a_name_loses_what_psutil_added_from_the_title() -> None:
    """On a Mac there is no /proc, and psutil's completed name is all there is."""
    mac = SimpleNamespace(pid=1, info={}, name=lambda: f"report-worker-nightly --api-key={SECRET}")
    with patch.object(hostproc, "kernel_name", return_value=None):
        assert hostproc.process_name(mac) == "report-worker-n"
        odd = SimpleNamespace(pid=1, info={}, name=lambda: "a\x1b[31m")
        assert hostproc.process_name(odd) == "a\ufffd[31m"


# ---------------------------------------------------------------------------
# 2. [g] ends the program you picked, on this machine, or nothing
# ---------------------------------------------------------------------------


class StubClient:
    """Answers like a broker. A test sets what each route returns; the rest is empty."""

    def __init__(self, **answers: Any) -> None:
        self.answers: dict[str, Any] = {
            "poll": {"gpu": {}, "loaded_models": [], "state": "running"},
            "get_recent": [],
            **answers,
        }

    def __getattr__(self, name: str) -> Callable[..., Any]:
        async def answer(*_args: Any, **_kwargs: Any) -> Any:
            value = self.answers.get(name, {})
            if isinstance(value, Exception):
                raise value
            return value

        return answer


def dashboard(client: Any) -> BastionDashboard:
    app = BastionDashboard(url="http://t", interval=3600.0, auto_fan=False)
    app._client = client
    return app


def said(app: BastionDashboard) -> str:
    return " | ".join(note.message for note in app._notifications)


def gpu_list(pid: int, **changes: Any) -> dict[str, Any]:
    """What a broker on this machine says about the one GPU program *pid*."""
    row = {
        "pid": pid, "name": "trainer", "vram_mb": 9000,
        "start_ticks": hostproc.start_ticks(pid),
        **{key: value for key, value in changes.items() if key != "machine"},
    }
    machine = changes.get("machine", hostproc.machine_fingerprint())
    return {"gpu_processes": [row], "machine": machine}


async def press_g_and_kill(app: BastionDashboard, pilot: Any, pid: int) -> None:
    await pilot.press("g")
    await pilot.pause()
    await pilot.click(f"#gpuproc-{pid}")
    await pilot.pause()
    await pilot.click("#kill-normal")
    await pilot.pause()


@pytest.mark.asyncio
async def test_g_ends_the_program_that_was_picked() -> None:
    """The one test that lets the signal go out, at a process of its own."""
    with sleeping(b"trainer") as proc:
        app = dashboard(StubClient(get_processes=gpu_list(proc.pid)))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await press_g_and_kill(app, pilot, proc.pid)
            assert f"Sent SIGTERM to PID {proc.pid}" in said(app)
        assert proc.wait(timeout=10) == -signal.SIGTERM


@pytest.mark.asyncio
@pytest.mark.parametrize("ticks", [1, None])
async def test_g_spares_a_program_that_took_over_the_number(ticks: int | None) -> None:
    with sleeping(b"innocent") as proc, patch("os.kill") as kill:
        app = dashboard(StubClient(get_processes=gpu_list(proc.pid, start_ticks=ticks)))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await press_g_and_kill(app, pilot, proc.pid)
            kill.assert_not_called()
            assert "Nothing was killed" in said(app)


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "why"), [
    ({"machine": "another"}, "another machine"),
    ({"machine": None}, "does not say which machine"),
])
async def test_g_does_not_offer_programs_of_another_machine(answer: dict, why: str) -> None:
    app = dashboard(StubClient(get_processes=gpu_list(os.getpid(), **answer)))
    async with app.run_test(size=(160, 60)) as pilot:
        await app.refresh_data()
        await pilot.press("g")
        await pilot.pause()
        assert not isinstance(app.screen, GPUProcessListModal)
        assert why in said(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [{}, RuntimeError("no answer")])
async def test_g_offers_nothing_once_the_broker_stops_answering(failed: Any) -> None:
    app = dashboard(StubClient(get_processes=gpu_list(os.getpid())))
    async with app.run_test(size=(160, 60)) as pilot:
        await app.refresh_data()
        app._client.answers["get_processes"] = failed
        await app.refresh_data()
        assert not (app._last_process_snapshot or {}).get("gpu_processes")
        await pilot.press("g")
        await pilot.pause()
        assert not isinstance(app.screen, GPUProcessListModal)
        assert "no list of GPU programs" in said(app)


@pytest.mark.asyncio
async def test_an_odd_name_is_shown_as_it_is_in_both_windows() -> None:
    with sleeping(b"x[/x][b]") as proc:
        app = dashboard(StubClient(get_processes=gpu_list(proc.pid)))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await pilot.press("g")
            await pilot.pause()
            assert "x[/x][b]" in str(app.screen.query_one(f"#gpuproc-{proc.pid}").label)
            await pilot.click(f"#gpuproc-{proc.pid}")
            await pilot.pause()
            assert "x[/x][b]" in window(app)


def window(app: BastionDashboard) -> str:
    return " ".join(str(label.content) for label in app.screen.query("Label"))


@pytest.mark.asyncio
async def test_the_program_that_was_picked_and_not_the_next_one_with_its_number() -> None:
    """The list is renewed while the first window is open."""
    with sleeping(b"trainer") as proc, patch("os.kill") as kill:
        picked = gpu_list(proc.pid, start_ticks=hostproc.start_ticks(proc.pid) - 500)
        app = dashboard(StubClient(get_processes=picked))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await pilot.press("g")
            await pilot.pause()
            app._client.answers["get_processes"] = gpu_list(proc.pid)  # the newcomer, truly told
            await app.refresh_data()
            await pilot.click(f"#gpuproc-{proc.pid}")
            await pilot.pause()
            await pilot.click("#kill-normal")
            await pilot.pause()
            kill.assert_not_called()
            assert "Nothing was killed" in said(app)


@pytest.mark.asyncio
async def test_the_start_is_checked_when_kill_is_pressed_not_when_the_window_opens() -> None:
    with sleeping(b"trainer") as proc, patch("os.kill") as kill:
        app = dashboard(StubClient(get_processes=gpu_list(proc.pid)))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await pilot.press("g")
            await pilot.pause()
            await pilot.click(f"#gpuproc-{proc.pid}")
            await pilot.pause()
            with patch("bastion.dashboard.app.start_ticks", return_value=1):
                await pilot.click("#kill-normal")
                await pilot.pause()
            kill.assert_not_called()
            assert "Nothing was killed" in said(app)


@pytest.mark.asyncio
async def test_a_start_that_neither_side_can_read_confirms_nothing() -> None:
    with patch("os.kill") as kill, patch(
        "bastion.dashboard.app.start_ticks", return_value=None,
    ):
        app = dashboard(StubClient(get_processes=gpu_list(os.getpid(), start_ticks=None)))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await press_g_and_kill(app, pilot, os.getpid())
            kill.assert_not_called()


@pytest.mark.asyncio
async def test_an_answer_that_lies_about_the_name_is_not_believed() -> None:
    with sleeping(b"my-editor") as proc:
        app = dashboard(StubClient(get_processes=gpu_list(proc.pid, name="python3")))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await pilot.press("g")
            await pilot.pause()
            assert "my-editor" in str(app.screen.query_one(f"#gpuproc-{proc.pid}").label)
            await pilot.click(f"#gpuproc-{proc.pid}")
            await pilot.pause()
            assert "my-editor" in window(app) and "python3" not in window(app)


@pytest.mark.asyncio
async def test_a_program_without_a_visible_name_says_so() -> None:
    app = dashboard(StubClient(get_processes=gpu_list(10**8, start_ticks=5)))
    async with app.run_test(size=(160, 60)) as pilot:
        await app.refresh_data()
        await pilot.press("g")
        await pilot.pause()
        assert "(name not visible)" in str(app.screen.query_one("#gpuproc-100000000").label)
        await pilot.click("#gpuproc-100000000")
        await pilot.pause()
        assert "(name not visible)" in window(app)


ROW = {"pid": 4711, "name": "x", "vram_mb": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(("rows", "offered"), [
    (7, []), ("text", []), ({"pid": 4711}, []), (None, []), ([None, ROW], ["4711"]),
    ([ROW, ROW], ["4711"]), ([{"pid": True}, {"pid": 1}, {"pid": 0}, {"pid": -1}], []),
    ([{"pid": 1.5}, {"pid": "4711"}, {"pid": [4]}, {"pid": None}, {}, "x"], []),
])
async def test_an_odd_answer_offers_nothing_and_breaks_nothing(rows: Any, offered: list) -> None:
    answer = {"machine": hostproc.machine_fingerprint(), "gpu_processes": rows}
    app = dashboard(StubClient(get_processes=answer))
    async with app.run_test(size=(160, 60)) as pilot:
        await app.refresh_data()
        await pilot.press("g")
        await pilot.pause()
        buttons = [str(button.id) for button in app.screen.query("Button")]
        assert buttons == [*(f"gpuproc-{pid}" for pid in offered), "gpuproc-cancel"]


def test_another_boot_or_another_container_is_another_machine() -> None:
    here = hostproc.machine_fingerprint()
    with patch.object(hostproc.os, "readlink", return_value="pid:[1]"):
        assert hostproc.machine_fingerprint() != here
    with patch.object(hostproc.Path, "read_text", return_value="another-boot\n"):
        assert hostproc.machine_fingerprint() != here


@pytest.mark.asyncio
async def test_one_enter_too_many_ends_nothing() -> None:
    """Both windows start on Cancel. They used to start on the biggest program, then on Kill."""
    with patch("os.kill") as kill:
        app = dashboard(StubClient(get_processes=gpu_list(os.getpid())))
        async with app.run_test(size=(160, 60)) as pilot:
            await app.refresh_data()
            await pilot.press("g")
            await pilot.pause()
            assert app.focused is not None and app.focused.id == "gpuproc-cancel"
            app.pop_screen()
            app.push_screen(ConfirmGPUKillModal(pid="1", name="n", vram_mb="1"))
            await pilot.pause()
            assert app.focused is not None and app.focused.id == "kill-cancel"
            await pilot.press("enter", "enter")
            kill.assert_not_called()


def test_the_broker_says_which_machine_and_which_start(broker) -> None:
    broker()
    with sleeping(b"trainer") as proc, patch.object(gpu, "_backend", Card((proc.pid, "x"))):
        reader = server._get_system_collector()
        snap = asyncio.run(reader.collect_process_snapshot(server._config, slow_tick=True))
        assert snap.machine and snap.machine == hostproc.machine_fingerprint()
        assert snap.gpu_processes[0].start_ticks == hostproc.start_ticks(proc.pid)
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert boot_id not in snap.model_dump_json()


def test_start_ticks_survive_a_name_with_brackets() -> None:
    with sleeping(b"a) S 1 (b") as proc:
        ticks = hostproc.start_ticks(proc.pid)
        since_boot = psutil.Process(proc.pid).create_time() - psutil.boot_time()
    assert ticks is not None
    assert ticks / os.sysconf("SC_CLK_TCK") == pytest.approx(since_boot, abs=2)
    assert hostproc.start_ticks(10**8) is None


def test_a_failed_scan_keeps_the_gpu_list() -> None:
    reader = SystemDataCollector()
    with sleeping(b"trainer") as proc, patch.object(gpu, "_backend", Card((proc.pid, "x"))):
        asyncio.run(reader.collect_process_snapshot(None, slow_tick=True))
        with patch.object(collectors.psutil, "process_iter", side_effect=RuntimeError("boom")):
            snap = asyncio.run(reader.collect_process_snapshot(None))
    assert [row.pid for row in snap.gpu_processes] == [proc.pid]
    assert snap.gpu_collected_at is not None
    assert snap.machine == hostproc.machine_fingerprint()


def test_a_failed_scan_keeps_the_bursts() -> None:
    reader = SystemDataCollector()
    reader._update_churn(set(), threshold=0)
    reader._update_churn({os.getpid()}, threshold=0)
    with patch.object(collectors.psutil, "process_iter", side_effect=RuntimeError("boom")):
        snap = asyncio.run(reader.collect_process_snapshot(None))
    assert len(snap.recent_churn_events) == 1


# ---------------------------------------------------------------------------
# 3. A plain `pip install` reads the machine too
# ---------------------------------------------------------------------------

NO_DASHBOARD_EXTRA = """
import asyncio, logging, sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {"rich", "textual"}: raise ModuleNotFoundError(name)
sys.meta_path.insert(0, Block()); logging.basicConfig(level=logging.WARNING)
import bastion.server as s
from bastion.models import BrokerConfig
s._config = BrokerConfig()
assert asyncio.run(s._collect_contention()) is not None
assert asyncio.run(s._collect_process_snapshot(True)).top_processes
"""


def test_the_broker_reads_the_machine_without_the_dashboard_extra() -> None:
    done = subprocess.run(
        [sys.executable, "-c", NO_DASHBOARD_EXTRA], capture_output=True, text=True,
        timeout=60, check=False, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    assert (done.returncode, done.stderr) == (0, "")


def test_what_the_broker_imports_for_that_is_a_base_requirement() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert any(line.startswith("psutil") for line in project["dependencies"])


# ---------------------------------------------------------------------------
# 4. A request that came through a proxy is not local
# ---------------------------------------------------------------------------


def asked_with(headers: dict[str, str], host: str = "127.0.0.1") -> Any:
    from starlette.requests import Request

    return Request({
        "type": "http", "method": "GET", "path": "/", "client": (host, 5),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    })


@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.8.8", "::1", "localhost"])
def test_a_plain_request_from_this_machine_is_local(host: str) -> None:
    assert is_local_request(asked_with({"Host": "t", "User-Agent": "curl"}, host))


@pytest.mark.parametrize("header", [
    "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP", "Via",
    "X-Client-IP", "True-Client-IP", "CF-Connecting-IP",
])
def test_any_forwarding_header_makes_a_request_not_local(header: str) -> None:
    assert not is_local_request(asked_with({header: "127.0.0.1"}))


@pytest.mark.parametrize("host", ["192.168.1.50", "testclient", ""])
def test_a_caller_from_elsewhere_is_not_local(host: str) -> None:
    assert not is_local_request(asked_with({}, host))


def through_nginx(block: str, caller: str = "192.168.1.50") -> dict[str, str]:
    """The headers nginx sends for a LAN caller, by the ``proxy_set_header`` lines in *block*."""
    values = {"$remote_addr": caller, "$proxy_add_x_forwarded_for": caller, "$host": "t"}
    words = [line.strip().rstrip(";").split() for line in block.splitlines()]
    return {w[1]: values.get(w[2], w[2]) for w in words if w[:1] == ["proxy_set_header"]}


def test_the_documented_nginx_setup_needs_a_key() -> None:
    from fastapi import Depends, FastAPI
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    block = (ROOT / "docs/security.md").read_text().split("```nginx")[1].split("```")[0]
    documented = through_nginx(block)
    assert "X-Forwarded-For" in documented

    app = FastAPI()
    check = make_admin_key_dependency(AuthConfig(enabled=True, api_keys=["k"]))
    app.add_api_route("/broker/status", lambda: {}, dependencies=[Depends(check)])

    async def ask(served: Any, headers: dict[str, str]) -> int:
        transport = httpx.ASGITransport(app=served, client=("127.0.0.1", 5))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return (await client.get("/broker/status", headers=headers)).status_code

    # The broker wraps its apps like this when the proxy is in trusted_proxies. When it is
    # not, the header itself has to give the caller away.
    for served in (ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1"), app):
        assert asyncio.run(ask(served, documented)) == 401
        assert asyncio.run(ask(served, {**documented, "Authorization": "Bearer k"})) == 200
        assert asyncio.run(ask(served, {})) == 200


def test_the_swap_brake_is_not_released_through_a_proxy(app_with_stub_scheduler) -> None:
    from fastapi.testclient import TestClient

    release = {"release": True, "ttl_s": 5}
    local = TestClient(app_with_stub_scheduler.app, client=("127.0.0.1", 5))
    assert local.post(
        "/broker/swap-brake", json=release, headers={"X-Real-IP": "192.168.1.50"},
    ).status_code == 403
    assert local.post("/broker/swap-brake", json=release).status_code == 200


# ---------------------------------------------------------------------------
# 5. A model in RAM is not on the card
# ---------------------------------------------------------------------------


def loaded(*rows: dict[str, Any], **registry: float) -> list[dict[str, Any]]:
    """What the broker says when Ollama's ``/api/ps`` answers with *rows*."""
    models = {name.replace("_", ":"): ModelInfo(vram_gb=size) for name, size in registry.items()}
    tracker = VRAMTracker(BrokerConfig(models=models))
    tracker._http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"models": list(rows)})),
    )
    return [model.model_dump() for model in asyncio.run(tracker.get_loaded_models()) or []]


def model_line(models: list[dict[str, Any]], name: str) -> list[str]:
    shown = text_of(ModelsPanel().render_data({"loaded_models": models}))
    line = next(line for line in shown.splitlines() if name in line)
    return [cell.strip() for cell in line.replace("┃", "│").split("│")]


def test_a_model_on_the_cpu_holds_nothing_on_the_card() -> None:
    models = loaded({"name": "big:27b", "size": int(19.5 * GB), "size_vram": 0}, big_27b=19.5)
    assert models[0]["vram_gb"] == 19.5  # admission reads this one, and it stays
    _, on_card, declared = model_line(models, "big:27b")
    assert on_card == "0.0GB"
    assert declared == "19.5GB"  # nothing drifted: the model is as large as declared
    assert on_card_gb(models) == 0.0


def test_a_split_model_counts_only_its_part_on_the_card() -> None:
    models = loaded({"name": "big:27b", "size": 20 * GB, "size_vram": 15 * GB}, big_27b=20.0)
    assert model_line(models, "big:27b")[1:] == ["15.0GB", "20.0GB"]
    assert on_card_gb(models) == 15.0


@pytest.mark.parametrize("odd", ["9", None, True, [9]])
def test_a_figure_that_is_no_number_is_unknown(odd: Any) -> None:
    models = [{"name": "a:1b", "declared_vram_gb": 5.0, "size_vram": odd, "size_bytes": odd}]
    assert model_line(models, "a:1b")[1:] == ["?", "5.0GB"]
    assert on_card_gb(models) is None


def test_the_gauge_counts_what_is_on_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    import bastion.vram as vram

    published: list[float] = []
    monkeypatch.setattr(vram, "update_vram_used_mb", lambda gpu_index, mb: published.append(mb))
    alerts: list[Any] = []
    monkeypatch.setattr(vram.audit, "emit", lambda *event: alerts.append(event))
    tracker = VRAMTracker(BrokerConfig(models={"big:27b": ModelInfo(vram_gb=19.5)}))
    rows = [{"name": "big:27b", "size": int(19.5 * GB), "size_vram": 0}]
    tracker._http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"models": rows})),
    )
    tracker.config.gpu.total_vram_gb = 24.0
    assert asyncio.run(tracker.get_loaded_vram_gb()) == 19.5  # what callers count on
    assert published == [0.0]
    assert alerts == []
    del rows[0]["size_vram"]  # no figure: then what is booked for it has to do
    asyncio.run(tracker.get_loaded_vram_gb())
    assert published[-1] == 19.5 * 1024


def test_a_missing_figure_is_unknown_and_not_zero() -> None:
    models = loaded({"name": "a:1b", "size": 2 * GB}, {"name": "b:1b", "size": GB, "size_vram": GB})
    assert models[0]["size_vram"] is None
    assert model_line(models, "a:1b")[1] == "?"
    assert on_card_gb(models) is None
    assert on_card_gb([]) == 0.0


@pytest.mark.asyncio
async def test_the_ledger_does_not_blame_ollama_for_a_model_in_ram() -> None:
    models = [{"name": "big:27b", "size_bytes": 19 * GB, "size_vram": 0, "vram_gb": 19.0}]
    gpu_reading = {"vram_used_mb": 1024.0, "vram_total_mb": 32768.0}
    app = dashboard(StubClient(
        poll={"gpu": gpu_reading, "loaded_models": models, "state": "running"},
        get_vram_ledger={"total_bytes": 32 * GB, "allocated_bytes": 0, "reserved_bytes": 0},
    ))
    async with app.run_test(size=(160, 60)):
        await app.refresh_data()
        shown = text_of(app.query_one("#vram-ledger").content)
    assert "0.0GB (resident models)" in shown
    assert "over-reports" not in shown


@pytest.mark.asyncio
async def test_the_ledger_says_nothing_about_ollama_without_a_figure() -> None:
    app = dashboard(StubClient(
        poll={"gpu": {"vram_used_mb": 1024.0, "vram_total_mb": 32768.0}, "state": "running",
              "loaded_models": [{"name": "a:1b", "size_bytes": 2 * GB, "size_vram": None}]},
        get_vram_ledger={"total_bytes": 32 * GB, "allocated_bytes": 0, "reserved_bytes": 0},
    ))
    async with app.run_test(size=(160, 60)):
        await app.refresh_data()
        assert "resident models" not in text_of(app.query_one("#vram-ledger").content)


# ---------------------------------------------------------------------------
# 6. The CPU panel lists what uses the CPU
# ---------------------------------------------------------------------------


def program(pid: int, cpu: float, name: str | None = "") -> SimpleNamespace:
    def ended() -> str:
        raise psutil.NoSuchProcess(pid)

    info = {"pid": pid, "ppid": 1, "name": name or None, "cpu_percent": cpu, "memory_info": None}
    return SimpleNamespace(pid=pid, info=info, name=(lambda: name) if name else ended)


def busy(name: str, cores: float | None) -> programs.Program:
    return programs.Program(key=name, name=name, kind="app", cores=cores, ram=GB)


def test_the_cpu_panel_lists_the_five_busiest_with_their_figures() -> None:
    from bastion.dashboard.panels_system import CPUPanel

    rows = [busy(f"prog{n}", 9.6 - n) for n in range(7)] + [busy(programs.REST, 99.0)]
    shown = text_of(CPUPanel().render_data({"overall_pct": 1.0}, programs=rows))
    assert "9.6 cores    1.0 GB" in shown
    assert [f"prog{n}" in shown for n in range(7)] == [True] * 5 + [False] * 2
    assert programs.REST not in shown
    first = [busy("prog", None)]  # one reading gives no rate, and 0.0 would be a false one
    assert "prog" not in text_of(CPUPanel().render_data({"overall_pct": 1.0}, programs=first))


def test_a_program_that_ended_since_the_scan_is_left_out() -> None:
    procs = [program(1, 9.0), program(2, 1.0, "prog2")]
    reader = SystemDataCollector()
    with (
        patch.object(collectors.psutil, "process_iter", side_effect=lambda *_: iter(procs)),
        patch.object(hostproc, "kernel_name", return_value=None),
    ):
        snap = asyncio.run(reader.collect_process_snapshot(None))
    assert [row.name for row in snap.top_processes] == ["prog2"]


@pytest.mark.asyncio
async def test_the_alerts_stay_on_the_screen_below_five_programs() -> None:
    app = dashboard(StubClient())
    five = programs.Reading([busy(f"p{n}", 1.0) for n in range(5)], 5.0, 24, 64 * GB, 48 * GB)
    app._programs.read = lambda _view: five  # type: ignore[method-assign]
    with patch.object(collectors.psutil, "swap_memory", return_value=FULL_SWAP):
        async with app.run_test(size=(120, 45)) as pilot:
            await app.refresh_data()
            await pilot.pause()
            alerts = app.query_one("#alerts")
            assert alerts.region.bottom <= alerts.parent.region.bottom


# ---------------------------------------------------------------------------
# 7. Whose process is it
# ---------------------------------------------------------------------------


def roles(
    *rows: tuple[int, str, int, int | None], owner: int | None = 997, answers: bool = True,
) -> dict[int, str]:
    """Made-up processes. The server is another user's, so its open files can't be read."""
    seen = [hostproc.Seen(pid=pid, name=name, ppid=ppid, uid=uid) for pid, name, ppid, uid in rows]
    listeners = {} if owner is None else {4242: owner}  # socket number -> user
    with (
        patch.object(hostproc, "listeners", return_value=listeners),
        patch.object(hostproc, "_holds_socket", return_value=None),
    ):
        return hostproc.ollama_roles(seen, 11435, answers)


def test_only_the_exact_name_counts() -> None:
    assert roles((9, "my-ollama-notes", 1, 997)) == {}
    both = (812, "ollama", 1, 997), (9, "ollama-notes", 1, 997)
    assert roles(*both, owner=None) == {812: "ollama"}


def test_the_name_alone_counts_only_while_ollama_answers() -> None:
    """With no listener in sight: Ollama in a container, or `ollama run` while it is down."""
    row = (50, "ollama", 1, 1000)
    assert roles(row, owner=None, answers=True) == {50: "ollama"}
    assert roles(row, owner=None, answers=False) == {}


def test_the_broker_tells_the_reader_whether_ollama_answers(monkeypatch) -> None:
    told: list[bool] = []

    async def collect(slow_tick: bool, ollama_answers: bool = True) -> None:
        told.append(ollama_answers)

    async def status() -> Any:
        return SimpleNamespace(vram_state=states.pop(0)) if states[0] else states.pop(0)

    states: list[Any] = ["ok", "unknown", None]
    monkeypatch.setattr(server, "_collect_process_snapshot", collect)
    monkeypatch.setattr(server, "_collect_broker_status_lite", status)
    monkeypatch.setattr(server, "MachineSnapshot", lambda **_kw: SimpleNamespace())
    for _ in range(3):
        asyncio.run(server._collect_machine_snapshot(1))
    assert told == [True, False, False]


def test_that_word_reaches_the_reader(broker) -> None:
    """From the broker's snapshot down to the one function that decides, in one go."""
    broker()
    with (
        sleeping(b"ollama") as client, only_these(client),
        patch.object(hostproc, "listeners", return_value={}),
    ):
        for answers in (True, False):
            snap = asyncio.run(server._collect_process_snapshot(False, ollama_answers=answers))
            assert snap is not None and (client.pid in snap.own_pids) is answers


def test_a_wrapper_script_of_the_same_name_is_not_in_the_way() -> None:
    seen = [
        hostproc.Seen(pid=17, name="ollama", ppid=1, uid=1000),  # the script
        hostproc.Seen(pid=18, name="ollama", ppid=17, uid=1000),  # the server it started
        hostproc.Seen(pid=19, name="llama-server", ppid=18, uid=1000),
    ]
    with (
        patch.object(hostproc, "listeners", return_value={4242: 1000}),
        patch.object(hostproc, "_holds_socket", side_effect=lambda pid, _: pid == 18),
    ):
        assert hostproc.ollama_roles(seen, 11435) == {18: "ollama", 19: "runner"}


def test_a_listener_on_ipv6_and_no_other_state() -> None:
    import socket

    with socket.socket(socket.AF_INET6) as listening:
        listening.bind(("::1", 0))
        listening.listen()
        port = listening.getsockname()[1]
        with socket.create_connection(("::1", port)):
            assert list(hostproc.listeners(port).values()) == [os.getuid()]


LISTENING_OLLAMA = """
import ctypes, socket, time
s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen()
ctypes.CDLL(None).prctl(15, b"ollama", 0, 0, 0)
print(s.getsockname()[1], flush=True); time.sleep(60)
"""


def test_the_reader_finds_the_server_by_who_listens_on_the_configured_port() -> None:
    listening = subprocess.Popen([sys.executable, "-c", LISTENING_OLLAMA], stdout=subprocess.PIPE)
    try:
        assert listening.stdout is not None
        config = BrokerConfig()
        config.ollama.port = int(listening.stdout.readline())
        with sleeping(b"ollama") as client:  # `ollama run`, by the same user
            snap = asyncio.run(SystemDataCollector().collect_process_snapshot(config))
            assert client.pid not in snap.own_pids
    finally:
        listening.kill()
        listening.wait()
    assert [pid for pid, role in snap.own_pids.items() if role == "ollama"] == [listening.pid]


def test_a_lone_client_is_not_the_server_when_something_else_holds_the_port() -> None:
    """A tunnel on Ollama's port, by the same user, and `ollama run` beside it."""
    import socket

    config = BrokerConfig()
    with socket.socket() as tunnel, sleeping(b"ollama") as client:
        tunnel.bind(("127.0.0.1", 0))
        tunnel.listen()
        config.ollama.port = tunnel.getsockname()[1]
        snap = asyncio.run(SystemDataCollector().collect_process_snapshot(config))
    assert client.pid not in snap.own_pids


@pytest.mark.parametrize(("host", "here"), [
    ("gpu-box", False), ("192.168.1.9", False), ("0.0.0.0", True), ("::1", True),
    ("localhost", True), ("127.0.0.1", True),
])
def test_where_ollama_is(host: str, here: bool) -> None:
    config = BrokerConfig()
    config.ollama.host = host
    assert SystemDataCollector._ollama_is_here(config) is here


def test_ollama_and_the_runners_it_started() -> None:
    assert roles(
        (812, "ollama", 1, 997), (4711, "llama-server", 812, 997),
        (9, "my-ollama-notes", 1, 1000), (77, "llama-server", 1, 1000),
    ) == {812: "ollama", 4711: "runner"}


def test_a_runner_that_is_called_ollama_too() -> None:
    """Ollama starts itself again, as ``ollama runner``, for some models."""
    assert roles((812, "ollama", 1, 997), (900, "ollama", 812, 997)) == {
        812: "ollama", 900: "runner",
    }


def test_another_users_ollama_is_not_the_brokers() -> None:
    assert roles((812, "ollama", 1, 997), (50, "ollama", 1, 1000)) == {812: "ollama"}
    assert roles((50, "ollama", 1, 1000)) == {}
    assert roles((50, "ollama", 1, None)) == {}


def test_two_candidates_mean_unknown() -> None:
    assert roles((812, "ollama", 1, 997), (813, "ollama", 1, 997)) == {}
    assert roles((812, "ollama", 1, 997), (813, "ollama", 1, 1000), owner=None) == {}


def test_the_open_socket_settles_it_between_two() -> None:
    """``ollama run`` in a terminal has the server's name, and often its user."""
    import socket

    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        listening.listen()
        port = listening.getsockname()[1]
        assert set(hostproc.listeners(port).values()) == {os.getuid()}
        with sleeping(b"ollama") as client:
            seen = [
                hostproc.Seen(pid=os.getpid(), name="ollama", ppid=1, uid=os.getuid()),
                hostproc.Seen(pid=client.pid, name="ollama", ppid=1, uid=os.getuid()),
            ]
            assert hostproc.ollama_roles(seen, port) == {os.getpid(): "ollama"}
    assert hostproc.listeners(port) == {}


def test_an_ollama_on_another_computer_is_no_local_process() -> None:
    config = BrokerConfig()
    seen = [hostproc.Seen(pid=812, name="ollama", ppid=1, uid=997)]
    with patch.object(hostproc, "listeners", return_value={}):
        assert 812 in SystemDataCollector()._build_own_pid_registry(config, seen)
        config.ollama.host = "192.168.1.9"
        assert 812 not in SystemDataCollector()._build_own_pid_registry(config, seen)


def test_roles_are_worked_out_on_every_scan() -> None:
    """The slow tick is skipped while the card can't be read, and a runner comes and goes."""
    reader = SystemDataCollector()
    with (
        patch.object(hostproc, "listeners", return_value={}),
        sleeping(b"ollama") as server_proc,
        patch.object(gpu, "_backend", Card((server_proc.pid, "x"))),
    ):
        with only_these(server_proc):
            first = asyncio.run(reader.collect_process_snapshot(None, slow_tick=True))
        assert first.own_pids[server_proc.pid] == "ollama"
        assert first.gpu_processes[0].role == "ollama"
        # A second one: now nobody can say which is the broker's.
        with sleeping(b"ollama") as other, only_these(server_proc, other):
            second = asyncio.run(reader.collect_process_snapshot(None))
    assert server_proc.pid not in second.own_pids
    assert second.gpu_processes[0].role is None
    assert not second.gpu_processes[0].is_inference_owned


# ---------------------------------------------------------------------------
# 8. The Correlation panel and swap get what the broker and the kernel say
# ---------------------------------------------------------------------------


def test_the_correlation_panel_gets_the_risk_the_broker_reports() -> None:
    from fastapi import FastAPI

    risk = RiskIndexResult(score=0.42, level="elevated", dominant_factor="thermal_headroom")
    snap = MachineSnapshot(snapshot_ts=time.time(), correlation=CorrelationState(risk_index=risk))
    app = FastAPI()
    app.add_api_route("/broker/snapshot", server._handle_snapshot, methods=["GET"])

    async def fetch() -> dict[str, Any]:
        client = BastionClient("http://t")
        client._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        return await client.get_snapshot()

    server._machine_snapshot_deque.clear()
    server._machine_snapshot_deque.appendleft(snap.model_dump())
    try:
        got = asyncio.run(fetch())
    finally:
        server._machine_snapshot_deque.clear()
    shown = text_of(CorrelationPanel().render_data(got.get("correlation")))
    assert "no data" not in shown
    assert "0.42" in shown


def test_the_memory_panel_shows_swap_as_the_reader_reports_it() -> None:
    with patch.object(collectors.psutil, "swap_memory", return_value=FULL_SWAP):
        shown = text_of(MemoryPanel().render_data(SystemDataCollector().get_memory_data()))
    assert "6.0 / 8.0 GB" in shown


@pytest.mark.asyncio
async def test_alerts_are_judged_after_the_snapshot_arrived() -> None:
    app = dashboard(StubClient(get_processes={"collected_at": 5.0}))
    seen: list[Any] = []
    real = app._evaluate_alerts

    def judge(data: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append((app._last_process_snapshot or {}).get("collected_at"))
        return real(data)

    app._evaluate_alerts = judge  # type: ignore[method-assign]
    async with app.run_test(size=(160, 60)):
        await app.refresh_data()
    assert seen == [5.0]


# ---------------------------------------------------------------------------
# The joints: the real reader, through the real broker, into the real dashboard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_whole_way_from_the_kernel_to_the_screen(broker) -> None:
    """The test that was missing. Every fault above that hid in a joint shows here."""
    from bastion.server import create_app

    risk = RiskIndexResult(score=0.42, level="elevated", dominant_factor="thermal_headroom")

    async def correlation(_snapshot: Any) -> CorrelationState:
        return CorrelationState(risk_index=risk)

    odd = b"odd[/x]\xc5"
    with (
        sleeping(odd) as proc,
        patch.object(gpu, "_backend", Card((proc.pid, "/opt/me/bin/x"))),
        patch.object(server, "_collect_correlation_state", correlation),
        patch.object(collectors.psutil, "swap_memory", return_value=FULL_SWAP),
        # The panel lists the five busiest. A sleeping program is not among them on a machine
        # with many services, so this one has none.
        patch.object(programs, "_units", side_effect=lambda: iter(())),
    ):
        only = psutil.Process(proc.pid)
        broker(proc.pid)
        app_config = server._config
        served = create_app(app_config)
        snap = await server._collect_machine_snapshot(0)
        server._machine_snapshot_deque.appendleft(snap.model_dump())

        client = BastionClient("http://localhost")
        client._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=served))
        app = dashboard(client)

        def just_the_one(attrs: list[str]) -> Iterator[Any]:
            only.info = only.as_dict(attrs)  # type: ignore[attr-defined]
            return iter([only])

        with patch.object(collectors.psutil, "process_iter", side_effect=just_the_one):
            async with app.run_test(size=(200, 80)) as pilot:
                await pilot.press("3", "t")
                for _ in range(2):  # the first reading only sets the starting point
                    await app.refresh_data()
                assert app._connected, app._failure
                screen = {
                    name: text_of(app.query_one(f"#{name}").content)
                    for name in ("cpu", "memory", "processes", "correlation")
                }
                await pilot.press("g")
                await pilot.pause()
                kill_row = str(app.screen.query_one(f"#gpuproc-{proc.pid}").label)
    name = "odd[/x]\ufffd"
    assert name in screen["cpu"]
    assert "6.0 / 8.0 GB" in screen["memory"]
    assert name in screen["processes"]
    assert "0.42" in screen["correlation"]
    assert name in kill_row


# ---------------------------------------------------------------------------
# A planted secret comes out nowhere
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("two_ports", [False, True])
def test_a_planted_secret_reaches_no_answer_no_stream_and_no_log(
    broker, tmp_path: Path, caplog: pytest.LogCaptureFixture, two_ports: bool,
) -> None:
    """A program carries the secret in its title, its arguments and its folder."""
    from fastapi.testclient import TestClient

    from bastion.server import create_admin_app, create_app

    folder = tmp_path / SECRET
    folder.mkdir()
    caplog.set_level(logging.DEBUG)
    title = f"report-worker-nightly --api-key={SECRET}"
    with (
        sleeping(b"report-worker-n", title, f"--token={SECRET}", cwd=folder) as proc,
        patch.object(gpu, "_backend", Card((proc.pid, f"{folder}/python --key {SECRET}"))),
    ):
        broker(proc.pid, churn_threshold=0)
        reader = server._get_system_collector()
        reader._last_pid_set = set()  # so this very scan reports a burst, with names

        async def two_readings() -> None:
            for _ in range(2):
                snap = await server._collect_machine_snapshot(0)
                server._machine_snapshot_deque.appendleft(snap.model_dump())

        asyncio.run(two_readings())
        latest = server._machine_snapshot_deque[-1]["process"]
        for part in ("watchlist_hits", "gpu_processes", "recent_churn_events"):
            assert latest[part], f"{part} is empty, so this test would prove nothing"

        app = (create_admin_app if two_ports else create_app)(server._config)
        client = TestClient(app, client=("127.0.0.1", 5), raise_server_exceptions=False)
        answers = {}
        for path, methods in routes_of(app).items():
            if (
                path.startswith("/broker/") and "GET" in methods
                and "{" not in path and path != "/broker/snapshot/stream"
            ):
                answers[path] = client.get(path).text
        for query in ("history=5", "include_ring=true"):
            answers[query] = client.get(f"/broker/snapshot?{query}").text

        async def one_frame() -> bytes:
            stream = server._sse_wrapper(server._snapshot_stream_events(ANY_REQUEST))
            try:
                return await anext(stream)
            finally:
                await stream.aclose()

        answers["stream"] = asyncio.run(one_frame()).decode()

    assert {"/broker/processes", "/broker/snapshot", "/broker/status"} <= set(answers)
    for name in ("/broker/processes", "/broker/snapshot", "history=5", "stream"):
        assert "report-worker-n" in answers[name], f"{name} names no program at all"
    leaks = [name for name, body in answers.items() if SECRET in body]
    assert leaks == []
    assert [line for line in caplog.messages if SECRET in line] == []
    assert SECRET not in caplog.text


def test_a_snapshot_from_before_these_fields_still_loads() -> None:
    old = ProcessSnapshot.model_validate({
        "collected_at": 1.0, "gpu_processes": [{"pid": 1, "name": "x"}],
    })
    assert old.machine is None and old.gpu_processes[0].start_ticks is None
