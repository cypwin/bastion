"""The scheduler learns when the model it made room for did not load.

It used to hear only that a request had finished. After a refused load the broker
went on calling that model the current one, gave its next requests the bonus meant
for a model that is already loaded, and counted one more swap with nothing to say
that it had failed.

These tests run the server's own queue functions, a real scheduler and a real proxy
against a stand-in for Ollama.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import bastion.server as server
from bastion.models import (
    BrokerConfig,
    ModelInfo,
    SchedulerConfig,
    SwapBrakeConfig,
)
from bastion.proxy import OllamaProxy
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMTracker
from tests.conftest import make_request

NATIVE = {"response": "hi", "message": {"role": "assistant", "content": "hi"}, "done": True}


class _Ollama(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.status = 200
        self.gone = False
        self.raw: bytes | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.gone:
            raise httpx.ConnectError("refused", request=request)
        body = NATIVE if self.status < 400 else {"error": "llama runner process has terminated"}
        if self.raw is not None:
            return httpx.Response(self.status, content=self.raw)
        return httpx.Response(self.status, json=body)


class _Rig:
    def __init__(self, proxy: OllamaProxy, scheduler: Scheduler, ollama: _Ollama) -> None:
        self.proxy = proxy
        self.scheduler = scheduler
        self.ollama = ollama

    async def ask(self, path: str, body: dict[str, Any]) -> int:
        """One request, read to its end while the scheduler ticks beside it."""
        async with self.ticking():
            response = await self.proxy.handle_request(_request(path, body))
            if hasattr(response, "body_iterator"):
                async for _ in response.body_iterator:
                    pass
        return response.status_code

    @asynccontextmanager
    async def ticking(self) -> AsyncIterator[None]:
        """Run the scheduler, and let its last tick finish its bookkeeping."""
        stop = False

        async def loop() -> None:
            while not stop:
                await self.scheduler._process_tick()
                await asyncio.sleep(0.001)

        task = asyncio.ensure_future(loop())
        try:
            yield
        finally:
            stop = True
            await asyncio.wait_for(task, timeout=5)


def _request(path: str, body: dict[str, Any]) -> Any:
    from starlette.requests import Request

    raw = json.dumps(body).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request({
        "type": "http", "method": "POST", "path": path, "query_string": b"",
        "headers": [(b"content-length", str(len(raw)).encode())],
        "client": ("127.0.0.1", 1), "app": None,
    }, receive)


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Rig]:
    config = BrokerConfig(
        models={"wanted:7b": ModelInfo(vram_gb=4.0), "other:7b": ModelInfo(vram_gb=4.0)},
        scheduler=SchedulerConfig(
            cooldown_seconds=0.0,
            swap_brake=SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=100.0),
        ),
    )
    config.gpu.total_vram_gb = 32.0
    tracker = VRAMTracker(config)
    tracker.get_loaded_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    tracker.residency_cache.get_resident_models = AsyncMock(return_value=set())  # type: ignore
    tracker.residency_cache.is_model_resident = AsyncMock(return_value=False)  # type: ignore
    queue = AffinityQueue(config.scheduler)
    scheduler = Scheduler(config, queue, tracker, server._dispatch_request)
    ollama = _Ollama()
    proxy = OllamaProxy(config, enqueue_fn=server._enqueue_request)
    proxy._http = httpx.AsyncClient(transport=ollama)
    for name, value in (
        ("_config", config), ("_queue", queue), ("_scheduler", scheduler), ("_proxy", proxy),
        ("_pending_grants", {}), ("_pending_completions", {}), ("_inflight_models", {}),
        ("_inflight_lock", asyncio.Lock()),
    ):
        monkeypatch.setattr(server, name, value)
    yield _Rig(proxy, scheduler, ollama)
    await proxy.close()


STREAMS = pytest.mark.parametrize("stream", [True, False], ids=["stream", "whole"])
ROUTES = pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/generate", {"model": "wanted:7b", "prompt": "x"}),
        ("/v1/chat/completions", {"model": "wanted:7b", "messages": []}),
    ],
    ids=["native", "openai"],
)


@pytest.mark.asyncio
@STREAMS
@ROUTES
@pytest.mark.parametrize("status", [404, 500, None], ids=["404", "500", "gone"])
async def test_a_load_that_failed_is_known_as_one(
    rig: _Rig, path: str, body: dict[str, Any], stream: bool, status: int | None,
) -> None:
    rig.ollama.gone = status is None
    rig.ollama.status = status or 200
    with patch("bastion.scheduler.audit.emit") as emit:
        assert await rig.ask(path, {**body, "stream": stream}) == (status or 502)
    assert rig.scheduler.current_model is None
    assert rig.scheduler.failed_swaps == 1
    assert rig.scheduler.total_swaps == 1, "the card was worked, so the swap still counts"
    assert [c.args[1]["model"] for c in emit.call_args_list if c.args[0] == "swap_failed"] == [
        "wanted:7b",
    ]


@pytest.mark.asyncio
@STREAMS
@ROUTES
async def test_control_a_load_that_worked(
    rig: _Rig, path: str, body: dict[str, Any], stream: bool,
) -> None:
    assert await rig.ask(path, {**body, "stream": stream}) == 200
    assert rig.scheduler.current_model == "wanted:7b"
    assert (rig.scheduler.failed_swaps, rig.scheduler.total_swaps) == (0, 1)


@pytest.mark.asyncio
async def test_a_failed_load_still_spends_its_place_in_the_swap_budget(rig: _Rig) -> None:
    """It may have moved gigabytes before it failed, and that is what the brake is for."""
    rig.ollama.status = 500
    brake = rig.scheduler.swap_brake
    before = brake._effective_tokens(brake._clock())
    await rig.ask("/api/generate", {"model": "wanted:7b", "prompt": "x", "stream": False})
    assert brake._effective_tokens(brake._clock()) <= before - 0.9


@pytest.mark.asyncio
async def test_the_model_that_failed_gets_no_head_start(rig: _Rig) -> None:
    rig.ollama.status = 500
    await rig.ask("/api/generate", {"model": "wanted:7b", "prompt": "x", "stream": False})
    queue = rig.scheduler.queue
    first = make_request(model="other:7b", base_priority=50.0)
    queue.enqueue(first)
    queue.enqueue(make_request(model="wanted:7b", base_priority=45.0))
    picked = queue.pick_next(rig.scheduler.current_model)
    assert picked is not None and picked.id == first.id


@pytest.mark.asyncio
async def test_an_agents_failed_load_is_known_too(rig: _Rig) -> None:
    from bastion.a2a import A2AHandler

    rig.ollama.status = 500
    tracker = rig.scheduler.vram
    tracker.can_load_model = AsyncMock(return_value=(True, "OK"))  # type: ignore
    handler = A2AHandler(
        config=rig.proxy.config, enqueue_fn=server._enqueue_request, vram_tracker=tracker,
        scheduler=rig.scheduler, http_client=httpx.AsyncClient(transport=rig.ollama),
    )
    for skill, params in (
        ("infer", {"model": "wanted:7b", "prompt": "x"}),
        ("batch_infer", {"model": "wanted:7b", "prompts": ["x"]}),
        ("preload", {"model": "wanted:7b", "num_requests": 1}),
    ):
        before = rig.scheduler.failed_swaps
        async with rig.ticking():
            await handler.create_task({"skill_id": skill, "params": params})
            for _ in range(400):
                await asyncio.sleep(0.005)
                if rig.scheduler.failed_swaps > before:
                    break
        assert rig.scheduler.failed_swaps == before + 1, skill
        assert rig.scheduler.current_model is None, skill


@pytest.mark.asyncio
@ROUTES
async def test_a_stream_that_holds_nothing_but_an_error_is_a_failed_swap(
    rig: _Rig, path: str, body: dict[str, Any],
) -> None:
    rig.ollama.raw = b'{"error":"llama runner process has terminated"}\n'
    await rig.ask(path, {**body, "stream": True})
    assert (rig.scheduler.failed_swaps, rig.scheduler.current_model) == (1, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b'{"error":"llama runner has terminated"}\n', "llama runner has terminated"),
        (b'{"response":"on"}\n{"error":"out of memory"}\n', "out of memory"),
        (b'{"response":"on"}\n', "before it was complete"),
        (b"", "before it was complete"),
        (b'{"response":"on"}\n{"response":"","done":true}\n', None),
    ],
    ids=["only an error", "an error after a word", "broken off", "nothing", "control: whole"],
)
async def test_an_agents_stream_has_to_end_well(
    rig: _Rig, raw: bytes, error: str | None,
) -> None:
    """Its task stayed "working" for ever, and the load counted as a good one."""
    from bastion.a2a import A2AHandler

    rig.ollama.raw = raw
    handler = A2AHandler(
        config=rig.proxy.config, enqueue_fn=server._enqueue_request, vram_tracker=None,
        scheduler=rig.scheduler, http_client=httpx.AsyncClient(transport=rig.ollama),
    )
    async with rig.ticking():
        created = await handler.create_task({
            "skill_id": "infer", "params": {"model": "wanted:7b", "prompt": "x", "stream": True},
        })
        for _ in range(100):
            await asyncio.sleep(0.005)
            if rig.scheduler.total_dispatched and not server._inflight_models:
                break
    task = await handler.get_task(created["id"])
    assert rig.scheduler.failed_swaps == (0 if error is None else 1)
    assert task["status"]["state"] == ("completed" if error is None else "failed")
    assert error is None or error in json.dumps(task)


@pytest.mark.asyncio
async def test_a_request_that_was_never_sent_is_a_failed_swap(rig: _Rig) -> None:
    """The breaker opens while the request waits; opened earlier, it would not wait at all."""
    breaker, enqueue = rig.proxy.circuit_breaker, rig.proxy._enqueue_fn
    assert breaker is not None
    assert enqueue is not None

    async def ollama_goes_meanwhile(request: Any) -> Any:
        queued = await enqueue(request)
        for _ in range(rig.proxy.config.circuit_breaker.failure_threshold):
            await breaker.record_failure()
        return queued

    rig.proxy._enqueue_fn = ollama_goes_meanwhile
    body = {"model": "wanted:7b", "prompt": "x", "stream": False}
    assert await rig.ask("/api/generate", body) == 503
    assert rig.scheduler.failed_swaps == 1


@pytest.mark.asyncio
async def test_a_request_that_broke_the_broker_is_a_failed_swap(rig: _Rig) -> None:
    rig.proxy._forward_response = AsyncMock(side_effect=RuntimeError("bug"))  # type: ignore
    with pytest.raises(RuntimeError):
        await rig.ask("/api/generate", {"model": "wanted:7b", "prompt": "x", "stream": False})
    assert rig.scheduler.failed_swaps == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [None, b"not json", b"[1]"], ids=["good", "text", "a list"])
@pytest.mark.parametrize(
    ("skill", "params"),
    [
        ("infer", {"model": "wanted:7b", "prompt": "x"}),
        ("batch_infer", {"model": "wanted:7b", "prompts": ["x", "y"]}),
    ],
)
async def test_an_agents_answer_has_to_be_one(
    rig: _Rig, skill: str, params: dict[str, Any], raw: bytes | None,
) -> None:
    from bastion.a2a import A2AHandler

    rig.ollama.raw = raw
    handler = A2AHandler(
        config=rig.proxy.config, enqueue_fn=server._enqueue_request, vram_tracker=None,
        scheduler=rig.scheduler, http_client=httpx.AsyncClient(transport=rig.ollama),
    )
    async with rig.ticking():
        await handler.create_task({"skill_id": skill, "params": params})
        for _ in range(100):
            await asyncio.sleep(0.005)
            if rig.scheduler.total_dispatched and not server._inflight_models:
                break
    assert rig.scheduler.total_dispatched == 1
    assert rig.scheduler.failed_swaps == (0 if raw is None else 1)


@pytest.mark.asyncio
async def test_a_dispatch_that_says_nothing_is_no_failure(rig: _Rig) -> None:
    """An embedder's own callback may return None."""
    scheduler = Scheduler(
        rig.scheduler.config, rig.scheduler.queue, rig.scheduler.vram, AsyncMock(return_value=None),
    )
    scheduler.queue.enqueue(make_request(model="wanted:7b"))
    await scheduler._process_tick()
    assert (scheduler.total_swaps, scheduler.failed_swaps) == (1, 0)
