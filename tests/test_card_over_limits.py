"""A card over its limits refuses the requests that skip the queue (ADR-014).

The scheduler holds its own work while the card is too hot or draws more power than
allowed. ``/v1/messages``, ``/v1/responses`` and ``/api/embeddings`` never meet the
scheduler, and went straight through. Now they are refused at
once. The reason comes out of the latest reading; the proxy starts no query of its own.
"""
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import bastion.health as health
import bastion.server as server
from bastion.modelname import canonical_model_name
from bastion.models import GPUConfig, GPUReading, GPUStatus, SchedulerConfig
from bastion.proxy import OllamaProxy
from tests.test_gpu_unreadable import (  # noqa: F401
    FINE,
    HOT,
    UNKNOWN,
    _ask,
    _config,
    _lose_the_card,
    broker,
    clock,
    readings,
)

LIMITS = GPUConfig(max_temperature_c=82, max_power_watts=450.0)
HUNGRY = FINE.model_copy(update={"power_draw_watts": 460.0})
SKIPS_THE_QUEUE = ["/v1/messages", "/v1/responses", "/api/embeddings"]


# ── 1. What the latest reading says ─────────────────────────────────────


@pytest.mark.parametrize(
    ("reading", "words"),
    [
        (HOT, ("95", "82", "temperature")),
        (HUNGRY, ("460", "450", "power")),
        (HOT.model_copy(update={"power_draw_watts": 460.0}), ("95", "82", "temperature")),
    ],
    ids=["too hot", "over its power limit", "both: heat is named"],
)
def test_the_reason_names_the_figure_and_its_limit(
    reading: GPUStatus, words: tuple[str, ...], clock: list[float],
) -> None:
    health.note_gpu_reading(reading)
    reason = health.gpu_limit_reason(LIMITS) or ""
    assert all(word in reason for word in words), reason


@pytest.mark.parametrize(
    "reading",
    [
        FINE,
        FINE.model_copy(update={"temperature_c": 82, "power_draw_watts": 450.0}),
        FINE.model_copy(update={"temperature_c": None, "power_draw_watts": None}),
        # Nearly full is no reason here: the model asked for may well be the one loaded.
        FINE.model_copy(update={"vram_used_mb": 31900, "vram_free_mb": 100}),
        GPUStatus(reading=GPUReading.UNMONITORED),
    ],
    ids=["fine", "exactly at both limits", "reports neither", "nearly full", "no tooling"],
)
def test_control_a_card_within_its_limits_gives_no_reason(
    reading: GPUStatus, clock: list[float],
) -> None:
    health.note_gpu_reading(reading)
    assert health.gpu_limit_reason(LIMITS) is None


def test_heat_alone_can_be_asked_for(clock: list[float]) -> None:
    """For work that has a queue to wait in: high power is often gone a second later."""
    health.note_gpu_reading(HUNGRY)
    assert health.gpu_limit_reason(LIMITS, heat_only=True) is None
    health.note_gpu_reading(HOT)
    assert health.gpu_limit_reason(LIMITS, heat_only=True) == health.gpu_limit_reason(LIMITS)


def test_nothing_was_read_yet_so_nothing_is_refused(clock: list[float]) -> None:
    assert health.gpu_limit_reason(LIMITS) is None


def test_the_next_cool_reading_ends_it(clock: list[float]) -> None:
    health.note_gpu_reading(HOT)
    health.note_gpu_reading(FINE)
    assert health.gpu_limit_reason(LIMITS) is None


def test_an_old_reading_refuses_nobody(clock: list[float]) -> None:
    """Nobody renews it, so it could hold requests back for ever."""
    health.note_gpu_reading(HOT)
    clock[0] += 75
    assert health.gpu_limit_reason(LIMITS) is not None, "the next reading may take a while"
    clock[0] += 300
    assert health.gpu_limit_reason(LIMITS) is None


def test_a_reading_that_is_renewed_goes_on_counting(clock: list[float]) -> None:
    for _ in range(10):
        health.note_gpu_reading(HOT)
        clock[0] += 60
        assert health.gpu_limit_reason(LIMITS) is not None


def test_a_card_that_hangs_while_it_is_hot_stays_shut(clock: list[float]) -> None:
    """The last reading said hot. The first failed one comes late, the second later still."""
    health.note_gpu_reading(HOT)
    for second in range(1, 90):
        clock[0] += 1
        if second in (15, 30):
            health.note_gpu_reading(UNKNOWN)
        shut = health.gpu_block_reason(LIMITS) or health.gpu_limit_reason(LIMITS)
        assert shut, f"open {second} s after the last reading"


