"""What the dashboard says must be what the broker said, or that it does not know.

From the UX review of 2026-11-28, rows a1, a2, a3, a8, a9 and b4.
"""

from __future__ import annotations

import asyncio
import re
import signal
import subprocess
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pytest

import bastion.dashboard.app as app_module
from bastion.checkout import commits_ahead
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.client import describe_failure
from bastion.dashboard.modals import FAN_HELPER_MISSING
from bastion.dashboard.panels_broker import QueuePanel, SchedulerPanel, stall_text
from bastion.dashboard.statusbar import SafetyLimitsBar, StatusBar

URL = "http://127.0.0.1:11434"


@asynccontextmanager
async def _dashboard(
    answer: Any, **kwargs: Any,
) -> AsyncIterator[tuple[BastionDashboard, Any]]:
    """The real app over a transport that answers with ``answer(request)``."""
    app = BastionDashboard(url=URL, interval=3600.0, auto_fan=False, **kwargs)
    await app._client._client.aclose()
    app._client._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    async with app.run_test(size=(160, 60)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        yield app, pilot


def _status(**over: Any) -> dict[str, Any]:
    return {"state": "running", "gpu": {}, "max_vram_gb": 25.0, "max_temperature_c": 79, **over}


def _broker(status: dict[str, Any], **routes: Any) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/broker/status":
            return httpx.Response(200, json=status)
        return httpx.Response(200, json=routes.get(path.rsplit("/", 1)[-1], {}))
    return answer


# ── a1: the limits line ─────────────────────────────────────────────────


async def test_the_limits_line_shows_the_brokers_limits() -> None:
    async with _dashboard(_broker(_status())) as (app, _pilot):
        line = app.query_one("#safety-bar", SafetyLimitsBar).render().plain
    assert "25.0GB" in line
    assert "79°C" in line
    assert "26.0" not in line


async def test_the_key_hints_stay_whole_when_the_limits_arrive_late() -> None:
    """The dashboard opened before the broker did, in a narrow terminal."""
    app = BastionDashboard(url=URL, interval=3600.0, auto_fan=False)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        bar = app.query_one("#safety-bar", SafetyLimitsBar)
        before = bar.size.height
        bar.update_limits(25.0, 79)
        await pilot.pause()
        lines = bar.render().wrap(app.console, bar.size.width)
        assert bar.size.height >= len(lines) >= before


def test_the_limits_line_claims_nothing_before_it_knows() -> None:
    line = SafetyLimitsBar().render().plain
    limits = line.splitlines()[0]
    assert not re.search(r"\d", limits), limits
    assert limits.count("unknown") == 2


# ── a2: the fan goes back to automatic on quit ──────────────────────────


@asynccontextmanager
async def _fan_app(speeds: list[str], ok: bool = True) -> AsyncIterator[tuple[Any, Any]]:
    def write(speed: str) -> tuple[bool, str]:
        speeds.append(speed)
        return (True, "ok") if ok else (False, "no sudo")

    with (
        patch("bastion.dashboard.app.set_fan_speed", side_effect=write),
        patch("bastion.dashboard.app.fan_control_available", return_value=True),
    ):
        async with _dashboard(_broker(_status())) as (app, pilot):
            app._auto_fan_enabled = True
            yield app, pilot


def _pick(app: BastionDashboard, choice: str) -> None:
    app.push_screen = lambda _screen, callback=None: callback(choice)  # type: ignore[method-assign,assignment]
    app.action_fan_control()


async def test_a_picked_speed_is_released_on_quit() -> None:
    speeds: list[str] = []
    async with _fan_app(speeds) as (app, _pilot):
        _pick(app, "70")
    assert speeds == ["70", "auto"]


async def test_a_curve_speed_is_released_on_quit() -> None:
    speeds: list[str] = []
    async with _fan_app(speeds) as (app, _pilot):
        app._apply_auto_fan("90")
    assert speeds == ["90", "auto"]


async def test_switching_the_curve_off_releases_its_speed_at_once() -> None:
    """It used to forget the speed instead, and the fan stayed there for good."""
    speeds: list[str] = []
    async with _fan_app(speeds) as (app, _pilot):
        app._apply_auto_fan("90")
        _pick(app, "toggle-auto")
        assert speeds == ["90", "auto"]
    assert speeds == ["90", "auto"], "nothing is held any more, so quitting writes nothing"


async def test_switching_the_curve_off_keeps_a_picked_speed() -> None:
    speeds: list[str] = []
    async with _fan_app(speeds) as (app, _pilot):
        _pick(app, "70")
        app._apply_auto_fan("90")
        _pick(app, "toggle-auto")
        assert speeds == ["70", "90", "70"]
    assert speeds[-1] == "auto"


@pytest.mark.parametrize("choices", [[], ["70", "auto"]])
async def test_control_a_fan_the_dashboard_does_not_hold_is_left_alone(
    choices: list[str],
) -> None:
    speeds: list[str] = []
    async with _fan_app(speeds) as (app, _pilot):
        for choice in choices:
            _pick(app, choice)
        before = list(speeds)
    assert speeds == before


async def test_a_write_that_failed_part_way_is_released_on_quit() -> None:
    """The card's own curve is suspended first, so a failed write may hold the fan."""
    speeds: list[str] = []
    async with _fan_app(speeds, ok=False) as (app, _pilot):
        _pick(app, "70")
        assert speeds == ["70", "auto"], "the first try to give it back comes at once"
        first = app.release_fan()
        assert first is not None and "70%" in first and "no sudo" in first
        assert app.release_fan() == first, "a failed release must not be forgotten"
    assert speeds == ["70", *["auto"] * 4], "quitting tries once more"


async def test_switching_the_curve_off_releases_a_half_set_fan() -> None:
    speeds: list[str] = []
    async with _fan_app(speeds, ok=False) as (app, _pilot):
        app._apply_auto_fan("70")
        assert speeds == ["70", "auto"]
        _pick(app, "toggle-auto")
        assert speeds == ["70", "auto", "auto"]


@pytest.mark.parametrize("message", [
    FAN_HELPER_MISSING,
    "Error: could not list GPUs and fans: ERROR: Unable to find display on any available system",
    "Error: nvidia-settings lists no GPU on this X display",
    "Error: nvidia-settings lists no controllable fan",
])
async def test_control_a_write_that_never_started_holds_nothing(message: str) -> None:
    with (
        patch("bastion.dashboard.app.set_fan_speed", return_value=(False, message)),
        patch("bastion.dashboard.app.fan_control_available", return_value=True),
    ):
        async with _dashboard(_broker(_status())) as (app, _pilot):
            _pick(app, "70")
            assert app.release_fan() is None


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
async def test_a_kill_or_a_closed_terminal_ends_like_q(sig: signal.Signals) -> None:
    loop = MagicMock()
    async with _dashboard(_broker(_status())) as (app, _pilot):
        with (
            patch.object(BastionDashboard, "is_headless", False),
            patch("bastion.dashboard.app.asyncio.get_running_loop", return_value=loop),
            patch.object(app, "set_interval"),
        ):
            app.on_mount()
        assert call(sig, app.exit) in loop.add_signal_handler.call_args_list


def test_a_failed_release_is_said_on_the_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    from bastion import dashboard

    app = MagicMock()
    app.release_fan.return_value = "The fan is still held at 90%: no sudo"
    with (
        patch("bastion.dashboard.app.BastionDashboard", return_value=app),
        patch("bastion.dashboard._detect_admin_url", return_value=URL),
    ):
        app.run.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            dashboard.main([])
    app.release_fan.assert_called_once()
    assert "still held at 90%" in capsys.readouterr().err


# ── a3: which broker, and what went wrong ───────────────────────────────


def _http_error(code: int, body: Any = None) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", URL)
    return httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(code, json=body or {}, request=request),
    )


