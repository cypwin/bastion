"""A2A skills release their scheduler slot when the granted work ends.

The scheduler's ``_dispatch_request`` waits on a completion event before it
moves on: a swap, or a request for a model already in flight, blocks there.
The proxy sets that event through ``done_fn``. A2A bound ``done_fn`` in all
three scheduled skills (infer, batch_infer, preload) and never called it, so
with ``a2a.enabled`` each one held the scheduler until the
``inference_timeout + 60 s`` watchdog (360 s by default) and kept the model's
in-flight count raised for that long.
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
from bastion.models import (
    A2AConfig,
    BrokerConfig,
    ModelInfo,
    QueuedRequest,
    SchedulerConfig,
)
from bastion.queue import AffinityQueue
from bastion.vram import VRAMTracker

MODEL = "qwen3:14b"

SKILL_MESSAGES: dict[str, dict[str, Any]] = {
    "infer": {"model": MODEL, "prompt": "hi"},
    "batch_infer": {"model": MODEL, "prompts": ["one", "two", "three"]},
    "preload": {"model": MODEL, "num_requests": 2},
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
        models={MODEL: ModelInfo(vram_gb=9.3)},
    )
    vram = MagicMock(spec=VRAMTracker)
    vram.runs_elsewhere = AsyncMock(return_value=False)
    vram.can_load_model = AsyncMock(return_value=(True, ""))
    vram.get_loaded_models = AsyncMock(return_value=[])
    vram.has_to_load = AsyncMock(return_value=False)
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
    """An enqueue_fn that grants at once and counts how the slot is let go.

    ``posts_seen_at_done`` records how many Ollama calls had happened each
    time ``done_fn`` ran, so a test can pin WHEN the slot is released.
    """

    def __init__(self, posts: list[dict]) -> None:
        self._posts = posts
        self.done_calls = 0
        self.cancel_calls = 0
        self.posts_seen_at_done: list[int] = []

    async def __call__(
        self, request: QueuedRequest,
    ) -> tuple[asyncio.Event, Callable[[], None], Callable[[], None]]:
        grant = asyncio.Event()
        grant.set()
        return grant, self._done, self._cancel

    def _done(self) -> None:
        self.done_calls += 1
        self.posts_seen_at_done.append(len(self._posts))

    def _cancel(self) -> None:
        self.cancel_calls += 1


# ---------------------------------------------------------------------------
# Against the real server enqueue/dispatch pair
# ---------------------------------------------------------------------------


@pytest.fixture
def server_slots():
    """A fresh queue and empty slot tables on the server module, restored after."""
    saved = (
        bsrv._queue,
        bsrv._scheduler,
        bsrv._config,
        bsrv._inflight_lock,
        dict(bsrv._pending_grants),
        dict(bsrv._pending_completions),
        dict(bsrv._inflight_models),
    )
    bsrv._queue = AffinityQueue(SchedulerConfig(max_queue_size=16))
    bsrv._scheduler = None
    bsrv._config = None  # the watchdog falls back to 300 s + 60 s
    bsrv._inflight_lock = None
    bsrv._pending_grants.clear()
    bsrv._pending_completions.clear()
    bsrv._inflight_models.clear()
    yield
    (
        bsrv._queue,
        bsrv._scheduler,
        bsrv._config,
        bsrv._inflight_lock,
        grants,
        completions,
        inflight,
    ) = saved
    bsrv._pending_grants.clear()
    bsrv._pending_grants.update(grants)
    bsrv._pending_completions.clear()
    bsrv._pending_completions.update(completions)
    bsrv._inflight_models.clear()
    bsrv._inflight_models.update(inflight)


async def _start_on_real_queue(skill: str) -> tuple[A2AHandler, str, QueuedRequest]:
    """Start a skill whose enqueue goes through the real server enqueue.

    Returns once the request sits in the queue, ungranted.
    """
    enqueued: list[QueuedRequest] = []

    async def enqueue(
        request: QueuedRequest,
    ) -> tuple[asyncio.Event, Callable[[], None], Callable[[], None]]:
        slot = await bsrv._enqueue_request(request)
        enqueued.append(request)
        return slot

    handler = _handler(enqueue, _ollama([]))
    created = await handler.create_task(
        {"skill_id": skill, "params": SKILL_MESSAGES[skill]},
    )
    for _ in range(100):
        if enqueued:
            break
        await asyncio.sleep(0.01)
    assert len(enqueued) == 1
    return handler, created["id"], enqueued[0]


async def _inflight_drained(model: str) -> bool:
    """True once the model's in-flight count is gone (2 s cap)."""
    for _ in range(200):
        if model not in bsrv._inflight_models:
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_swap", [True, False], ids=["swap", "co-resident"])
@pytest.mark.parametrize("skill", list(SKILL_MESSAGES))
async def test_a2a_skill_sets_the_completion_event_the_scheduler_waits_on(
    server_slots: None, skill: str, needs_swap: bool,
) -> None:
    """A dispatch of an A2A request lets go once the skill's work ends.

    A swap takes the blocking path: before the fix it sat out the 360 s
    watchdog, so the 2 s cap timed out. A co-resident dispatch returns at
    once, and the leak showed as an in-flight count that stayed raised.
    """
    handler, task_id, request = await _start_on_real_queue(skill)

    await asyncio.wait_for(
        bsrv._dispatch_request(request, needs_swap=needs_swap), timeout=2.0,
    )

    task = await _wait_terminal(handler, task_id)
    assert task["status"]["state"] == "completed"
    assert request.id not in bsrv._pending_completions
    assert await _inflight_drained(MODEL)