def test_the_watchdogs_reading_teaches_the_real_power_limit_too(clock: list[float]) -> None:
    """After a start on an unreadable card 300 W are assumed. Whoever reads it first ends that."""
    config = _config()
    config.gpu.max_power_watts, config.gpu._assumed = 300.0, {"max_power_watts"}
    server.wire_gpu_gate(config)
    health.note_gpu_reading(
        FINE.model_copy(update={"power_draw_watts": 400.0, "power_limit_watts": 575.0}))
    assert config.gpu.max_power_watts == 575.0
    assert health.gpu_limit_reason(config.gpu) is None


def test_the_retry_time_is_whole_seconds_and_never_zero() -> None:
    waits = [SchedulerConfig(gpu_unsafe_backoff_seconds=s).gpu_unsafe_retry_after
             for s in (0.0, 0.3, 4.2, 5.0)]
    assert waits == [1, 1, 5, 5]


def test_one_failed_reading_does_not_cool_the_card(clock: list[float]) -> None:
    health.note_gpu_reading(HOT)
    clock[0] += 2
    health.note_gpu_reading(UNKNOWN)
    assert health.gpu_limit_reason(LIMITS) is not None


def test_running_blind_is_no_licence_to_run_hot(clock: list[float]) -> None:
    """Both ways to work without readings are about a card that can't be read."""
    health.note_gpu_reading(HOT)
    health.set_blind_override(lambda: True)
    open_mode = LIMITS.model_copy(update={"hardware_gate_fail_mode": "open"})
    assert health.gpu_limit_reason(open_mode) is not None


def test_a_reset_forgets_the_reading(clock: list[float]) -> None:
    health.note_gpu_reading(HOT)
    health.reset_gpu_readings()
    assert health.gpu_limit_reason(LIMITS) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reading", [HOT, HUNGRY, FINE], ids=["hot", "hungry", "fine"])
async def test_the_queue_and_the_routes_beside_it_judge_alike(
    reading: GPUStatus, clock: list[float],
) -> None:
    safe, reason, _ = await health.check_gpu_safe_status(LIMITS, status=reading)
    health.note_gpu_reading(reading)
    beside = health.gpu_limit_reason(LIMITS)
    assert safe is (beside is None)
    assert beside is None or beside == reason


# ── 2. What a client gets ───────────────────────────────────────────────


def _ollama(proxy: Any) -> list[str]:
    """Put a stand-in behind the proxy; returns the paths that reach it."""
    seen: list[str] = []
    proxy._http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: seen.append(req.url.path) or httpx.Response(200, json={"models": []})),
    )
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("reading", [HOT, HUNGRY], ids=["hot", "hungry"])
@pytest.mark.parametrize("path", SKIPS_THE_QUEUE)
async def test_a_request_that_skips_the_queue_is_refused_until_the_card_is_back(
    path: str, reading: GPUStatus, broker: dict[str, Any], clock: list[float],
    readings: list[GPUStatus], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = broker["config"]
    config.scheduler.gpu_unsafe_backoff_seconds = 4.2
    proxy = OllamaProxy(config)
    monkeypatch.setattr(server, "_proxy", proxy)
    server.wire_gpu_gate(config)
    seen = _ollama(proxy)

    readings[:] = [reading]
    await health.query_gpu_status()
    resp = await _ask(server.create_app, config, "POST", path, json={"model": "x"})
    assert resp.status_code == 503
    assert seen == [], "it reached the card"
    assert resp.headers["retry-after"] == "5", "when the scheduler looks again, rounded up"
    body = resp.json()
    if path.startswith("/v1/"):
        code, text = body["error"]["code"], body["error"]["message"]
    else:
        code, text = body["reason_code"], body["error"]
    assert code == "gpu_unsafe"
    assert "exceeds limit" in text
    assert path in text
    assert "queue" in text
    assert "again in 5 s" in text

    readings[:] = [FINE]
    await health.query_gpu_status()
    again = await _ask(server.create_app, config, "POST", path, json={"model": "x"})
    assert again.status_code == 200
    assert seen == [path]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/api/tags"), ("GET", "/api/ps"), ("POST", "/api/show"), ("GET", "/v1/models")],
)
async def test_control_looking_around_still_works_on_a_hot_card(
    method: str, path: str, broker: dict[str, Any], clock: list[float],
    readings: list[GPUStatus],
) -> None:
    seen = _ollama(broker["proxy"])
    readings[:] = [HOT]
    await health.query_gpu_status()
    resp = await _ask(server.create_app, broker["config"], method, path, **(
        {"json": {"model": "x"}} if method == "POST" else {}))
    assert resp.status_code == 200
    assert seen == [path]