@pytest.mark.parametrize(
    ("exc", "label", "words"),
    [
        (httpx.ConnectError("[Errno 111] Connection refused"), "NO BROKER", "refused"),
        (httpx.ConnectError("All connection attempts failed"), "NO BROKER", "no broker"),
        (httpx.ConnectError("[Errno -2] Name or service not known"), "NO BROKER", "host"),
        (httpx.ReadTimeout(""), "NO BROKER", "timed out"),
        (_http_error(401, {"detail": "Missing Authorization header"}), "NO ACCESS", "--api-key"),
        (_http_error(403), "NO ACCESS", "403"),
        (_http_error(429, {"detail": "Too many failed"}), "NO ACCESS", "Too many failed"),
        (_http_error(500), "BROKER ERROR", "500"),
        (_http_error(404), "NO BROKER", "not a BASTION broker"),
        (ValueError("Expecting value"), "NO BROKER", "not a BASTION broker"),
        (httpx.LocalProtocolError("Illegal header value b'Bearer S\\r'"), "NO ACCESS", "key"),
    ],
)
def test_a_failure_is_named(exc: Exception, label: str, words: str) -> None:
    got_label, cause = describe_failure(exc)
    assert got_label == label
    assert words in cause


async def test_a_key_that_cannot_be_sent_is_never_shown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A key read from a file with Windows line ends keeps a \\r at its end."""
    from bastion.dashboard.client import BastionClient, error_text

    caplog.set_level("DEBUG", logger="bastion.dashboard.client")
    # httpx refuses the header once it is connected, so something must listen.
    server = await asyncio.start_server(lambda _reader, writer: writer.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = BastionClient(f"http://127.0.0.1:{port}", api_key="KEYSECRET\r")
    said = []
    try:
        for ask in (client.poll, client.post_drain, client.fetch_catalog):
            with pytest.raises((httpx.LocalProtocolError, ValueError)) as caught:
                await ask()
            said += [error_text(caught.value), *describe_failure(caught.value)]
        await client.get_queue()
    finally:
        await client.close()
        server.close()
    assert "KEYSECRET" not in " ".join(said) + caplog.text
    assert "--api-key" in said[0]
    assert "GET /broker/queue failed" in caplog.text


async def test_the_status_line_names_the_url_and_the_cause() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Missing Authorization header"})

    async with _dashboard(refuse) as (app, _pilot):
        line = str(app.query_one("#status-bar", StatusBar).render())
    assert URL in line
    assert "NO ACCESS" in line
    assert "--api-key" in line
    assert "NO BROKER" not in line, "it is up, and only wants a key"


@pytest.mark.parametrize("size", [(170, 48), (100, 30), (80, 24)])
async def test_the_status_line_is_really_on_screen(size: tuple[int, int]) -> None:
    """Both top lines were docked to the same edge, so one covered the other."""
    app = BastionDashboard(url=URL, interval=3600.0, auto_fan=False)
    await app._client._client.aclose()
    app._client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})),
    )
    async with app.run_test(size=size) as pilot:
        await app.refresh_data()
        await pilot.pause()
        status = app.query_one(StatusBar).region
        limits = app.query_one(SafetyLimitsBar).region
        main = app.query_one("#main").region
        assert not status.overlaps(limits)
        assert not limits.overlaps(main)
        assert app.screen.get_widget_at(status.x, status.y)[0].id == "status-bar"
        shown = app.export_screenshot().replace("&#160;", " ")
        assert "NO ACCESS" in shown and "--api-key" in shown


async def test_the_cause_stays_visible_over_old_data() -> None:
    up = [True]

    def answer(request: httpx.Request) -> httpx.Response:
        if up[0]:
            return _broker(_status())(request)
        raise httpx.ConnectError("[Errno 111] Connection refused")

    async with _dashboard(answer) as (app, pilot):
        up[0] = False
        await app.refresh_data()
        await pilot.pause()
        line = str(app.query_one("#status-bar", StatusBar).render())
        alerts = app._evaluate_alerts(app._last_data or {})
    assert "STALE" in line and "refused" in line and URL in line
    assert any("refused" in a["message"] for a in alerts)


# ── a8: stalls in plain words ───────────────────────────────────────────


def _stall_codes() -> set[str]:
    source = Path(app_module.__file__).parents[1].joinpath("scheduler.py").read_text()
    codes = set(re.findall(r'_set_stall\("(\w+)"', source))
    codes |= set(re.findall(r'\breason = "(\w+)"', source))
    codes |= set(re.findall(r'StrainDecision\(True, [^"]*"(\w+)"', source))
    codes |= set(re.findall(r'"(gpu_\w+)" if ', source))
    return codes


def test_every_stall_the_scheduler_can_report_has_words() -> None:
    codes = _stall_codes()
    assert {"swap_cooldown", "strain_pacing", "gpu_unknown", "tracker_state_unknown"} <= codes
    for code in codes:
        words = stall_text(code)
        assert "_" not in words and words != code, f"{code} has no plain words"
        assert len(words) <= 34, f"{code}: too long for the panel's column"


def test_an_unknown_stall_code_is_shown_as_it_is() -> None:
    assert "brand_new_code" in stall_text("brand_new_code")


@pytest.mark.parametrize("code", ["gpu_unknown", "swap_cooldown", "strain_pacing"])
async def test_the_queue_panel_uses_the_words(code: str) -> None:
    from tests.test_panels_gpu import _Harness

    app = _Harness(QueuePanel())
    async with app.run_test():
        table = app.panel.render_data(_status(queue_depth=2), queue_diag={"stall_reason": code})
        cells = " ".join(str(c) for c in table.columns[1]._cells)
        emptied = app.panel.render_data(_status(queue_depth=0), queue_diag={"stall_reason": code})
    assert stall_text(code) in cells
    assert code not in cells
    # The scheduler keeps its last reason when the queue empties.
    assert stall_text(code) not in " ".join(str(c) for c in emptied.columns[1]._cells)


async def test_the_breaker_panel_claims_nothing_without_data() -> None:
    from bastion.dashboard.panels_broker import CircuitBreakerPanel
    from tests.test_panels_gpu import _Harness

    app = _Harness(CircuitBreakerPanel())
    async with app.run_test():
        table = app.panel.render_data({})
        cells = " ".join(str(c) for column in table.columns for c in column._cells)
    assert "no data" in cells
    assert "unhealthy" not in cells and "stopped" not in cells


# ── a9: the [t] hint ────────────────────────────────────────────────────


def test_the_t_hint_says_what_t_does() -> None:
    line = SafetyLimitsBar().render().plain
    assert "race" not in line, "[t] hides the trace panel; it does not show it"
    assert "[t]" in line


# ── b4: which code is running ───────────────────────────────────────────


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null",
         *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, list[str]]:
    _git(tmp_path, "init", "-q", "-b", "main")
    shas = []
    for i in range(3):
        _git(tmp_path, "commit", "-q", "--allow-empty", "-m", str(i))
        shas.append(_git(tmp_path, "rev-parse", "HEAD"))
    return tmp_path, shas


def test_commits_ahead_counts_from_the_running_commit(repo: tuple[Path, list[str]]) -> None:
    path, shas = repo
    assert commits_ahead(shas[2], path) == 0
    assert commits_ahead(shas[0], path) == 2


def test_commits_ahead_does_not_guess(repo: tuple[Path, list[str]], tmp_path: Path) -> None:
    path, shas = repo
    assert commits_ahead("unknown", path) is None
    assert commits_ahead("", path) is None
    assert commits_ahead("f" * 40, path) is None
    assert commits_ahead("--all", path) is None
    assert commits_ahead(shas[0], tmp_path / "nowhere") is None
    # The broker runs a commit this checkout has gone back from.
    _git(path, "checkout", "-q", "--detach", shas[0])
    assert commits_ahead(shas[2], path) is None


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ({"version": "0.6.0", "git_sha": "6c3d5b2e2625", "commits_behind": 0},
         "0.6.0 at 6c3d5b2"),
        ({"version": "0.6.0", "git_sha": "6c3d5b2e2625", "commits_behind": 4},
         "0.6.0 at 6c3d5b2; its checkout is 4 commits ahead, restart with [s]"),
        ({"version": "0.6.0", "git_sha": "6c3d5b2e2625", "commits_behind": 1},
         "0.6.0 at 6c3d5b2; its checkout is 1 commit ahead, restart with [s]"),
        # An older broker does not say, and neither does the dashboard.
        ({"version": "0.6.0", "git_sha": "6c3d5b2e2625"}, "0.6.0 at 6c3d5b2"),
        ({"version": "0.6.0", "git_sha": "unknown", "commits_behind": None}, "0.6.0"),
        ({}, "n/a"),
    ],
)
async def test_the_scheduler_panel_names_the_running_code(
    version: dict[str, Any], expected: str,
) -> None:
    from tests.test_panels_gpu import _Harness

    app = _Harness(SchedulerPanel())
    async with app.run_test():
        table = app.panel.render_data(_status(), version=version)
        cells = dict(zip(
            (str(c) for c in table.columns[0]._cells),
            (str(c) for c in table.columns[1]._cells), strict=True,
        ))
    assert cells["Code"] == expected


@pytest.mark.parametrize("factory", ["create_app", "create_admin_app"])
async def test_the_broker_compares_itself_with_its_own_checkout(
    factory: str, repo: tuple[Path, list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not with the dashboard's: a restart runs the broker's own files again."""
    import bastion.server as server
    from bastion.models import BrokerConfig

    path, shas = repo
    monkeypatch.setattr(server, "_GIT_SHA", shas[0])
    monkeypatch.setattr(server, "CHECKOUT", path)
    transport = httpx.ASGITransport(app=getattr(server, factory)(BrokerConfig()))
    async with httpx.AsyncClient(transport=transport, base_url=URL) as client:
        body = (await client.get("/broker/version")).json()
    assert body["commits_behind"] == 2