@pytest.mark.asyncio
@pytest.mark.parametrize("skill", list(SKILL_MESSAGES))
async def test_a2a_skill_cancelled_before_its_grant_leaves_no_queued_ghost(
    server_slots: None, skill: str,
) -> None:
    """A skill cancelled while it waits for its grant takes its request back.

    Shutdown cancels the skill tasks. Left in the queue, the request would
    later be dispatched for nobody: a swap with no completion to wait on
    never lowers the in-flight count, so the model could not be evicted.
    """
    handler, _task_id, request = await _start_on_real_queue(skill)
    skill_tasks = [
        t for t in handler._background_tasks
        if t.get_coro().__qualname__ == "A2AHandler._run_skill_handler"
    ]
    assert len(skill_tasks) == 1

    skill_tasks[0].cancel()
    await asyncio.gather(*skill_tasks, return_exceptions=True)

    assert request.id not in bsrv._pending_grants
    assert request.id not in bsrv._pending_completions
    assert bsrv._queue.total_size == 0
    await asyncio.wait_for(
        bsrv._dispatch_request(request, needs_swap=True), timeout=2.0,
    )
    assert MODEL not in bsrv._inflight_models


# ---------------------------------------------------------------------------
# Exactly once, on every exit path after the grant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("skill", list(SKILL_MESSAGES))
async def test_each_skill_releases_its_slot_exactly_once(skill: str) -> None:
    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(slots, _ollama(posts))

    created = await handler.create_task(
        {"skill_id": skill, "params": SKILL_MESSAGES[skill]},
    )
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "completed"
    assert slots.done_calls == 1
    assert slots.cancel_calls == 0


@pytest.mark.asyncio
async def test_batch_holds_its_slot_until_the_last_prompt_is_answered() -> None:
    """The batch's direct-to-Ollama prompts run inside the granted slot."""
    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(slots, _ollama(posts))

    created = await handler.create_task(
        {"skill_id": "batch_infer", "params": SKILL_MESSAGES["batch_infer"]},
    )
    await _wait_terminal(handler, created["id"])

    assert len(posts) == 3
    assert slots.posts_seen_at_done == [3]


@pytest.mark.asyncio
async def test_streamed_infer_releases_its_slot_once() -> None:
    ndjson = (
        b'{"response": "a", "done": false}\n'
        b'{"response": "b", "done": true, "eval_count": 2}\n'
    )
    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(
        slots, _ollama(posts, lambda _req: httpx.Response(200, content=ndjson)),
    )

    created = await handler.create_task({
        "skill_id": "infer",
        "params": {"model": MODEL, "prompt": "hi", "stream": True},
    })
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "completed"
    assert slots.done_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "respond",
    [
        lambda _req: httpx.Response(500, json={"error": "boom"}),
        lambda _req: httpx.Response(200, content=b"not json"),
    ],
    ids=["ollama-http-error", "unexpected-error"],
)
async def test_failed_infer_still_releases_its_slot(
    respond: Callable[[httpx.Request], httpx.Response],
) -> None:
    """An Ollama error, or one A2A does not catch, still frees the slot."""
    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(slots, _ollama(posts, respond))

    created = await handler.create_task(
        {"skill_id": "infer", "params": SKILL_MESSAGES["infer"]},
    )
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "failed"
    assert slots.done_calls == 1


@pytest.mark.asyncio
async def test_batch_that_cannot_reach_ollama_still_releases_its_slot() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    posts: list[dict] = []
    slots = SlotRecorder(posts)
    handler = _handler(slots, _ollama(posts, refuse))

    created = await handler.create_task(
        {"skill_id": "batch_infer", "params": SKILL_MESSAGES["batch_infer"]},
    )
    task = await _wait_terminal(handler, created["id"])

    assert task["status"]["state"] == "completed"
    assert task["artifacts"][0]["parts"][0]["data"]["failed"] == 3
    assert slots.done_calls == 1
