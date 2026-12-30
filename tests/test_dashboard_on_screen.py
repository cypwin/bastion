"""What a person sees: the real dashboard, at the window sizes people have.

The alerts sat at the bottom of the middle column, below the fold of any window under 55
rows. The brake, the governor and the pins were on no panel, though the broker sends all
three.
"""
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import html
import json
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from textual.app import App

import bastion.server as server
from bastion.dashboard import app as dashboard_app
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.panels_broker import ProtectionPanel, brake_text
from bastion.dashboard.panels_gpu import ModelsPanel
from bastion.dashboard.panels_secondary import AuditStreamPanel
from bastion.dashboard.panels_system import NetworkPanel
from tests.conftest import make_request
from tests.test_gpu_unreadable import (  # noqa: F401
    FINE,
    _lose_the_card,
    broker,
    clock,
    readings,
)
from tests.test_gpu_unreadable import _loaded as loaded_models

URL = "http://127.0.0.1:11434"
SIZES = [(80, 24), (120, 35), (200, 55)]


def _status(**over: Any) -> dict[str, Any]:
    return {
        "state": "running", "gpu": {"temperature_c": 60, "power_draw_watts": 300.0},
        "gpu_state": "ok", "gpu_is_safe": True, "vram_state": "ok", "loaded_models": [],
        "max_vram_gb": 25.0, "max_temperature_c": 83, "max_power_watts": 600.0,
        "queue_depth": 0, **over,
    }


@asynccontextmanager
async def _dashboard(
    status: dict[str, Any], size: tuple[int, int] = (120, 35), layout: str = "standard",
    transport: httpx.AsyncBaseTransport | None = None, **routes: Any,
) -> AsyncIterator[tuple[BastionDashboard, Any]]:
    """The real app over a made-up broker, or over the one behind *transport*."""

    def answer(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=status if name == "status" else routes.get(name, {}))

    app = BastionDashboard(url=URL, interval=3600.0, auto_fan=False, layout_mode=layout)
    await app._client._client.aclose()
    app._client._client = httpx.AsyncClient(transport=transport or httpx.MockTransport(answer))
    app._programs.read = lambda _view: (_ for _ in ()).throw(OSError)  # type: ignore[method-assign]
    async with app.run_test(size=size) as pilot:
        await app.refresh_data()
        await pilot.pause()
        yield app, pilot


def _screen(app: App[Any]) -> str:
    return html.unescape(app.export_screenshot()).replace("\xa0", " ")


def _top(app: BastionDashboard) -> str:
    return str(app.query_one("#status-bar").render())


def _box(app: BastionDashboard, box: str, row: str) -> str:
    """The value beside *row* in one of the boxes."""
    names, values = app.query_one(f"#{box}").content.columns[:2]
    return str(dict(zip(map(str, names.cells), values.cells, strict=True)).get(row, ""))


# ── the alerts ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("layout", ["compact", "standard", "full"])
@pytest.mark.parametrize("size", SIZES)
async def test_an_alert_sits_right_under_the_top_lines(
    size: tuple[int, int], layout: str,
) -> None:
    async with _dashboard(_status(queue_depth=60), size, layout) as (app, _pilot):
        above, box = app.query_one("#safety-bar").region, app.query_one("#alerts-box").region
        assert box.y == above.bottom and box.height == 1
        assert app.query_one("#main").region.y == box.bottom
        assert "60 requests wait" in _screen(app)


async def test_no_alert_takes_no_room() -> None:
    async with _dashboard(_status()) as (app, _pilot):
        assert app.query_one("#alerts-box").region.height == 0
        assert app.query_one("#main").region.y == app.query_one("#safety-bar").region.bottom


async def test_the_box_goes_when_the_alert_ends() -> None:
    status = _status(queue_depth=60)
    async with _dashboard(status) as (app, pilot):
        assert app.query_one("#alerts-box").display is True
        status["queue_depth"] = 0
        await app.refresh_data()
        await pilot.pause()
        assert app.query_one("#alerts-box").display is False


async def test_many_alerts_leave_room_for_the_rest() -> None:
    """They scroll then, and the bar beside them shows that there are more."""
    async with _dashboard(_status(), (80, 24)) as (app, pilot):
        many = [{"severity": "warn", "message": f"alert {n}"} for n in range(30)]
        app._show_alerts(many)
        await pilot.pause()
        box = app.query_one("#alerts-box")
        assert box.region.height <= 10 and box.max_scroll_y > 0
        assert app.query_one("#main").region.height >= 8


