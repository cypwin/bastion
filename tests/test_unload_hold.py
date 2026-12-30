"""An unload by hand holds the model off the card, says so, and a preload by hand lifts it."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import bastion.gpu as gpu_mod
import bastion.server as server_mod
from bastion.models import BrokerConfig, GPUReading, GPUStatus
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMTracker
from tests.live_run_b import QUICK_SCHEDULER, LiveBroker, wait_until


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[LiveBroker]:
    live = LiveBroker(monkeypatch, tmp_path)
    yield live
    live.close()


def _loaded(broker: LiveBroker, model: str = "a:1b") -> None:
    assert broker.post("/api/generate", broker.generate(model, "before"))[0] == 200
    assert model in broker.ollama.resident


def test_a_model_unloaded_by_hand_is_refused_with_the_true_reason(broker: LiveBroker) -> None:
    _loaded(broker)
    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 200

    status, answer, headers = broker.ask(
        "POST", "/api/generate", broker.generate("a:1b", "too soon"),
    )
    assert (status, answer["reason_code"]) == (503, "swap_brake_shed")
    assert "unloaded by an operator, held for" in answer["error"]
    assert "/broker/preload" in answer["error"]
    assert "VRAM" not in answer["error"]
    assert 100 < int(headers["retry-after"]) <= 121

    status, answer = broker.post("/v1/completions", broker.generate("a:1b", "too soon"))
    assert "unloaded by an operator" in answer["error"]["message"]


def test_a_preload_by_hand_lifts_the_hold(broker: LiveBroker) -> None:
    _loaded(broker)
    broker.post("/broker/unload", {"model": "a:1b"})
    assert broker.post("/broker/preload", {"model": "a:1b"}) == (
        200, {"status": "loaded", "model": "a:1b"},
    )
    assert broker.post("/api/generate", broker.generate("a:1b", "at once"))[0] == 200


def test_unloading_a_model_that_is_not_loaded_holds_nothing(broker: LiveBroker) -> None:
    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 200
    assert broker.status()["windowed_rate_per_min"] == 0, "nothing was swapped"
    assert broker.post("/api/generate", broker.generate("a:1b", "at once"))[0] == 200


def test_a_preload_does_not_lift_a_hold_for_want_of_room() -> None:
    config = BrokerConfig()
    scheduler = Scheduler(config, AffinityQueue(config.scheduler), VRAMTracker(config), AsyncMock())
    scheduler._hold("a:1b", "was unloaded by an operator", by_hand=True)
    scheduler._hold("a:1b", "does not fit beside 'b:1b'")  # found since then
    scheduler.lift_hold("A:1b")
    assert scheduler.swap_brake.is_latched("a:1b")
    assert scheduler.why_kept_out("a:1b") == "does not fit beside 'b:1b'"

    scheduler._hold("a:1b", "was unloaded by an operator", by_hand=True)
    assert "held for 120 s" in str(scheduler.why_kept_out("a:1b"))
    scheduler.lift_hold("A:1b")
    assert not scheduler.swap_brake.is_latched("a:1b")
    assert scheduler.why_kept_out("a:1b") is None


def test_preloading_a_loaded_model_is_no_error_and_no_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """There is no room for it a second time, and none is needed."""
    broker = LiveBroker(
        monkeypatch, tmp_path, gpu={"total_vram_gb": 24, "headroom_gb": 6},
        models={"a:1b": {"vram_gb": 12.0}, "b:1b": {"vram_gb": 12.0}},
    )
    try:
        broker.ollama.vram_gb = 12.0
        _loaded(broker)
        swaps = broker.status()["windowed_rate_per_min"]
        assert swaps == 1
        assert broker.post("/broker/preload", {"model": "A:1b"})[0] == 200
        assert broker.status()["windowed_rate_per_min"] == swaps
        assert broker.ollama.names("load") == ["a:1b"]
        assert broker.ollama.names("kept warm") == ["a:1b"], "its idle time starts again"
        assert broker.post("/broker/preload", {"model": "b:1b"})[0] == 409, "a real lack of room"
    finally:
        broker.close()


class _Card(gpu_mod.StubBackend):
    """A card that can be made too hot, or draw too much power."""

    now: dict[str, float] = {"temperature_c": 50, "power_draw_watts": 100.0}

    async def query_status(self, timeout_seconds: float = 5) -> GPUStatus:
        return GPUStatus(
            reading=GPUReading.OK, vram_used_mb=1000, vram_free_mb=23000, vram_total_mb=24000,
            **self.now,
        )


@pytest.mark.parametrize("over", [
    {"temperature_c": 99, "power_draw_watts": 100.0},
    {"temperature_c": 50, "power_draw_watts": 999.0},
], ids=["too hot", "over its power limit"])
def test_a_loaded_model_can_be_kept_warm_on_a_card_that_takes_no_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, over: dict[str, float],
) -> None:
    """Nothing is loaded for it, so no limit of the card stands in the way."""
    card = _Card()
    monkeypatch.setattr(gpu_mod, "_backend", card)
    broker = LiveBroker(monkeypatch, tmp_path, gpu={"total_vram_gb": 24, "max_power_watts": 300})
    try:
        _loaded(broker)
        card.now = over
        assert broker.post("/broker/preload", {"model": "a:1b"}) == (
            200, {"status": "loaded", "model": "a:1b"},
        )
        assert broker.ollama.names("kept warm") == ["a:1b"]
        status, answer = broker.post("/broker/preload", {"model": "b:1b"})
        assert (status, answer["reason_code"]) == (503, "gpu_unsafe")
    finally:
        broker.close()


def test_a_preload_leaves_a_model_with_another_context_size_alone(broker: LiveBroker) -> None:
    """Asked for the usual size, Ollama would load it anew: a swap nobody counts."""
    assert broker.post(
        "/api/generate", broker.generate("a:1b", "long text", num_ctx=32768),
    )[0] == 200
    assert broker.post("/broker/preload", {"model": "a:1b"})[0] == 200
    assert broker.ollama.names("load") == ["a:1b"]
    assert broker.ollama.names("kept warm") == []


@pytest.mark.parametrize("reported", [True, False], ids=["Ollama says the size", "it does not"])
def test_without_a_usual_context_size_a_preload_keeps_the_one_it_finds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reported: bool,
) -> None:
    broker = LiveBroker(monkeypatch, tmp_path, request_overrides={"default_num_ctx": None})
    try:
        assert broker.post(
            "/api/generate", broker.generate("a:1b", "long text", num_ctx=32768),
        )[0] == 200
        broker.ollama.says_num_ctx = reported
        swaps = broker.status()["windowed_rate_per_min"]
        assert broker.post("/broker/preload", {"model": "a:1b"})[0] == 200
        assert broker.ollama.names("load") == ["a:1b"]
        assert broker.ollama.num_ctx["a:1b"] == 32768
        assert broker.ollama.names("kept warm") == (["a:1b"] if reported else [])
        assert broker.status()["windowed_rate_per_min"] == swaps
    finally:
        broker.close()


@pytest.mark.parametrize("always_allowed", [False, True])
def test_preloading_a_loaded_embedding_model_is_no_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, always_allowed: bool,
) -> None:
    """Ollama refuses the request that would keep it warm. The model is there all the same."""
    broker = LiveBroker(monkeypatch, tmp_path, models={
        "d:1b": {"vram_gb": 1.0, "always_allowed": always_allowed},
    })
    try:
        _loaded(broker)
        broker.ollama.only_embeds.add("d:1b")
        status, answer = broker.post("/broker/preload", {"model": "d:1b"})
        assert (status, answer["reason_code"]) == (502, "ollama_refused_load"), "not loaded yet"

        broker.ollama.resident["d:1b"], broker.ollama.num_ctx["d:1b"] = time.monotonic(), 4096
        swaps = broker.status()["windowed_rate_per_min"]
        assert broker.post("/broker/preload", {"model": "d:1b"}) == (
            200, {"status": "loaded", "model": "d:1b"},
        )
        assert broker.status()["windowed_rate_per_min"] == swaps
    finally:
        broker.close()


def test_a_preload_that_waited_looks_again(broker: LiveBroker) -> None:
    """Its model was loaded when it came, and is not any more: a load that counts."""
    _loaded(broker)
    other = broker.later("/api/generate", broker.generate("b:1b", "other", take_s=1.0))
    wait_until(lambda: "b:1b" in broker.ollama.resident)
    preload = broker.later("/broker/preload", {"model": "a:1b"})
    time.sleep(0.4)
    del broker.ollama.resident["a:1b"]  # its idle time is over

    assert other.result()[0] == 200
    assert preload.result()[0] == 200
    assert broker.ollama.names("load") == ["a:1b", "b:1b", "a:1b"]
    assert broker.status()["windowed_rate_per_min"] == 3


@pytest.fixture
def short_hold(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[LiveBroker]:
    """A broker that holds an unloaded model for a second, not for two minutes."""
    brake = {**QUICK_SCHEDULER["swap_brake"], "infeasible_window_seconds": 1.0}
    live = LiveBroker(monkeypatch, tmp_path, scheduler={**QUICK_SCHEDULER, "swap_brake": brake})
    yield live
    live.close()


def test_nothing_starts_on_a_model_that_is_being_unloaded(
    short_hold: LiveBroker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unload takes a moment, and the model still counts as loaded meanwhile."""
    broker = short_hold
    assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    tracker = server_mod._vram_tracker
    assert tracker is not None
    really_unload = tracker.unload_model

    async def slowly(model: str) -> bool:
        await asyncio.sleep(0.6)
        return await really_unload(model)

    monkeypatch.setattr(tracker, "unload_model", slowly)
    unload = broker.later("/broker/unload", {"model": "a:1b"})
    time.sleep(0.2)
    late = broker.later("/api/generate", broker.generate("a:1b", "late", take_s=1.0))

    assert unload.result()[0] == 200
    status, answer = late.result()  # told at once, as if it had come a moment later
    assert status == 503
    assert "unloaded by an operator, held for" in answer["error"]
    assert broker.ollama.names("unload while busy") == []
    assert "late" not in broker.ollama.names("start")

    time.sleep(1.1)
    assert broker.post("/api/generate", broker.generate("a:1b", "later"))[0] == 200