@pytest.mark.asyncio
async def test_a_card_that_is_gone_is_named_before_one_that_was_hot(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    readings[:] = [HOT]
    await health.query_gpu_status()
    await _lose_the_card(clock, readings)
    resp = await _ask(
        server.create_app, broker["config"], "POST", "/api/embeddings", json={"model": "x"})
    assert resp.json()["reason_code"] == "gpu_unreadable"


@pytest.mark.asyncio
async def test_a_limit_that_changes_while_the_broker_runs_counts_at_once(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    config, seen = broker["config"], _ollama(broker["proxy"])
    readings[:] = [HOT]
    await health.query_gpu_status()
    config.gpu.max_temperature_c = 99
    resp = await _ask(server.create_app, config, "POST", "/api/embeddings", json={"model": "x"})
    assert (resp.status_code, seen) == (200, ["/api/embeddings"])


@pytest.mark.asyncio
async def test_a_refusal_asks_the_card_nothing(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that retries at once must not start one nvidia-smi per try."""
    readings[:] = [HOT]
    await health.query_gpu_status()
    import bastion.gpu as gpu

    asked: list[int] = []

    async def query_status(timeout_seconds: int = 5) -> GPUStatus:
        asked.append(1)
        return HOT

    monkeypatch.setattr(gpu.get_backend(), "query_status", query_status)
    for _ in range(5):
        resp = await _ask(
            server.create_app, broker["config"], "POST", "/v1/messages", json={"model": "x"})
        assert resp.status_code == 503
    assert asked == []


# ── 3. The status page agrees with the refusal ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
@pytest.mark.parametrize(
    ("reading", "safe"), [(HOT, False), (HUNGRY, False), (FINE, True)],
    ids=["hot", "hungry", "fine"],
)
async def test_the_status_page_says_unsafe_when_the_queue_holds_its_work(
    reading: GPUStatus, safe: bool, factory: Any, broker: dict[str, Any],
    clock: list[float], readings: list[GPUStatus],
) -> None:
    config = broker["config"]
    config.gpu.max_temperature_c, config.gpu.max_power_watts = 82, 450.0
    readings[:] = [reading]
    body = (await _ask(factory, config, "GET", "/broker/status")).json()
    assert body["gpu_is_safe"] is safe
    assert (await health.check_gpu_safe(config.gpu))[0] is safe


# ── 4. The real start-up: nobody hands it a reading ─────────────────────


def test_a_broker_started_for_real_refuses_on_its_own_reading(
    clock: list[float], readings: list[GPUStatus], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path))
    readings[:] = [HOT]
    app = server.create_app(_config())
    with TestClient(app, base_url="http://127.0.0.1:11434") as client:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            answer = client.post("/v1/messages", json={"model": "x"})
            if answer.status_code == 503:
                break
            time.sleep(0.05)
        assert answer.status_code == 503
        assert answer.json()["error"]["code"] == "gpu_unsafe"


# ── 5. What the reviews found ───────────────────────────────────────────


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A preload can go all the way: the room comes from the readings, and Ollama answers."""
    sent: list[str] = []

    async def ollama(_self: Any, request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={})

    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ollama)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("card", ["hot", "gone"])
async def test_sending_a_model_away_runs_none_and_goes_through(
    card: str, broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    """``/api/push`` is no management route in the config, and it never touches the card."""
    seen = _ollama(broker["proxy"])
    if card == "hot":
        readings[:] = [HOT]
        await health.query_gpu_status()
    else:
        await _lose_the_card(clock, readings)
    resp = await _ask(
        server.create_app, broker["config"], "POST", "/api/push", json={"model": "x"})
    assert resp.status_code == 200
    assert seen == ["/api/push"]


@pytest.mark.asyncio
async def test_a_refused_request_is_not_counted_as_one_that_got_through(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = broker["config"]
    _ollama(broker["proxy"])

    async def routes() -> dict[str, Any]:
        body = (await _ask(server.create_app, config, "GET", "/broker/status")).json()
        return dict(body["openai_routes"])

    readings[:] = [HOT]
    await health.query_gpu_status()
    await _ask(server.create_app, config, "POST", "/v1/messages", json={"model": "x"})
    refused = await routes()
    assert (refused["unscheduled_by_path"], refused["warning"]) == ({}, None)
    assert "forwarded" not in caplog.text

    readings[:] = [FINE]
    await health.query_gpu_status()
    await _ask(server.create_app, config, "POST", "/v1/messages", json={"model": "x"})
    assert (await routes())["unscheduled_by_path"] == {"/v1/messages": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(("card", "words"), [("hot", "95"), ("gone", "Unknown Error")])
async def test_the_log_names_a_refusal_and_does_not_repeat_it_per_try(
    card: str, words: str, broker: dict[str, Any], clock: list[float],
    readings: list[GPUStatus], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [50.0]
    monkeypatch.setattr("bastion.proxy._monotonic", lambda: now[0])
    if card == "hot":
        readings[:] = [HOT]
        await health.query_gpu_status()
    else:
        await _lose_the_card(clock, readings)

    async def lines_after(tries: int) -> list[str]:
        caplog.clear()
        for _ in range(tries):
            await _ask(server.create_app, broker["config"], "POST", "/api/embeddings",
                       json={"model": "x"})
        return [r.getMessage() for r in caplog.records if "Refused /api/embeddings" in r.message]

    first = await lines_after(5)
    assert len(first) == 1
    assert words in first[0]
    now[0] += 59
    assert await lines_after(1) == []
    now[0] += 2
    assert len(await lines_after(3)) == 1, "a refusal that lasts is named again, once a minute"


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
@pytest.mark.parametrize("reading", [HOT, HUNGRY], ids=["hot", "hungry"])
@pytest.mark.parametrize("model", ["wanted:7b", "embed"], ids=["a model", "always allowed"])
async def test_a_preload_on_a_card_over_its_limits_says_so(
    model: str, reading: GPUStatus, factory: Any, broker: dict[str, Any],
    clock: list[float], readings: list[GPUStatus], loads: list[str],
) -> None:
    """Heat was "does not fit", which sends people after a smaller model. Power was not
    looked at, and neither was heat for a model that is always allowed."""
    config = broker["config"]
    config.scheduler.gpu_unsafe_backoff_seconds = 4.2
    readings[:] = [reading]
    resp = await _ask(factory, config, "POST", "/broker/preload", json={"model": model})
    assert resp.status_code == 503
    assert resp.json()["reason_code"] == "gpu_unsafe"
    assert "exceeds limit" in resp.json()["error"]
    assert resp.headers["retry-after"] == "5"
    assert loads == []

    readings[:] = [FINE]
    resp = await _ask(factory, config, "POST", "/broker/preload", json={"model": model})
    assert (resp.status_code, loads) == (200, [canonical_model_name(model)]), resp.text


@pytest.mark.asyncio
async def test_a_preload_judges_the_reading_its_own_booking_took(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus], loads: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fine when it asked whether the model fits, hot when it booked the memory."""
    manager = broker["scheduler"].vram_manager
    book = manager.reserve

    async def the_card_warms_up(*args: Any, **kwargs: Any) -> Any:
        readings[:] = [HOT]
        return await book(*args, **kwargs)

    monkeypatch.setattr(manager, "reserve", the_card_warms_up)
    resp = await _ask(
        server.create_app, broker["config"], "POST", "/broker/preload",
        json={"model": "wanted:7b"})
    assert (resp.status_code, loads) == (503, []), resp.text
    assert resp.json()["reason_code"] == "gpu_unsafe"
    assert manager._reservations == {}, "nothing may stay booked"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["resume", "open"])
async def test_running_blind_works_at_once_on_a_card_that_was_lost_while_hot(
    how: str, broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    """The operator chose to go on without readings. The old hot one must not overrule that."""
    config, seen = broker["config"], _ollama(broker["proxy"])
    readings[:] = [HOT]
    await health.query_gpu_status()
    await _lose_the_card(clock, readings)
    if how == "resume":
        assert (await _ask(server.create_app, config, "POST", "/broker/resume")).status_code == 200
    else:
        config.gpu.hardware_gate_fail_mode = "open"
    resp = await _ask(server.create_app, config, "POST", "/api/embeddings", json={"model": "x"})
    assert (resp.status_code, seen) == (200, ["/api/embeddings"]), resp.text


@pytest.mark.asyncio
async def test_a_preload_that_waited_for_another_load_looks_at_the_card_again(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus], loads: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sched = broker["scheduler"]
    given_back: list[int] = []
    monkeypatch.setattr(sched.swap_brake, "abort_probe", lambda: given_back.append(1))
    async with sched.load_serializer:
        waiting = asyncio.create_task(_ask(
            server.create_app, broker["config"], "POST", "/broker/preload",
            json={"model": "wanted:7b"}))
        for _ in range(50):
            await asyncio.sleep(0)
        assert not waiting.done(), "it must be waiting for its turn here"
        readings[:] = [HOT]
        await health.query_gpu_status()
    resp = await asyncio.wait_for(waiting, 5)
    assert (resp.status_code, resp.json()["reason_code"]) == (503, "gpu_unsafe")
    assert loads == []
    assert sched.vram_manager is not None
    assert sched.vram_manager._reservations == {}, "nothing may stay booked"
    assert given_back, "a trial load the brake granted has to go back, or every swap stalls"