async def test_what_the_top_line_says_is_not_said_twice() -> None:
    lost = "The GPU can't be read: Unknown Error"
    status = _status(gpu={}, gpu_state="unknown", gpu_is_safe=None,
                     gpu_state_reason="Unknown Error", queue_depth=12)
    bad = {"healthy": False, "reason": lost, "gpu_state": "unknown"}
    async with _dashboard(status, health=bad) as (app, _pilot):
        assert lost in _top(app)
        shown = str([str(c) for c in app.query_one("#alerts").content.columns[1].cells])
    assert "12 requests" in shown and "can't be read" not in shown


async def test_a_drain_does_not_hide_that_the_card_is_lost(
    real: dict[str, Any], clock: list[float], readings: list[Any],
) -> None:
    """The broker names only the drain when its setting lets it run without readings."""
    real["config"].gpu.hardware_gate_fail_mode = "open"
    await _lose_the_card(clock, readings)
    await real["scheduler"].drain("operator request (POST /broker/drain)")
    transport = httpx.ASGITransport(app=server.create_app(real["config"]))
    async with _dashboard({}, (120, 35), transport=transport) as (app, _pilot):
        assert "draining" in _top(app) and "can't be read" not in _top(app)
        assert "The GPU can't be read" in _screen(app)


# ── the keys that scroll ────────────────────────────────────────────────


@pytest.mark.parametrize("waits", [0, 60])  # without an alert, and with one
@pytest.mark.parametrize("layout", ["compact", "standard"])
async def test_the_arrow_keys_scroll_the_first_column(layout: str, waits: int) -> None:
    async with _dashboard(_status(queue_depth=waits), (80, 24), layout) as (app, pilot):
        await pilot.press("down", "down", "pagedown")
        await pilot.wait_for_animation()
        assert app.query_one("#left-col").scroll_y > 0


async def test_the_keys_go_on_when_the_alert_they_scrolled_ends() -> None:
    status = _status(queue_depth=60)
    async with _dashboard(status, (80, 24)) as (app, pilot):
        app.query_one("#alerts-box").focus()
        status["queue_depth"] = 0
        await app.refresh_data()
        await pilot.press("down", "down")
        await pilot.wait_for_animation()
        assert app.query_one("#left-col").scroll_y > 0


# ── what answers is no broker, or an odd one ────────────────────────────


@pytest.mark.parametrize("answer", [
    [], "ok", True, None, {}, {"status": "ok"}, {"state": None}, {"state": 1},
])
async def test_an_answer_that_no_broker_gives(answer: Any) -> None:
    async with _dashboard(answer) as (app, _pilot):
        assert "NO BROKER" in _top(app) and "not a BASTION broker" in _top(app)


@pytest.mark.parametrize(("route", "odd", "word"), [
    ("status", _status(gpu=None), "BROKER ERROR"),
    ("status", _status(loaded_models=[None]), "BROKER ERROR"),
    ("status", _status(strain_governor="off"), "BROKER ERROR"),
    ("queue", {"inflight_total": "one"}, "BROKER ERROR"),
    ("version", {"version": "1", "git_sha": 5}, "BROKER ERROR"),
    # Kept in a trend or for a rate, each of these would spoil the looks that follow.
    ("recent", [{"duration_s": "slow"}], "BROKER ERROR"),
    ("status", _status(queue_depth=None), "WORKING"),
    ("status", _status(total_requests_served="many"), "WORKING"),
    ("status", _status(gpu={"vram_used_mb": float("nan")}), "WORKING"),
    ("recent", [None], "WORKING"),
])
async def test_an_odd_value_costs_one_look_and_not_the_dashboard(
    route: str, odd: Any, word: str,
) -> None:
    answers: dict[str, Any] = {"status": _status()}

    def answer(request: httpx.Request) -> httpx.Response:
        body = answers.get(request.url.path.rsplit("/", 1)[-1], {})
        return httpx.Response(200, content=json.dumps(body))  # which can write a NaN

    async with _dashboard({}, transport=httpx.MockTransport(answer)) as (app, pilot):
        good = dict(answers)
        answers[route], app._running_code_checked_at = odd, None
        await app.refresh_data()
        await pilot.press("1")  # draws the top line again
        assert word in _top(app)
        if word == "BROKER ERROR":
            assert "Error)" in _top(app) and "STALE" in _top(app) and "60\u00b0C" in _top(app)

        answers, app._running_code_checked_at = good, None
        await app.refresh_data()
        assert "WORKING" in _top(app) and "STALE" not in _top(app)


