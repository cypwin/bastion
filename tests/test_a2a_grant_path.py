"""A2A acts on a grant only when the scheduler meant it, and preload loads its model.

The scheduler can set a request's grant event without granting it. The queue
sweeper marks it ``swept`` (stale past the TTL), and a refused or failed
dispatch marks it ``rejected`` with the reason, e.g. ``exceeds_vram_budget``.
The proxy checks both marks before it forwards. A2A did not, so a request the
scheduler refused still went straight to Ollama, around the VRAM budget.

The preload skill queued a load and never sent it once granted. The scheduler
booked a swap and a swap-brake token for a model that never loaded, and the
lease guarded a model that might not be resident.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from bastion import server as bsrv
from bastion.a2a import A2AHandler
from bastion.gpu.stub import StubBackend
from bastion.models import (
    A2AConfig,
    BrokerConfig,
    GPUConfig,
    GPUReading,
    GPUStatus,
    ModelInfo,
    QueuedRequest,
    SchedulerConfig,
)
from bastion.queue import AffinityQueue
from bastion.vram import VRAMTracker

MODEL = "qwen3:14b"
MODEL_NUM_CTX = 8192  # not the 4096 fallback, so the registry value is provably used

SKILL_MESSAGES: dict[str, dict[str, Any]] = {
    "infer": {"model": MODEL, "prompt": "hi"},
    "batch_infer": {"model": MODEL, "prompts": ["one", "two", "three"]},
    "preload": {"model": MODEL, "num_requests": 2},
}

# How the scheduler withdraws a grant, and what the failed task must say.
WITHDRAWALS: dict[str, tuple[str, Any, str]] = {
    "swept": ("swept", True, "swept from the scheduler queue"),
    "over-budget": ("rejected", "exceeds_vram_budget", "needs more VRAM than the whole budget"),
    "dispatch-error": ("rejected", "dispatch_error", "dispatch failed (dispatch_error)"),
}


def _ollama(
    posts: list[dict],
    respond: Callable[[httpx.Request], httpx.Response] | None = None,
) -> httpx.MockTransport:
    """A fake Ollama that records each JSON body it receives."""

    def handle(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        if respond is not None:
            return respond(request)
        return httpx.Response(200, json={"response": "ok", "done": True})

    return httpx.MockTransport(handle)


_handlers: list[A2AHandler] = []


@pytest.fixture(autouse=True)
async def _stop_handler_background_tasks():
    """Cancel each handler's cleanup loops so none outlives its event loop."""
    yield
    while _handlers:
        handler = _handlers.pop()
        handler._store.stop_cleanup()
        for task in list(handler._background_tasks):
            task.cancel()
        await asyncio.gather(*handler._background_tasks, return_exceptions=True)
        await handler._http_client.aclose()


def _handler(enqueue_fn: Any, transport: httpx.MockTransport) -> A2AHandler:
    config = BrokerConfig(
        scheduler=SchedulerConfig(cooldown_seconds=0.0, max_queue_size=16),
        a2a=A2AConfig(
            enabled=True,
            tokens=[],
            max_batch_size=5,
            reservation_timeout_seconds=10.0,
        ),
        models={MODEL: ModelInfo(vram_gb=9.3, default_num_ctx=MODEL_NUM_CTX)},
    )
    vram = MagicMock(spec=VRAMTracker)
    vram.runs_elsewhere = AsyncMock(return_value=False)
    vram.can_load_model = AsyncMock(return_value=(True, ""))
    vram.over_budget = MagicMock(return_value=None)
    vram.get_loaded_models = AsyncMock(return_value=[])
    handler = A2AHandler(
        config=config,
        enqueue_fn=enqueue_fn,
        vram_tracker=vram,
        scheduler=MagicMock(),
        http_client=httpx.AsyncClient(transport=transport),
    )
    _handlers.append(handler)
    return handler


async def _wait_terminal(handler: A2AHandler, task_id: str) -> dict:
    """Poll a task until it completes or fails (3 s cap)."""
    for _ in range(60):
        task = await handler.get_task(task_id)
        if task["status"]["state"] in ("completed", "failed"):
            return task
        await asyncio.sleep(0.05)
    return await handler.get_task(task_id)