async def test_many_version_calls_ask_git_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each call ran git twice; three hundred at once held up /broker/livez."""
    import bastion.checkout as checkout

    now = [1000.0]
    asked: list[str] = []

    def count(running: str, _checkout: Path) -> int:
        asked.append(running)
        time.sleep(0.05)  # git takes a moment, and the others arrive meanwhile
        return len(asked)

    monkeypatch.setattr(checkout, "commits_ahead", count)
    monkeypatch.setattr(checkout, "_monotonic", lambda: now[0])
    lately = checkout.CommitsAhead()
    answers = await asyncio.gather(*(lately.get("a" * 40, Path("x")) for _ in range(50)))
    assert (answers, len(asked)) == ([1] * 50, 1)
    now[0] += 29
    assert await lately.get("a" * 40, Path("x")) == 1
    now[0] += 2
    assert await lately.get("a" * 40, Path("x")) == 2
    assert await lately.get("b" * 40, Path("x")) == 3, "another commit is another question"


@pytest.mark.parametrize("factory", ["create_app", "create_admin_app"])
async def test_the_version_page_remembers_the_answer(
    factory: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bastion.checkout as checkout
    import bastion.server as server
    from bastion.models import BrokerConfig

    asked: list[str] = []
    monkeypatch.setattr(checkout, "commits_ahead", lambda running, _c: asked.append(running) or 7)
    monkeypatch.setattr(server, "_commits_ahead", checkout.CommitsAhead())
    transport = httpx.ASGITransport(app=getattr(server, factory)(BrokerConfig()))
    async with httpx.AsyncClient(transport=transport, base_url=URL) as client:
        for _ in range(4):
            assert (await client.get("/broker/version")).json()["commits_behind"] == 7
    assert len(asked) == 1


async def test_the_version_reaches_the_panel_and_is_asked_for_rarely() -> None:
    version = {"version": "9.9.9", "git_sha": "6c3d5b2e2625", "commits_behind": 4}
    async with _dashboard(_broker(_status(), version=version)) as (app, _pilot):
        ask = AsyncMock(return_value=version)
        app._client.get_version = ask  # type: ignore[method-assign]
        panel = app.query_one(SchedulerPanel)
        with patch.object(panel, "render_data", wraps=panel.render_data) as render:
            for _ in range(3):
                await app.refresh_data()
        assert [c.kwargs["version"] for c in render.call_args_list] == [version] * 3
        ask.assert_not_awaited()


async def test_a_notice_keeps_the_square_brackets_of_the_brokers_reason() -> None:
    """nvidia-smi names a lost card "[Unknown Error]", which reads as markup."""
    async with _dashboard(_broker(_status())) as (app, pilot):
        app.say("The GPU can't be read: [GPU is lost], [/nope]")
        await pilot.pause()
        (notice,) = app._notifications
        assert notice.message == "The GPU can't be read: [GPU is lost], [/nope]"
        assert notice.markup is False


async def test_textuals_own_notices_keep_their_markup(tmp_path: Path) -> None:
    """They read "Press [b]q[/b] to quit the app" with the tags on show."""
    async with _dashboard(_broker(_status())) as (app, pilot):
        await pilot.press("ctrl+c")
        app.deliver_screenshot(path=str(tmp_path))
        await pilot.pause(0.3)
        own = {notice.title: notice for notice in app._notifications}
        assert "[b]" in own["Do you want to quit?"].message
        assert own["Do you want to quit?"].markup is True
        assert own["Screenshot"].markup is True


def test_every_notice_of_ours_goes_through_say() -> None:
    """A plain notify() would take the broker's brackets for markup again."""
    folder = Path(__file__).resolve().parents[1] / "src/bastion/dashboard"
    plain = [
        f"{path.name}:{n}" for path in folder.glob("*.py")
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if ".notify(" in line and "markup=False" not in line
    ]
    assert plain == []