@pytest.fixture
def fan(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every speed that is written to the card's fan."""
    written: list[str] = []

    def write(speed: str) -> tuple[bool, str]:
        written.append(speed)
        return True, "ok"

    monkeypatch.setattr(dashboard_app, "fan_control_available", lambda: True)
    monkeypatch.setattr(dashboard_app, "set_fan_speed", write)
    return written


_ODD = [{"gpu": None}, {"gpu": {"temperature_c": "91"}}, {"loaded_models": [None]}]


@pytest.mark.parametrize("odd", _ODD)
async def test_the_fan_curve_gets_the_answer_of_this_moment_however_odd(
    odd: dict[str, Any], fan: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Going by the last good answer, it would miss a card that heats up meanwhile.

    An answer without a figure for the heat is for the curve to judge: it gives the fan
    back to the card.
    """
    status = _status(gpu={"temperature_c": 45})
    seen: list[Any] = []
    async with _dashboard(status) as (app, _pilot):
        app._auto_fan_enabled = True
        monkeypatch.setattr(app, "_why_no_fan_curve", lambda gpu: None)
        monkeypatch.setattr(app, "_check_auto_fan", lambda data, unfit="": seen.append(data))
        await app.refresh_data()
        status.update({"gpu": {"temperature_c": 91}, **odd})
        await app.refresh_data()
        assert "BROKER ERROR" in _top(app)
    assert seen[0]["gpu"]["temperature_c"] == 45
    assert seen[1]["gpu"] == status["gpu"]


async def test_the_fan_stays_with_the_card_until_an_answer_could_be_read(fan: list[str]) -> None:
    """Nothing is known of the card's heat yet, and its own curve knows it."""
    async with _dashboard(_status(gpu=None)) as (app, _pilot):
        app._auto_fan_enabled = True
        app._collector.read_cpu_temp = lambda: 95.0  # type: ignore[method-assign]
        await app.refresh_data()
        assert "BROKER ERROR" in _top(app) and fan == []


@pytest.mark.parametrize("route", ["health", "queue", "vram", "counters", "thrashing", "recent"])
@pytest.mark.parametrize("odd", [None, [1], "x", 5])
async def test_a_side_answer_of_another_kind_is_an_empty_one(route: str, odd: Any) -> None:
    async with _dashboard(_status(), **{route: odd}) as (app, _pilot):
        assert "WORKING" in _top(app)


@pytest.mark.parametrize("limit", ["450", True, None])
async def test_an_odd_limit_is_no_limit(limit: Any) -> None:
    async with _dashboard(_status(max_power_watts=limit)) as (app, _pilot):
        assert "WORKING" in _top(app)
        assert "W" not in app.query_one("#safety-bar").render().plain.splitlines()[0]


@pytest.mark.parametrize("size", SIZES)
async def test_without_a_broker_no_box_speaks_of_now(size: tuple[int, int]) -> None:
    up = True

    def answer(request: httpx.Request) -> httpx.Response:
        if not up:
            raise httpx.ConnectError("[Errno 111] Connection refused")
        status = _status(brake_state="closed", brake_holding=False, strain_governor={"level": 0})
        return httpx.Response(200, json=status if request.url.path.endswith("/status") else {})

    async with _dashboard({}, size, transport=httpx.MockTransport(answer)) as (app, pilot):
        assert "holds nothing back" in _box(app, "protection", "Swap brake")
        assert _box(app, "gpu", "Safety") == "OK"
        up = False
        await app.refresh_data()
        await pilot.pause()
        assert "NO BROKER" in _top(app)
        assert "(no data)" in str(list(app.query_one("#protection").content.columns[0].cells))
        assert _box(app, "gpu", "Safety") == "no data"


# ── the figures stay on the screen ──────────────────────────────────────

_LONG = [
    "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:Q4_K_M",
    "hf.co/bartowski/Mistral-Nemo-Instruct-2407-GGUF:Q5_K_M",
    "hf.co/unsloth/gemma-3-27b-it-qat-GGUF:Q4_K_M",
]


async def test_long_model_names_leave_the_figures_on_the_screen() -> None:
    status = _status(queue_depth=3, brake_state="open", brake_holding=True,
                     brake_hold_remaining_s=43.0, stall_duration_seconds=80.0)
    queue = {"stall_reason": "non_resident_models", "stall_detail": f"models={_LONG}"}
    async with _dashboard(status, (80, 24), queue=queue) as (app, _pilot):
        shown = _screen(app)
        assert "Queue: 3" in shown and "3 requests wait, 1m20s" in shown
        assert "Instruct-GGUF:Q4_K_M" in _top(app) and "and 1 more" in _top(app)


async def test_a_long_reason_leaves_the_figures_on_the_screen() -> None:
    reason = "draining: no reason given; The GPU can't be read: " + "word " * 40
    status = _status(state="draining", queue_depth=7)
    bad = {"healthy": False, "reason": reason}
    async with _dashboard(status, (80, 24), health=bad) as (app, _pilot):
        assert "Queue: 7" in _screen(app) and _top(app).splitlines()[2].endswith("…")


# ── the top line, over a real broker ────────────────────────────────────


@pytest.fixture
def real(broker: dict[str, Any]) -> Iterator[dict[str, Any]]:
    broker["config"].gpu.max_temperature_c, broker["config"].gpu.max_power_watts = 82, 450.0
    yield broker


@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
@pytest.mark.parametrize(("change", "words"), [
    ({"temperature_c": 95}, ["95\u00b0C", "82\u00b0C"]),
    ({"power_draw_watts": 460.0}, ["460", "450"]),
])
async def test_a_card_over_its_limits_stops_the_top_line(
    factory: Any, change: dict[str, Any], words: list[str], real: dict[str, Any],
    clock: list[float], readings: list[Any],
) -> None:
    """Every word on the screen comes from the broker's own routes here."""
    readings[:] = [FINE.model_copy(update=change)]
    transport = httpx.ASGITransport(app=factory(real["config"]))
    async with _dashboard({}, (120, 35), transport=transport) as (app, _pilot):
        top, safety = _top(app), str(list(app.query_one("#gpu").content.columns[1].cells)[2])
    assert "STOPPED" in top and all(word in top for word in words), top
    assert safety.startswith("UNSAFE: ") and all(word in safety for word in words), safety


@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
async def test_a_lost_card_stops_the_top_line(
    factory: Any, real: dict[str, Any], clock: list[float], readings: list[Any],
) -> None:
    await _lose_the_card(clock, readings)
    transport = httpx.ASGITransport(app=factory(real["config"]))
    async with _dashboard({}, (120, 35), transport=transport) as (app, _pilot):
        top = _top(app)
    assert "STOPPED" in top and "can't be read" in top and "running" not in top, top


async def test_control_a_healthy_broker_works(
    real: dict[str, Any], clock: list[float], readings: list[Any],
) -> None:
    transport = httpx.ASGITransport(app=server.create_app(real["config"]))
    async with _dashboard({}, (120, 35), transport=transport) as (app, _pilot):
        protection = [str(c) for c in app.query_one("#protection").content.columns[1].cells]
        assert "STOPPED" not in _top(app) and "NO BROKER" not in _top(app)
        assert "450W" in app.query_one("#safety-bar").render().plain
    assert not any("not reported" in cell for cell in protection), protection


# ── what holds a model load, asked of the real scheduler and its brake ───


async def _look(real: dict[str, Any]) -> tuple[str, str]:
    """The top line, and what the box says about the swap brake."""
    transport = httpx.ASGITransport(app=server.create_app(real["config"]))
    async with _dashboard({}, (120, 35), transport=transport) as (app, _pilot):
        return _top(app), _box(app, "protection", "Swap brake")


def _three_wait_for(model: str, real: dict[str, Any]) -> list[Any]:
    requests = [make_request(model=model) for _ in range(3)]
    for request in requests:
        real["scheduler"].queue.enqueue(request)
    return requests


@pytest.mark.parametrize("cause", ["spacing", "tokens", "both"])
async def test_the_brake_is_named_when_it_holds_a_load(
    cause: str, real: dict[str, Any], clock: list[float], readings: list[Any],
) -> None:
    """In both of its everyday holds the brake calls its own state "closed"."""
    limits, brake = real["config"].scheduler.swap_brake, real["scheduler"].swap_brake
    limits.min_spacing_seconds = 0.0 if cause == "tokens" else 8.0
    limits.bucket_capacity = 100.0 if cause == "spacing" else 1.0
    now = time.monotonic()
    brake._clock = lambda: now
    brake.record_load("x")
    _three_wait_for("wanted:7b", real)
    await real["scheduler"]._process_tick()
    assert brake.snapshot()["state"] == "closed" and real["sent"] == []
    top, box = await _look(real)
    left = "8s" if cause == "spacing" else "12s"
    assert f"the swap brake holds model loads for another {left}: wanted:7b; 3 requests" in top
    assert f"holds model loads for another {left}" in box


async def test_the_brake_is_named_while_the_scheduler_tells_of_its_own_pause(
    real: dict[str, Any], clock: list[float], readings: list[Any],
) -> None:
    """After some quick swaps the scheduler gives its own pause as the reason. That one
    keeps nothing from loading, and it ends sooner than the brake's hold."""
    sched, now = real["scheduler"], time.monotonic()
    real["config"].scheduler.swap_brake.min_spacing_seconds = 8.0
    sched.swap_brake._clock = lambda: now
    sched.swap_brake.record_load("x")
    sched._swap_timestamps.extend([now] * 5)
    sched._last_swap_time = now
    _three_wait_for("wanted:7b", real)
    await sched._process_tick()
    assert sched.stall_reason == "swap_cooldown" and real["sent"] == []
    transport = httpx.ASGITransport(app=server.create_app(real["config"]))
    async with _dashboard({}, (120, 35), transport=transport) as (app, _pilot):
        words = "the swap brake holds model loads for another 8s"
        assert f"{words}; 3 requests wait" in _top(app)
        assert _box(app, "queue", "Waiting") == words
        assert "holds model loads for another 8s" in _box(app, "protection", "Swap brake")


async def test_the_brake_is_named_when_it_refuses_one_model(
    real: dict[str, Any], clock: list[float], readings: list[Any],
) -> None:
    """The model would need the place of one that a program pinned."""
    real["config"].models["wanted:7b"].vram_gb = 25.0
    server._vram_tracker._pinned = {"resident:7b"}  # type: ignore[union-attr]
    _three_wait_for("wanted:7b", real)
    for _ in range(2):
        await real["scheduler"]._process_tick()
    top, box = await _look(real)
    assert "the swap brake refuses to load wanted:7b for now; 3 requests wait" in top
    assert "refuses to load wanted:7b for now" in box


async def test_a_model_that_answers_is_not_called_one_that_cannot_load(
    real: dict[str, Any], clock: list[float], readings: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler waits until the first answer after a load is written. What held the
    load back before that is over."""
    async def free() -> float:
        return 30.0

    monkeypatch.setattr("bastion.vram.get_vram_free_gb", free)
    sched = real["scheduler"]
    sched._dispatch = server._dispatch_request
    limits = real["config"].scheduler.swap_brake
    limits.min_spacing_seconds = 8.0
    sched.swap_brake.record_load("x")
    first, granted, done = _three_wait_for("wanted:7b", real)[0], asyncio.Event(), asyncio.Event()
    for name, value in (("_pending_grants", {first.id: granted}), ("_inflight_models", {}),
                        ("_pending_completions", {first.id: done}), ("_inflight_lock", None)):
        monkeypatch.setattr(server, name, value)
    await sched._process_tick()
    assert "WAITING" in (await _look(real))[0]

    limits.min_spacing_seconds = 0.0
    swap = asyncio.create_task(sched._process_tick())
    await asyncio.wait_for(granted.wait(), timeout=5)
    loading, _ = await _look(real)
    server._vram_tracker.get_loaded_models.return_value = (  # type: ignore[union-attr]
        loaded_models("resident:7b", "wanted:7b")
    )
    answering, _ = await _look(real)
    done.set()
    await swap
    assert "WORKING" in loading and "loading wanted:7b; 2 more wait" in loading
    assert "WORKING" in answering and "wanted:7b is answering; 2 more wait" in answering


# ── the protection box ──────────────────────────────────────────────────


def _protection(**status: Any) -> dict[str, str]:
    table = ProtectionPanel().render_data(
        {"brake_state": "closed", "brake_holding": False, **status},
    )
    return {
        str(key): str(value) for key, value in zip(
            table.columns[0].cells, table.columns[1].cells, strict=True,
        )
    }


@pytest.mark.parametrize(("status", "words"), [
    ({}, "holds nothing back"),
    ({"windowed_rate_per_min": 2.0}, "last minute: 2 loads/unloads"),
    ({"brake_holding": True, "brake_hold_remaining_s": 7.9}, "holds model loads for another 8s"),
    ({"brake_holding": True, "brake_hold_remaining_s": 0.2}, "holds model loads for another 1s"),
    ({"brake_state": "half_open", "brake_holding": True, "brake_hold_remaining_s": 0.0},
     "holds model loads until its trial load has settled"),
    ({"brake_state": "open", "brake_holding": True}, "holds model loads"),
    ({"brake_state": "half_open"}, "one model load as a trial"),
    # The state stays "throttled" until the next load is asked for.
    ({"brake_state": "throttled"}, "holds nothing back"),
    ({"brake_latched_models": ["a", "b", "c"]}, "refuses to load a, b and 1 more for now"),
    # In each of these the brake's state is still "closed".
    ({"force_release_active": True, "force_release_remaining_s": 90.0}, "is OFF for another 1m30s"),
    ({"force_engage_active": True}, "holds every model load"),
    ({"brake_enabled": False}, "switched off"),
])
def test_the_swap_brake_in_words(status: dict[str, Any], words: str) -> None:
    assert words in _protection(**status)["Swap brake"]


@pytest.mark.parametrize(("status", "words"), [
    ({"brake_state": "closed"}, "state: closed"),
    ({"brake_state": "throttled"}, "spaces model loads out"),
    ({"brake_state": "open", "cooloff_remaining_s": 43.4}, "holds model loads for another 43s"),
    ({"brake_state": "open", "cooloff_remaining_s": 0.0}, "one model load as a trial"),
    ({"brake_state": None}, "not reported"),
])
def test_an_older_broker_sends_only_the_brakes_state(status: dict[str, Any], words: str) -> None:
    """"closed" does not say there whether the brake holds anything, so nothing is green."""
    told, style = brake_text(status)
    assert words in told and "green" not in style


@pytest.mark.parametrize(("governor", "words"), [
    ({"enabled": True, "level_name": "normal"}, "adds no rests"),
    ({"enabled": True, "level_name": "pace", "sustained_busy_seconds": 312.0},
     "short rests after 5m12s of work"),
    ({"enabled": True, "level_name": "cooldown", "cooling_for_seconds": 4.2},
     "a longer rest, 4s left"),
    ({"enabled": False}, "switched off"),
    (None, "not reported"),
])
def test_the_strain_governor_in_words(governor: Any, words: str) -> None:
    assert words in _protection(strain_governor=governor)["Strain"]


@pytest.mark.parametrize(("pins", "size", "words"), [
    ([], 0.0, "none"),
    (["a:1b"], 5.4, "a:1b (5.4GB)"),
    (["a", "b", "c", "d", "e"], 0.0, "a, b, c and 2 more"),
    (None, None, "not reported"),
])
def test_the_pinned_models(pins: Any, size: Any, words: str) -> None:
    assert _protection(pinned_models=pins, pinned_vram_gb=size)["Pinned"] == words


@pytest.mark.parametrize("size", SIZES)
async def test_the_protection_box_is_on_screen_without_scrolling(size: tuple[int, int]) -> None:
    async with _dashboard(_status(brake_state="closed"), size) as (app, _pilot):
        box = app.query_one("#protection").region
        assert 0 < box.bottom <= size[1]


# ── four small untruths ─────────────────────────────────────────────────


def _models(current: str | None, *names: str, **status: Any) -> str:
    table = ModelsPanel().render_data({
        "current_model": current, "loaded_models": [{"name": name} for name in names], **status,
    })
    return "\n".join(str(cell) for cell in table.columns[0].cells)


def test_the_star_marks_the_exact_model() -> None:
    shown = _models("qwen3:14b", "qwen3:8b", "qwen3:14b")
    assert "* qwen3:14b" in shown and "  qwen3:8b" in shown and "* qwen3:8b" not in shown


def test_the_star_knows_every_spelling_of_the_model() -> None:
    assert "* nomic:latest" in _models("Nomic", "nomic:latest")


def test_active_ends_with_the_model() -> None:
    """The scheduler still names its last model after Ollama has let it go."""
    assert "Active: a:1b" in _models("a:1b", "a:1b")
    assert "Active" not in _models("a:1b") and "(none)" in _models("a:1b")


def test_no_answer_from_ollama_is_not_no_model() -> None:
    shown = _models("a:1b", vram_state="unknown")
    assert "not answering" in shown and "(none)" not in shown


def test_the_audit_list_shows_local_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Etc/GMT-5")  # five hours ahead of UTC
    time.tzset()
    try:
        event = {"timestamp": "2026-12-23T22:30:02.123+00:00", "event": "swap", "details": {}}
        table = AuditStreamPanel().render_data([event, {**event, "timestamp": 17}])
        assert list(table.columns[0].cells) == ["03:30:02", "17"]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_an_upload_is_no_warning() -> None:
    down, up, _total = NetworkPanel().render_data({}).columns[1].cells
    assert str(down) == str(up)