class SlotRecorder:
    """An enqueue_fn that grants at once, optionally withdrawn, and counts releases.

    ``posts_seen_at_done`` records how many Ollama calls had happened each
    time ``done_fn`` ran, so a test can pin WHEN the slot is released.
    """

    def __init__(self, posts: list[dict], mark: tuple[str, Any] | None = None) -> None:
        self._posts = posts
        self._mark = mark
        self.done_calls = 0
        self.posts_seen_at_done: list[int] = []

    async def __call__(
        self, request: QueuedRequest,
    ) -> tuple[asyncio.Event, Callable[[], None], Callable[[], None]]:
        grant = asyncio.Event()
        if self._mark is not None:
            setattr(grant, *self._mark)
        grant.set()
        return grant, self._done, lambda: None

    def _done(self) -> None:
        self.done_calls += 1
        self.posts_seen_at_done.append(len(self._posts))


# ---------------------------------------------------------------------------
# A withdrawn grant fails the task; nothing reaches Ollama
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawal", list(WITHDRAWALS))
@pytest.mark.parametrize("skill", list(SKILL_MESSAGES))
async def test_withdrawn_grant_fails_the_task_and_forwards_nothing(
    skill: str, withdrawal: str,
) -> None:
    attr, value, message = WITHDRAWALS[withdrawal]
    posts: list[dict] = []
    handler = _handler(SlotRecorder(posts, mark=(attr, value)), _ollama(posts))

    created = await handler.create_task(
        {"skill_id": skill, "params": SKILL_MESSAGES[skill]},
    )
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "failed"
    assert message in task["status"]["message"]
    assert posts == []
    assert handler._leases == {}
    assert handler._reservations == {}


@pytest.fixture
def server_slots():
    """A fresh queue and empty slot tables on the server module, restored after."""
    saved = (
        bsrv._queue,
        bsrv._scheduler,
        dict(bsrv._pending_grants),
        dict(bsrv._pending_completions),
    )
    bsrv._queue = AffinityQueue(SchedulerConfig(max_queue_size=16))
    bsrv._scheduler = None
    bsrv._pending_grants.clear()
    bsrv._pending_completions.clear()
    yield
    bsrv._queue, bsrv._scheduler, grants, completions = saved
    bsrv._pending_grants.clear()
    bsrv._pending_grants.update(grants)
    bsrv._pending_completions.clear()
    bsrv._pending_completions.update(completions)


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", ["sweep", "reject"])
@pytest.mark.parametrize("skill", list(SKILL_MESSAGES))
async def test_the_servers_own_withdrawals_fail_the_task(
    server_slots: None, skill: str, withdraw: str,
) -> None:
    """The marks A2A reads are the ones the server's sweeper and reject path set."""
    posts: list[dict] = []
    enqueued: list[QueuedRequest] = []

    async def enqueue(
        request: QueuedRequest,
    ) -> tuple[asyncio.Event, Callable[[], None], Callable[[], None]]:
        slot = await bsrv._enqueue_request(request)
        enqueued.append(request)
        return slot

    handler = _handler(enqueue, _ollama(posts))
    created = await handler.create_task(
        {"skill_id": skill, "params": SKILL_MESSAGES[skill]},
    )
    for _ in range(100):
        if enqueued:
            break
        await asyncio.sleep(0.01)
    assert len(enqueued) == 1

    if withdraw == "sweep":
        bsrv._release_swept_request(enqueued[0])
    else:
        bsrv._dispatch_error_cleanup(enqueued[0].id, "exceeds_vram_budget")
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "failed"
    assert posts == []


