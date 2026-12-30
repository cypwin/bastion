"""Two spellings of one model are one model to the broker, as they are to Ollama.

``registry_lookup`` folded only ``:latest``, so ``registry.ollama.ai/library/x``
got another ``num_ctx`` than ``x`` and Ollama reloaded the model. The scheduler
folded nothing at all: a request for ``nuextract`` with ``nuextract:latest``
loaded was a model swap, every time.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

import bastion.server as server
from bastion.a2a import A2AHandler
from bastion.modelname import canonical_model_name, model_key
from bastion.models import (
    BrokerConfig,
    GPUConfig,
    LoadedModel,
    ModelInfo,
    PriorityTier,
    Reservation,
    SchedulerConfig,
    SwapBrakeConfig,
)
from bastion.proxy import OllamaProxy
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMManager, VRAMTracker, default_num_ctx, registry_lookup
from tests.conftest import make_request

GB = 1024 ** 3


@pytest.mark.parametrize(
    ("spelling", "canonical"),
    [
        ("qwen3:14b", "qwen3:14b"),
        ("qwen3", "qwen3:latest"),
        ("qwen3:latest", "qwen3:latest"),
        ("library/qwen3:14b", "qwen3:14b"),
        ("registry.ollama.ai/library/qwen3:14b", "qwen3:14b"),
        ("https://registry.ollama.ai/library/qwen3:14b", "qwen3:14b"),
        ("Registry.Ollama.AI/Library/qwen3", "qwen3:latest"),
        ("registry.ollama.ai/someone/qwen3:14b", "someone/qwen3:14b"),
        ("someone/qwen3", "someone/qwen3:latest"),
        ("vuongnguyen2212/CodeRankEmbed:latest", "vuongnguyen2212/CodeRankEmbed:latest"),
        ("hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M", "hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M"),
        ("localhost:5000/team/m", "localhost:5000/team/m:latest"),
        # A host that is not the default keeps its own "library".
        ("example.com/library/m:1", "example.com/library/m:1"),
        # Not names Ollama would take: left alone.
        ("", ""), ("a/b/c/d", "a/b/c/d"), ("/qwen3", "/qwen3"), (":14b", ":14b"),
        ("qwen3@sha256:abc", "qwen3@sha256:abc"), ("ftp://x/y/z", "ftp://x/y/z"),
    ],
)
def test_canonical_spelling(spelling: str, canonical: str) -> None:
    assert canonical_model_name(spelling) == canonical
    assert canonical_model_name(canonical) == canonical


def test_key_ignores_case_and_keeps_different_models_apart() -> None:
    assert model_key("Qwen3:14B") == model_key("registry.ollama.ai/library/qwen3:14b")
    names = ["qwen3:14b", "qwen3:8b", "someone/qwen3:14b", "hf.co/library/qwen3:14b", "qwen3"]
    assert len({model_key(n) for n in names}) == len(names)


SPELLINGS = ["qwen3:14b", "registry.ollama.ai/library/qwen3:14b", "library/qwen3:14b", "Qwen3:14B"]


@pytest.mark.parametrize("name", SPELLINGS)
def test_every_spelling_gets_the_registry_entry(name: str) -> None:
    config = BrokerConfig(models={"qwen3:14b": ModelInfo(vram_gb=9.0, default_num_ctx=8192)})
    assert registry_lookup(config.models, name) is config.models["qwen3:14b"]
    assert default_num_ctx(config, name) == 8192


def test_an_exact_entry_still_wins() -> None:
    exact, folded = ModelInfo(vram_gb=1.0), ModelInfo(vram_gb=2.0)
    models = {"m": folded, "m:latest": exact}
    assert registry_lookup(models, "m:latest") is exact
    assert registry_lookup(models, "m") is folded


def _tracker(config: BrokerConfig, *resident: str) -> VRAMTracker:
    tracker = VRAMTracker(config)
    tracker.get_loaded_models = AsyncMock(return_value=[  # type: ignore[method-assign]
        LoadedModel(name=n, size_bytes=2 * GB, vram_gb=2.0, details={}) for n in resident
    ])
    tracker.unload_model = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return tracker


@pytest.fixture
def config() -> BrokerConfig:
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=4.0),
        scheduler=SchedulerConfig(
            cooldown_seconds=0.0,
            swap_brake=SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=1_000_000.0),
        ),
        models={"nuextract": ModelInfo(vram_gb=2.0), "qwen3:14b": ModelInfo(vram_gb=2.0)},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "resident"),
    [
        ("nuextract", "nuextract:latest"),
        ("registry.ollama.ai/library/qwen3:14b", "qwen3:14b"),
        ("qwen3:14b", "qwen3:14b"),
    ],
)
async def test_a_loaded_model_is_not_swapped_in_again(
    asked: str, resident: str, config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker = _tracker(config, resident)
    sent: list[tuple[str, bool]] = []

    async def dispatch(request: Any, needs_swap: bool = True) -> None:
        sent.append((request.model, needs_swap))

    manager = VRAMManager.for_config(tracker)
    sched = Scheduler(
        config, AffinityQueue(config.scheduler), tracker, dispatch, vram_manager=manager,
    )
    sched._running = True
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_queue", sched.queue)
    request = make_request(model=asked)
    body = request.body
    await server._enqueue_request(request)
    await sched._process_tick()
    assert sent == [(resident, False)]
    assert sched.total_swaps == 0
    assert request.body == body, "Ollama must get the client's own spelling"


@pytest.mark.asyncio
async def test_a_loaded_model_admits_under_any_spelling(config: BrokerConfig) -> None:
    tracker = _tracker(config, "nuextract:latest")
    assert await tracker.can_load_model("nuextract") == (True, "Model already loaded")


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["nuextract", "registry.ollama.ai/library/nuextract"])
async def test_an_unload_waits_for_the_model_it_named(asked: str, config: BrokerConfig) -> None:
    """It checked for the asked spelling, saw no such name loaded, and answered
    "unloaded" with the model still on the card."""
    config.ollama.unload_timeout_seconds = 0.3
    tracker = VRAMTracker(config)
    still_there = [LoadedModel(name="nuextract:latest", size_bytes=1, vram_gb=1.0, details={})]
    tracker.get_loaded_models = AsyncMock(return_value=still_there)  # type: ignore[method-assign]
    tracker._http = AsyncMock(post=AsyncMock(return_value=MagicMock()))
    assert await tracker.unload_model(asked) is False
    tracker.get_loaded_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    assert await tracker.unload_model(asked) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked", ["nuextract", "library/nuextract", "nuextract:latest", "NuExtract"],
)
async def test_a_lease_holds_whatever_spelling_took_it(asked: str, config: BrokerConfig) -> None:
    """The scheduler asks about the name /api/ps reports before it evicts."""
    handler = A2AHandler(
        config=config, enqueue_fn=AsyncMock(), vram_tracker=None, scheduler=None,
    )
    assert handler.has_active_reservation("nuextract:latest") is False
    handler.create_lease(asked)
    assert handler.has_active_reservation("nuextract:latest") is True
    assert handler.has_active_reservation("qwen3:14b") is False
    assert handler.try_create_lease("nuextract:latest") is None


@pytest.mark.asyncio
async def test_in_flight_work_counts_under_one_name(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_queue", AffinityQueue(config.scheduler))
    sched = Scheduler(config, server._queue, _tracker(config), AsyncMock())
    monkeypatch.setattr(server, "_scheduler", sched)
    for asked in ("nuextract", "nuextract:latest", "library/nuextract"):
        await server._enqueue_request(make_request(model=asked))
    assert server._queue.queue_depth_by_model() == {"nuextract:latest": 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["nuextract", "library/nuextract", "NuExtract"])
async def test_a_reservation_holds_whatever_spelling_took_it(
    asked: str, config: BrokerConfig,
) -> None:
    handler = A2AHandler(
        config=config, enqueue_fn=AsyncMock(), vram_tracker=None, scheduler=None,
    )
    handler._reservations["r"] = Reservation(
        model=asked, remaining_requests=2, expires_at=time.time() + 60,
        priority=PriorityTier.INTERACTIVE,
    )
    assert handler.has_active_reservation("nuextract:latest") is True
    assert handler.has_active_reservation("qwen3:14b") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["nuextract", "library/nuextract", "NuExtract"])
async def test_a_model_in_use_is_not_unloaded_under_another_name(
    asked: str, config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ollama takes any of these for the model it reports as nuextract:latest."""
    monkeypatch.setattr(server, "_inflight_models", {"NuExtract:latest": 1})
    tracker = _tracker(config, "nuextract:latest")
    sched = Scheduler(
        config, AffinityQueue(config.scheduler), tracker, AsyncMock(),
        has_inflight_fn=server.has_inflight,
    )
    assert (await sched.unload_model_admin(asked))[0] == "inflight"
    assert await sched._unload_model("nuextract:latest") is False
    tracker.unload_model.assert_not_called()  # type: ignore[attr-defined]

    monkeypatch.setattr(server, "_inflight_models", {})
    sched._reservation_check_fn = lambda model: model.lower() == "nuextract:latest"
    assert (await sched.unload_model_admin(asked))[0] == "reserved"
    tracker.unload_model.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_residency_ignores_capitals(config: BrokerConfig) -> None:
    tracker = _tracker(config, "nuextract:latest")
    assert await tracker.residency_cache.is_model_resident("NuExtract") is True
    tracker._disk_size_gb = {"nuextract:latest": 4.0}
    assert tracker._disk_size_lookup("NuExtract") == 4.0