# ---------------------------------------------------------------------------
# Preload sends its load inside the granted slot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preload_loads_the_model_before_it_releases_the_slot() -> None:
    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(slots, _ollama(posts))

    created = await handler.create_task({
        "skill_id": "preload",
        "params": {"model": MODEL, "num_requests": 2, "timeout_seconds": 120},
    })
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "completed"
    assert len(posts) == 1
    assert slots.posts_seen_at_done == [1]
    load = posts[0]
    assert load["model"] == MODEL
    assert load["prompt"] == ""
    assert load["stream"] is False
    # The same options the proxy sends, so the next /api request for this
    # model does not reload it, and a long-context tag is not loaded at its
    # full built-in context outside the VRAM booking.
    assert load["options"]["use_mmap"] is False
    assert load["options"]["num_ctx"] == MODEL_NUM_CTX
    # Ollama keeps the model loaded as long as the lease can be used.
    assert load["keep_alive"] == 120


@pytest.mark.asyncio
async def test_preload_keep_alive_defaults_to_the_reservation_timeout() -> None:
    posts: list[dict] = []
    handler = _handler(SlotRecorder(posts), _ollama(posts))

    created = await handler.create_task(
        {"skill_id": "preload", "params": SKILL_MESSAGES["preload"]},
    )
    await _wait_terminal(handler, created["id"])

    assert posts[0]["keep_alive"] == 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timeout_seconds", [0, -1, "600", True, float("nan"), float("inf")],
)
async def test_preload_refuses_a_timeout_that_is_not_a_positive_number(
    timeout_seconds: Any,
) -> None:
    """``keep_alive: -1`` would pin the model in Ollama for good."""
    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(slots, _ollama(posts))

    created = await handler.create_task({
        "skill_id": "preload",
        "params": {"model": MODEL, "timeout_seconds": timeout_seconds},
    })
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "failed"
    assert "timeout_seconds" in task["status"]["message"]
    assert posts == []


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "respond",
    [
        lambda _req: httpx.Response(500, json={"error": "model failed to load"}),
        _unreachable,
    ],
    ids=["ollama-500", "unreachable"],
)
async def test_preload_whose_load_fails_fails_the_task_without_a_lease(
    respond: Callable[[httpx.Request], httpx.Response],
) -> None:
    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(slots, _ollama(posts, respond))

    created = await handler.create_task(
        {"skill_id": "preload", "params": SKILL_MESSAGES["preload"]},
    )
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "failed"
    assert handler._leases == {}
    assert handler._reservations == {}
    assert slots.done_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("figure", "always_allowed", "state"),
    [
        ({"temperature_c": 83}, False, "failed"),
        ({"temperature_c": 83}, True, "completed"),
        ({"power_draw_watts": 451.0}, False, "completed"),
        ({}, False, "completed"),
    ],
    ids=["too hot", "too hot, always allowed", "over its power limit", "control: fine"],
)
async def test_a_lease_is_refused_at_once_for_heat_and_not_for_power(
    figure: dict[str, Any], always_allowed: bool, state: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Heat lasts. High power is often gone a second later, and the queue waits for that."""
    backend = StubBackend()

    async def query_status(timeout_seconds: float = 5) -> GPUStatus:
        cool: dict[str, Any] = {
            "temperature_c": 60, "power_draw_watts": 300.0, "vram_free_mb": 30_000,
        }
        return GPUStatus(reading=GPUReading.OK, **{**cool, **figure})

    backend.query_status = query_status  # type: ignore[method-assign]
    monkeypatch.setattr("bastion.gpu._backend", backend)
    posts: list[dict] = []
    handler = _handler(SlotRecorder(posts), _ollama(posts))
    handler._config.gpu = GPUConfig(
        total_vram_gb=32.0, headroom_gb=6.0, max_temperature_c=82, max_power_watts=450.0,
    )
    handler._config.models[MODEL].always_allowed = always_allowed
    handler._vram = VRAMTracker(handler._config)
    handler._vram.get_loaded_models = AsyncMock(return_value=[])  # type: ignore[method-assign]

    created = await handler.create_task(
        {"skill_id": "preload", "params": SKILL_MESSAGES["preload"]},
    )
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == state
    assert len(posts) == (state == "completed")
    if state == "failed":
        message = task["status"]["message"]
        assert "83" in message
        assert "82" in message