@pytest.mark.asyncio
async def test_a_preload_reaches_the_ledger_under_the_name_ollama_uses(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker = _tracker(config)
    asked_about = AsyncMock(return_value=(False, "no"))
    tracker.can_load_model = asked_about  # type: ignore[method-assign]
    sched = Scheduler(config, AffinityQueue(config.scheduler), tracker, AsyncMock())
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_vram_tracker", tracker)
    monkeypatch.setattr(server, "_vram_manager", None)
    transport = httpx.ASGITransport(app=server.create_app(config))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:11434") as client:
        await client.post("/broker/preload", json={"model": "library/nuextract"})
    asked_about.assert_awaited_with("nuextract:latest")


def test_a_latched_model_is_refused_under_any_spelling(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sched = Scheduler(config, AffinityQueue(config.scheduler), _tracker(config), AsyncMock())
    monkeypatch.setattr(server, "_scheduler", sched)
    sched.swap_brake.note_infeasible("wanted:latest")
    for asked in ("wanted", "wanted:latest", "library/wanted"):
        assert server._swap_brake_latch_retry_after(asked) is not None, asked
    assert server._swap_brake_latch_retry_after("other") is None


def test_a_latched_model_is_refused_whatever_the_capitals(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its requests join the latched model's line, so they must get its answer too."""
    sched = Scheduler(config, AffinityQueue(config.scheduler), _tracker(config), AsyncMock())
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_queue", sched.queue)
    sched.swap_brake.note_infeasible("wanted:8b")
    assert server._swap_brake_latch_retry_after("Wanted:8B") is not None
    assert server._spelling_in_use("Wanted:8B") == "wanted:8b"
    assert server._swap_brake_latch_retry_after("Wanted:7B") is None


def test_an_unload_typed_with_other_capitals_holds(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker still remembers the model as loaded for about a second after."""
    tracker = _tracker(config, "nuextract:latest")
    sched = Scheduler(config, AffinityQueue(config.scheduler), tracker, AsyncMock())
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_queue", sched.queue)
    monkeypatch.setattr(
        tracker.residency_cache, "last_seen", lambda: ["nuextract:latest", "other:7b"],
    )
    brake = sched.swap_brake
    brake.clear_on_residency_delta({"nuextract:latest", "other:7b"})
    brake.note_infeasible("NuExtract:latest")  # what an operator's unload does
    asks = ("nuextract", "nuextract:latest", "NuExtract:latest", "library/NUEXTRACT")
    for asked in asks:
        assert server._swap_brake_latch_retry_after(asked) is not None, asked
        assert brake.peek(asked).action == brake.acquire(asked).action == "shed", asked

    assert brake.peek("nuextract").retry_after_s == pytest.approx(
        brake.peek("NuExtract:latest").retry_after_s, abs=0.5,
    )
    assert brake.peek("nuextract").retry_after_s > 1

    brake.clear_on_residency_delta({"Other:7B"})  # the unload's own effect, spelled anew
    for asked in asks:
        assert brake.is_latched(asked), asked
    assert brake.latched_models() == ["NuExtract:latest"], "named as it was typed"

    brake.clear_on_residency_delta({"other:7b", "third:7b"})  # a real change
    assert not any(brake.is_latched(asked) for asked in asks)
    assert brake.latched_models() == []


@pytest.mark.asyncio
async def test_an_agent_can_preload_under_any_spelling(config: BrokerConfig) -> None:
    """The registry says 'nuextract'; the agent copied 'nuextract:latest' from /api/ps."""
    handler = A2AHandler(
        config=config, enqueue_fn=AsyncMock(side_effect=RuntimeError("stop here")),
        vram_tracker=None, scheduler=None,
    )
    task = await handler.create_task({
        "skill_id": "preload", "params": {"model": "nuextract:latest", "num_requests": 1},
    })
    for _ in range(50):
        await asyncio.sleep(0.01)
        record = handler._store.get(task["id"])
        if record is not None and record.error:
            break
    assert record is not None and record.error
    assert "Unknown model" not in record.error


@pytest.mark.asyncio
async def test_the_current_model_is_not_called_evictable(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The config key has no tag, and the scheduler's name for it always has one."""
    tracker = _tracker(config, "nuextract:latest", "qwen3:14b")
    tracker.installed_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    sched = Scheduler(config, AffinityQueue(config.scheduler), tracker, AsyncMock())
    sched._current_model = "nuextract:latest"
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_vram_tracker", tracker)
    catalog = await server._broker_catalog_payload(config)
    assert {m.name: m.is_evictable for m in catalog.models} == {
        "nuextract": False, "qwen3:14b": True,
    }


@pytest.mark.asyncio
async def test_two_spellings_are_not_a_swap_and_carry_one_label(config: BrokerConfig) -> None:
    """An agent that mixes them must not be told it thrashes, and a graph that
    joins queue wait with duration by model must find both."""
    proxy = OllamaProxy(config)
    bodies: list[str] = []

    def ollama(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"response": "ok", "done": True})

    proxy._http = httpx.AsyncClient(transport=httpx.MockTransport(ollama))
    proxy._thrashing_detector = MagicMock()
    proxy._thrashing_detector.check.return_value = MagicMock(level="ok")
    recorded = MagicMock()
    proxy._record_fn = recorded
    app = FastAPI()
    app.add_api_route("/{path:path}", proxy.handle_request, methods=["POST"], response_model=None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        for asked in ("nuextract", "nuextract:latest"):
            await client.post(
                "/api/generate", headers={"X-Agent-Id": "a"},
                json={"model": asked, "prompt": "x", "stream": False},
            )
    assert bodies == ["nuextract", "nuextract:latest"], "Ollama gets the client's spelling"
    seen = [c.args[1] for c in proxy._thrashing_detector.record_request.call_args_list]
    assert set(seen) == {"nuextract:latest"}
    assert {c.kwargs["model"] for c in recorded.call_args_list} == {"nuextract:latest"}


@pytest.mark.asyncio
async def test_no_answer_from_ollama_is_not_an_empty_shelf(config: BrokerConfig) -> None:
    tracker = VRAMTracker(config)
    tracker._http = AsyncMock(get=AsyncMock(side_effect=httpx.ConnectError("down")))
    assert await tracker.installed_models() is None


@pytest.mark.asyncio
async def test_capitals_do_not_split_the_queue_or_hold_up_a_swap(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One client writes 'NuExtract' while others keep 'nuextract' busy all day.

    The odd spelling was passed over as "not loaded", then as "busy", and at the
    head of the line it kept every other model out until it timed out.
    """
    tracker = _tracker(config, "nuextract:latest")
    queue = AffinityQueue(config.scheduler)
    sched = Scheduler(config, queue, tracker, AsyncMock())
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_queue", queue)
    monkeypatch.setattr(server, "_inflight_models", {})
    await tracker.residency_cache.get_resident_models()

    odd = make_request(model="NuExtract")
    await server._enqueue_request(odd)
    await server._enqueue_request(make_request(model="nuextract"))
    assert queue.queue_depth_by_model() == {"nuextract:latest": 2}


@pytest.mark.asyncio
async def test_a_spelling_queued_before_the_load_is_served_as_loaded(
    config: BrokerConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queued as 'NuExtract', loaded by Ollama as 'nuextract': no second swap."""
    tracker = _tracker(config, "nuextract:latest")
    queue = AffinityQueue(config.scheduler)
    needed_swaps: list[bool] = []

    async def dispatch(_request: Any, needs_swap: bool = True) -> None:
        needed_swaps.append(needs_swap)

    sched = Scheduler(config, queue, tracker, dispatch)
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_queue", queue)
    for _ in range(3):
        queue.enqueue(make_request(model="NuExtract:latest"))
    await server._enqueue_request(make_request(model="nuextract"))
    assert queue.queue_depth_by_model() == {"NuExtract:latest": 4}, "one line per model"
    for _ in range(2):  # three requests a tick at most
        await sched._process_tick()
    assert needed_swaps == [False] * 4
    assert sched._total_swaps == 0
