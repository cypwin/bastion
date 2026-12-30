"""Tests for OllamaProxy — use_mmap injection, priority detection, routing."""

from __future__ import annotations

import asyncio
import gc
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect

from bastion.models import BrokerConfig, PriorityTier, ProxyConfig, QueuedRequest
from bastion.proxy import OllamaProxy


def _make_request(
    path: str = "/api/generate",
    method: str = "POST",
    body: bytes = b'{"model": "qwen3:14b", "prompt": "hello"}',
    headers: dict | None = None,
) -> MagicMock:
    """Create a mock FastAPI Request."""
    req = MagicMock()
    req.url.path = path
    req.method = method
    req.body = AsyncMock(return_value=body)
    req.headers = headers or {"user-agent": "test-client/1.0"}
    req.headers = {**req.headers, "content-length": str(len(body))}
    return req


class TestPriorityDetection:
    def test_explicit_header(self):
        proxy = OllamaProxy(BrokerConfig())
        req = _make_request(headers={
            "x-broker-priority": "pipeline",
            "user-agent": "test",
        })
        assert proxy._detect_priority(req) == PriorityTier.PIPELINE

    def test_ollama_cli_gets_interactive(self):
        proxy = OllamaProxy(BrokerConfig())
        req = _make_request(headers={
            "user-agent": "ollama/0.4.0 (Linux x86_64)",
        })
        assert proxy._detect_priority(req) == PriorityTier.INTERACTIVE

    def test_unknown_client_gets_agent(self):
        proxy = OllamaProxy(BrokerConfig())
        req = _make_request(headers={"user-agent": "python-httpx/0.27"})
        assert proxy._detect_priority(req) == PriorityTier.AGENT

    def test_invalid_header_falls_through(self):
        proxy = OllamaProxy(BrokerConfig())
        req = _make_request(headers={
            "x-broker-priority": "invalid_tier",
            "user-agent": "test",
        })
        assert proxy._detect_priority(req) == PriorityTier.AGENT


class TestEndpointClassification:
    def test_scheduled_endpoints(self):
        proxy = OllamaProxy(BrokerConfig())
        assert "/api/generate" in proxy._scheduled_endpoints
        assert "/api/chat" in proxy._scheduled_endpoints
        assert "/api/embed" in proxy._scheduled_endpoints

    def test_passthrough_endpoints(self):
        proxy = OllamaProxy(BrokerConfig())
        assert "/api/tags" in proxy._passthrough_endpoints
        assert "/api/ps" in proxy._passthrough_endpoints
        assert "/api/pull" in proxy._passthrough_endpoints


class TestUseMmapInjection:
    @pytest.mark.asyncio
    async def test_injects_use_mmap_false(self):
        """Scheduled requests get use_mmap: false injected."""
        config = BrokerConfig()
        captured_body = None

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal captured_body
            captured_body = queued.body
            event = asyncio.Event()
            event.set()  # Grant immediately
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(config, enqueue_fn=fake_enqueue)

        # Mock the HTTP forward so it doesn't actually connect
        mock_resp = httpx.Response(200, json={"response": "hi", "done": True},
                                   request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "test", "stream": false}')
            await proxy.handle_request(req)

        assert captured_body is not None
        payload = json.loads(captured_body)
        assert payload["options"]["use_mmap"] is False

    @pytest.mark.asyncio
    async def test_does_not_override_explicit_use_mmap(self):
        """If client explicitly sets use_mmap, don't override."""
        config = BrokerConfig()
        captured_body = None

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal captured_body
            captured_body = queued.body
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(config, enqueue_fn=fake_enqueue)

        body = json.dumps({
            "model": "qwen3:14b", "prompt": "test", "stream": False,
            "options": {"use_mmap": True},
        }).encode()

        mock_resp = httpx.Response(200, json={"response": "hi", "done": True},
                                   request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(body=body)
            await proxy.handle_request(req)

        payload = json.loads(captured_body)
        assert payload["options"]["use_mmap"] is True  # Preserved client's choice


class TestSchedulerIntegration:
    @pytest.mark.asyncio
    async def test_enqueue_called_for_scheduled(self):
        """Scheduled endpoints call enqueue_fn."""
        enqueue_called = False

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal enqueue_called
            enqueue_called = True
            assert queued.model == "qwen3:14b"
            assert queued.endpoint == "/api/generate"
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=fake_enqueue)
        mock_resp = httpx.Response(200, json={"response": "ok", "done": True},
                                   request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
            await proxy.handle_request(req)

        assert enqueue_called is True

    @pytest.mark.asyncio
    async def test_latched_model_fast_sheds_503_without_enqueue(self):
        """NH-2 — a request for a latched-INFEASIBLE model is provably unservable
        until the pinned resident set changes; fast-shed it with 503 + a latch-
        derived Retry-After instead of enqueuing it to block until the queue
        timeout (504)."""
        enqueue_called = False

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal enqueue_called
            enqueue_called = True
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=fake_enqueue)
        proxy._latch_retry_after_fn = lambda model: 4.0 if model == "qwen3:14b" else None

        req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
        resp = await proxy.handle_request(req)

        assert resp.status_code == 503
        assert int(resp.headers["Retry-After"]) >= 1
        assert enqueue_called is False  # shed BEFORE enqueue — no doomed queue entry

    @pytest.mark.asyncio
    async def test_unlatched_model_still_enqueues(self):
        """A non-latched model is unaffected by the NH-2 fast-shed check."""
        enqueue_called = False

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal enqueue_called
            enqueue_called = True
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=fake_enqueue)
        proxy._latch_retry_after_fn = lambda model: None  # nothing latched

        mock_resp = httpx.Response(200, json={"response": "ok", "done": True},
                                   request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
            await proxy.handle_request(req)

        assert enqueue_called is True

    @pytest.mark.asyncio
    async def test_strain_cooldown_sheds_503_without_enqueue(self):
        """ADR-012 — while the strain governor is cooling the GPU under sustained
        load, new inference is shed with 503 + Retry-After instead of queueing it
        onto a deliberately resting card. Model-independent."""
        enqueue_called = False

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal enqueue_called
            enqueue_called = True
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=fake_enqueue)
        proxy._strain_retry_after_fn = lambda: 3.0  # governor is cooling

        req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
        resp = await proxy.handle_request(req)

        assert resp.status_code == 503
        assert int(resp.headers["Retry-After"]) >= 1
        assert enqueue_called is False  # shed BEFORE enqueue

    @pytest.mark.asyncio
    async def test_strain_no_shed_when_not_cooling(self):
        """The strain shed is a no-op when the governor is not cooling (the
        default posture): the request enqueues normally."""
        enqueue_called = False

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal enqueue_called
            enqueue_called = True
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=fake_enqueue)
        proxy._strain_retry_after_fn = lambda: None  # not cooling

        mock_resp = httpx.Response(200, json={"response": "ok", "done": True},
                                   request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
            await proxy.handle_request(req)

        assert enqueue_called is True

    @pytest.mark.asyncio
    async def test_passthrough_bypasses_scheduler(self):
        """Passthrough endpoints do NOT call enqueue_fn."""
        enqueue_called = False

        async def fake_enqueue(queued: QueuedRequest):
            nonlocal enqueue_called
            enqueue_called = True
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=fake_enqueue)
        mock_resp = httpx.Response(200, json={"models": []},
                                   request=httpx.Request("GET", "http://mock"))
        with patch.object(proxy._http, "request", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(path="/api/tags", method="GET", body=b"")
            await proxy.handle_request(req)

        assert enqueue_called is False

    @pytest.mark.asyncio
    async def test_queue_full_returns_503(self):
        """When enqueue_fn raises, proxy returns 503."""
        async def failing_enqueue(queued: QueuedRequest) -> asyncio.Event:
            raise RuntimeError("Queue full")

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=failing_enqueue)
        req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
        resp = await proxy.handle_request(req)
        assert resp.status_code == 503

    @pytest.mark.asyncio
    async def test_queue_timeout_returns_504(self):
        """When grant event is never set, proxy returns 504 after timeout."""
        async def slow_enqueue(queued: QueuedRequest):
            return asyncio.Event(), lambda: None, lambda: None  # Event never set → triggers timeout

        # Use a very short queue timeout for testing
        config = BrokerConfig(proxy=ProxyConfig(queue_timeout_seconds=0.05))
        proxy = OllamaProxy(config, enqueue_fn=slow_enqueue)
        req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
        resp = await proxy.handle_request(req)

        assert resp.status_code == 504

    @pytest.mark.asyncio
    async def test_direct_mode_without_enqueue_fn(self):
        """Without enqueue_fn, proxy forwards directly (no scheduling)."""
        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=None)
        mock_resp = httpx.Response(200, json={"response": "direct", "done": True},
                                   request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
            resp = await proxy.handle_request(req)

        assert resp.status_code == 200


class TestInvalidInput:
    @pytest.mark.asyncio
    async def test_invalid_json_returns_400(self):
        proxy = OllamaProxy(BrokerConfig())
        req = _make_request(body=b"not json at all{{{")
        resp = await proxy.handle_request(req)
        assert resp.status_code == 400


class _FakeStream:
    """Duck-typed httpx streaming response for _stream_response tests."""

    def __init__(self, chunks: list[bytes], status_code: int = 200) -> None:
        self._chunks = chunks
        self.status_code = status_code
        self.headers: dict[str, str] = {}

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


def _make_breaker_mock() -> MagicMock:
    cb = MagicMock()
    cb.state = "closed"
    cb.record_success = AsyncMock()
    cb.record_failure = AsyncMock()
    return cb


def _stream_cm(chunks: list[bytes], status_code: int):
    """Build an _http.stream replacement returning an async CM."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def stream(method, url, *, content=b"", headers=None, **kw):
        yield _FakeStream(chunks, status_code=status_code)

    return stream


async def _drain(resp) -> bytes:
    body = b""
    async for chunk in resp.body_iterator:
        body += chunk
    return body


class TestUpstream5xxBreakerAccounting:
    """An upstream 5xx shows that Ollama is there, so it must not open the breaker.

    All models share the one breaker. When a 5xx counted, a program that kept asking
    for a broken model locked every other program out of the healthy ones.
    """

    @pytest.mark.asyncio
    async def test_non_streaming_500_is_an_answer(self):
        proxy = OllamaProxy(BrokerConfig())
        proxy.circuit_breaker = _make_breaker_mock()

        mock_resp = httpx.Response(
            500, json={"error": "vram exhausted"},
            request=httpx.Request("POST", "http://mock"),
        )
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request()
            resp = await proxy._forward_response(
                req, "http://mock/api/generate", b"{}",
            )

        assert resp.status_code == 500
        proxy.circuit_breaker.record_success.assert_awaited_once()
        proxy.circuit_breaker.record_failure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_non_streaming_200_records_breaker_success(self):
        proxy = OllamaProxy(BrokerConfig())
        proxy.circuit_breaker = _make_breaker_mock()

        mock_resp = httpx.Response(
            200, json={"response": "ok", "done": True},
            request=httpx.Request("POST", "http://mock"),
        )
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request()
            resp = await proxy._forward_response(
                req, "http://mock/api/generate", b"{}",
            )

        assert resp.status_code == 200
        proxy.circuit_breaker.record_success.assert_awaited_once()
        proxy.circuit_breaker.record_failure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_streaming_500_is_an_answer(self):
        proxy = OllamaProxy(BrokerConfig())
        proxy.circuit_breaker = _make_breaker_mock()

        chunks = [b'{"error": "vram exhausted"}\n']
        with patch.object(proxy._http, "stream", _stream_cm(chunks, status_code=500)):
            req = _make_request()
            resp = await proxy._stream_response(req, "http://mock/api/generate", b"{}")
            body = await _drain(resp)

        assert b"vram exhausted" in body
        proxy.circuit_breaker.record_success.assert_awaited_once()
        proxy.circuit_breaker.record_failure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_streaming_500_forwards_upstream_status(self):
        """The HTTP status seen by a streaming client must be the upstream
        5xx, not a 200 committed before upstream was contacted."""
        proxy = OllamaProxy(BrokerConfig())

        chunks = [b'{"error": "vram exhausted"}\n']
        with patch.object(proxy._http, "stream", _stream_cm(chunks, status_code=500)):
            req = _make_request()
            resp = await proxy._stream_response(req, "http://mock/api/generate", b"{}")
            await _drain(resp)

        assert resp.status_code == 500

    @pytest.mark.asyncio
    async def test_streaming_done_fn_called_on_500(self):
        """The scheduler slot must be released even on an upstream 5xx."""
        proxy = OllamaProxy(BrokerConfig())
        done_calls = []

        chunks = [b'{"error": "boom"}\n']
        with patch.object(proxy._http, "stream", _stream_cm(chunks, status_code=500)):
            req = _make_request()
            resp = await proxy._stream_response(
                req, "http://mock/api/generate", b"{}",
                done_fn=lambda: done_calls.append(1),
            )
            await _drain(resp)

        assert done_calls == [1]


def _tracked_stream_cm(chunks: list[bytes], closed: list[int], status_code: int = 200):
    """Like _stream_cm, but appends to ``closed`` when the upstream is closed."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def stream(method, url, *, content=b"", headers=None, **kw):
        try:
            yield _FakeStream(chunks, status_code=status_code)
        finally:
            closed.append(1)

    return stream


async def _gone_receive() -> dict:
    """An ASGI receive for a client that has already hung up."""
    return {"type": "http.disconnect"}


def _hang_up_while_sending(marker: bytes):
    """A (receive, send) pair whose client hangs up mid-send.

    The client hangs up while the body chunk containing ``marker`` is being
    sent, so the cancel catches the response in ``send`` with its generator
    parked at a ``yield``: what ``BaseHTTPMiddleware``'s cancellable
    hand-off does on the live stack.
    """
    hang_up = asyncio.Event()

    async def receive() -> dict:
        await hang_up.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.body" and marker in message["body"]:
            hang_up.set()
            await asyncio.sleep(1)

    return receive, send


def _asgi_scope(spec_version: str = "2.3", path: str = "/") -> dict:
    # uvicorn 0.40 reports spec 2.3, which sends Starlette down its
    # disconnect-listener path.
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"127.0.0.1"), (b"user-agent", b"test-client/1.0")],
        "client": ("127.0.0.1", 5000), "server": ("127.0.0.1", 11434),
    }


class _FailingStream(_FakeStream):
    """An upstream that drops after its chunks."""

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk
        raise httpx.ReadError("upstream dropped")


class TestStreamReleasesSlotWhenResponseEnds:
    """A stream must free its scheduler slot when its response ends, however it ends.

    The slot used to be freed only in the body generator's ``finally``, which
    runs only if the generator started and is then finished or closed. A
    generator parked at a ``yield`` runs it only when garbage-collected, and
    a body that never starts never runs it. Until then ``done_fn`` waited for
    the scheduler's ``inference_timeout + 60s`` watchdog and the upstream
    connection stayed open, with Ollama still generating.
    """

    @staticmethod
    def _granting_proxy(done_calls: list[int]) -> OllamaProxy:
        async def granting_enqueue(queued: QueuedRequest):
            event = asyncio.Event()
            event.set()
            return event, lambda: done_calls.append(1), lambda: None

        return OllamaProxy(BrokerConfig(), enqueue_fn=granting_enqueue)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("path", "body", "upstream"), [
        (
            "/api/generate",
            b'{"model": "qwen3:14b", "prompt": "hi", "stream": true}',
            [b'{"response": "a", "done": false}\n', b'{"response": "b", "done": true}\n'],
        ),
        (
            "/v1/chat/completions",
            b'{"model": "qwen3:14b", "stream": true,'
            b' "messages": [{"role": "user", "content": "hi"}]}',
            [
                b'{"message": {"role": "assistant", "content": "a"}, "done": false}\n',
                b'{"message": {"role": "assistant", "content": "b"}, "done": true}\n',
            ],
        ),
    ])
    async def test_client_gone_while_queued_frees_slot_on_live_middleware_stack(
        self, path: str, body: bytes, upstream: list[bytes],
    ):
        """The live app stacks three BaseHTTPMiddleware layers. A client that
        hung up while its request was queued, with Ollama's first chunk
        arriving alongside its headers, left the generator parked at its
        first yield until a garbage collection."""
        class PassThrough(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                return await call_next(request)

        done_calls: list[int] = []
        closed: list[int] = []
        proxy = self._granting_proxy(done_calls)
        app = FastAPI()
        for _ in range(3):
            app.add_middleware(PassThrough)

        @app.api_route("/{rest:path}", methods=["POST"])
        async def catch_all(request: Request):  # module-level name: FastAPI resolves it
            return await proxy.handle_request(request)

        request_sent = False

        async def receive() -> dict:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            pass

        gc_was_enabled = gc.isenabled()
        gc.disable()  # the collector must not be what frees the slot
        try:
            with patch.object(proxy._http, "stream", _tracked_stream_cm(upstream, closed)):
                await app(_asgi_scope(path=path), receive, send)
            assert done_calls == [1]
            assert closed == [1]
        finally:
            if gc_was_enabled:
                gc.enable()

    @pytest.mark.asyncio
    async def test_failed_first_send_on_spec_2_4_releases_slot(self):
        """The body never starts when an ASGI 2.4 server fails the first send."""
        proxy = OllamaProxy(BrokerConfig())
        done_calls: list[int] = []
        records: list[int] = []
        closed: list[int] = []

        async def send(message: dict) -> None:
            raise OSError("client went away")

        chunks = [b'{"response": "hi", "done": false}\n']
        with patch.object(proxy._http, "stream", _tracked_stream_cm(chunks, closed)):
            req = _make_request()
            resp = await proxy._stream_response(
                req, "http://mock/api/generate", b"{}",
                done_fn=lambda: done_calls.append(1),
                record_fn=records.append,
            )
            with pytest.raises(ClientDisconnect):
                await resp(_asgi_scope("2.4"), _gone_receive, send)

        assert done_calls == [1]
        assert records == [200]
        assert closed == [1]

    @pytest.mark.asyncio
    async def test_early_release_records_the_stream_error(self):
        """Ollama dropped mid-stream and the client left while the error line
        was being sent: the response releases first and must record the 502
        the generator reached, not the upstream's opening 200."""
        proxy = OllamaProxy(BrokerConfig())
        done_calls: list[int] = []
        records: list[int] = []
        closed: list[int] = []
        receive, send = _hang_up_while_sending(b"upstream dropped")

        @asynccontextmanager
        async def stream(method, url, *, content=b"", headers=None, **kw):
            try:
                yield _FailingStream([b'{"response": "a", "done": false}\n'])
            finally:
                closed.append(1)

        with patch.object(proxy._http, "stream", stream):
            req = _make_request()
            resp = await proxy._stream_response(
                req, "http://mock/api/generate", b"{}",
                done_fn=lambda: done_calls.append(1),
                record_fn=records.append,
            )
            await resp(_asgi_scope(), receive, send)

        # resp still references the parked generator, so this cannot be the
        # garbage collector's doing.
        assert done_calls == [1]
        assert records == [502]
        assert closed == [1]

    @pytest.mark.asyncio
    async def test_response_build_failure_closes_upstream_and_frees_slot(self):
        """Nothing owns the open upstream until the response exists; a header
        value Starlette could not encode as latin-1 used to leave it open."""
        proxy = OllamaProxy(BrokerConfig())
        done_calls: list[int] = []
        records: list[int] = []
        closed: list[int] = []

        chunks = [b'{"response": "hi", "done": true}\n']
        with patch.object(proxy._http, "stream", _tracked_stream_cm(chunks, closed)), \
             patch("bastion.proxy._SlotStream", side_effect=RuntimeError("cannot build")), \
             pytest.raises(RuntimeError, match="cannot build"):
            await proxy._stream_response(
                _make_request(), "http://mock/api/generate", b"{}",
                done_fn=lambda: done_calls.append(1),
                record_fn=records.append,
            )

        assert done_calls == [1]
        assert records == [500]
        assert closed == [1]

    @pytest.mark.asyncio
    async def test_an_audit_line_that_fails_costs_neither_slot_nor_answer(self):
        """The line is written as the stream ends, in the step that frees the slot."""
        done_calls: list[int] = []
        closed: list[int] = []
        proxy = self._granting_proxy(done_calls)

        chunks = [b'{"response": "hi", "done": true}\n']
        body = b'{"model": "qwen3:14b", "prompt": "hi", "stream": true}'
        with patch.object(proxy._http, "stream", _tracked_stream_cm(chunks, closed)), \
             patch("bastion.proxy.audit.emit", side_effect=OSError("disk full")) as emit:
            resp = await proxy.handle_request(_make_request(body=body))
            assert await _drain(resp) == b"".join(chunks)

        emit.assert_called_once()
        assert done_calls == [1]
        assert closed == [1]

    @pytest.mark.asyncio
    async def test_cancelled_upstream_close_still_frees_slot(self):
        """A cancel landing inside the upstream close used to skip the rest of
        the generator's finally, done_fn included."""
        proxy = OllamaProxy(BrokerConfig())
        done_calls: list[int] = []
        records: list[int] = []

        @asynccontextmanager
        async def stream(method, url, *, content=b"", headers=None, **kw):
            try:
                yield _FakeStream([b'{"response": "a", "done": true}\n'])
            finally:
                raise asyncio.CancelledError

        with patch.object(proxy._http, "stream", stream):
            resp = await proxy._stream_response(
                _make_request(), "http://mock/api/generate", b"{}",
                done_fn=lambda: done_calls.append(1),
                record_fn=records.append,
            )
            with pytest.raises(asyncio.CancelledError):
                await _drain(resp)

        assert done_calls == [1]
        assert records == [200]

    @pytest.mark.asyncio
    async def test_finished_stream_releases_slot_exactly_once(self):
        """The generator's finally and the response's both run; only one
        counts, and the upstream is closed before the slot is freed."""
        proxy = OllamaProxy(BrokerConfig())
        closed: list[int] = []
        closed_when_done: list[int] = []
        records: list[int] = []
        body = bytearray()

        async def receive() -> dict:
            await asyncio.Event().wait()  # the client never hangs up
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body":
                body.extend(message["body"])

        chunks = [b'{"response": "a"}\n', b'{"response": "b", "done": true}\n']
        with patch.object(proxy._http, "stream", _tracked_stream_cm(chunks, closed)):
            resp = await proxy._stream_response(
                _make_request(), "http://mock/api/generate", b"{}",
                done_fn=lambda: closed_when_done.append(len(closed)),
                record_fn=records.append,
            )
            await resp(_asgi_scope(), receive, send)

        assert bytes(body) == b"".join(chunks)
        assert closed_when_done == [1]  # one call, after the close
        assert records == [200]
        assert closed == [1]
        assert proxy._requests_served == 1


class TestRoutingHeadersSurviveAnyModelName:
    """A routed model name outside latin-1 used to turn a finished answer into a 500.

    Starlette encodes header values as latin-1, so ``X-Model-Requested`` for a
    name like ``模型:7b`` raised after Ollama had already answered. Values are
    now percent-encoded (UTF-8) outside printable ASCII, and ``%`` itself, so
    ``urllib.parse.unquote`` restores the name; ordinary names are unchanged.
    """

    NAME = "\u6a21\u578b:7b"  # 模型:7b
    ROUTING = {"requested": NAME, "routed": "qwen3:14b", "reason": "complexity-simple"}

    @pytest.mark.asyncio
    async def test_non_streaming_answer_keeps_its_status(self):
        from urllib.parse import unquote

        proxy = OllamaProxy(BrokerConfig())
        upstream = MagicMock()
        upstream.json.return_value = {"response": "ok", "done": True}
        upstream.status_code = 200
        proxy._http = MagicMock()
        proxy._http.post = AsyncMock(return_value=upstream)

        result = await proxy._forward_response(
            _make_request(), "http://mock/api/generate", b"{}",
            model="qwen3:14b", path="/api/generate", tier=PriorityTier.AGENT,
            routing_meta=dict(self.ROUTING),
        )

        assert result.status_code == 200
        assert result.headers["X-Model-Requested"] == "%E6%A8%A1%E5%9E%8B:7b"
        assert unquote(result.headers["X-Model-Requested"]) == self.NAME
        assert result.headers["X-Model-Routed"] == "qwen3:14b"

    @pytest.mark.asyncio
    async def test_streaming_answer_is_built_and_sent(self):
        from urllib.parse import unquote

        proxy = OllamaProxy(BrokerConfig())
        done_calls: list[int] = []
        closed: list[int] = []
        chunks = [b'{"response": "hi", "done": true}\n']

        with patch.object(proxy._http, "stream", _tracked_stream_cm(chunks, closed)):
            resp = await proxy._stream_response(
                _make_request(), "http://mock/api/generate", b"{}",
                done_fn=lambda: done_calls.append(1),
                routing_meta=dict(self.ROUTING),
            )
            assert resp.status_code == 200
            assert unquote(resp.headers["X-Model-Requested"]) == self.NAME
            body = b"".join([chunk async for chunk in resp.body_iterator])

        assert body == chunks[0]
        assert done_calls == [1]
        assert closed == [1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name", ["qwen3:14b", "hf.co/org/model-GGUF:Q4_K_M", "my model (test)"],
    )
    async def test_printable_ascii_names_pass_through_unchanged(self, name: str):
        proxy = OllamaProxy(BrokerConfig())
        upstream = MagicMock()
        upstream.json.return_value = {"response": "ok", "done": True}
        upstream.status_code = 200
        proxy._http = MagicMock()
        proxy._http.post = AsyncMock(return_value=upstream)

        result = await proxy._forward_response(
            _make_request(), "http://mock/api/generate", b"{}",
            model=name, path="/api/generate", tier=PriorityTier.AGENT,
            routing_meta={"requested": name, "routed": name, "reason": "complexity-simple"},
        )

        assert result.headers["X-Model-Requested"] == name

    @pytest.mark.asyncio
    async def test_a_percent_sign_is_escaped_so_the_value_decodes_exactly(self):
        from urllib.parse import unquote

        proxy = OllamaProxy(BrokerConfig())
        upstream = MagicMock()
        upstream.json.return_value = {"response": "ok", "done": True}
        upstream.status_code = 200
        proxy._http = MagicMock()
        proxy._http.post = AsyncMock(return_value=upstream)

        result = await proxy._forward_response(
            _make_request(), "http://mock/api/generate", b"{}",
            model="m", path="/api/generate", tier=PriorityTier.AGENT,
            routing_meta={"requested": "a%41", "routed": "m", "reason": "complexity-simple"},
        )

        assert unquote(result.headers["X-Model-Requested"]) == "a%41"


class TestSweptRequests:
    """A grant event set by the queue sweeper is a rejection, not a grant.

    Before this, sweeping a stale request set the same event a real grant
    uses, so the proxy forwarded to Ollama (incrementing in-flight
    counters) for a request the scheduler never intended to run.
    """

    @pytest.mark.asyncio
    async def test_swept_grant_returns_504_and_does_not_forward(self):
        async def sweeping_enqueue(queued: QueuedRequest):
            event = asyncio.Event()
            event.swept = True  # type: ignore[attr-defined]
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=sweeping_enqueue)

        post_mock = AsyncMock()
        with patch.object(proxy._http, "post", post_mock), \
             patch.object(proxy._http, "stream", MagicMock()) as stream_mock:
            req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
            resp = await proxy.handle_request(req)

        assert resp.status_code == 504
        assert "swept" in json.loads(bytes(resp.body)).get("error", "")
        post_mock.assert_not_called()
        stream_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_genuine_grant_still_forwards(self):
        """An event without the swept marker behaves exactly as before."""
        async def granting_enqueue(queued: QueuedRequest):
            event = asyncio.Event()
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=granting_enqueue)

        mock_resp = httpx.Response(200, json={"response": "ok", "done": True},
                                   request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock_resp):
            req = _make_request(body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}')
            resp = await proxy.handle_request(req)

        assert resp.status_code == 200


class TestFastShedThrottlesCaller:
    """Review finding (2026-07-02): the NH-2 fast-shed must apply the same
    admission coupling as the preload funnel — a client that ignores
    Retry-After and hot-retries the latched model gets its rate-limit bucket
    drained, not a faster failure loop."""

    @pytest.mark.asyncio
    async def test_latched_fast_shed_throttles_caller(self):
        async def fake_enqueue(queued: QueuedRequest):
            raise AssertionError("latched request must never be enqueued")

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=fake_enqueue)
        proxy._latch_retry_after_fn = (
            lambda model: 4.0 if model == "qwen3:14b" else None
        )

        limiter = MagicMock()
        limiter._get_client_ip.return_value = "203.0.113.9"
        with patch("bastion.proxy.find_rate_limiter", return_value=limiter):
            req = _make_request(
                body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}'
            )
            resp = await proxy.handle_request(req)

        assert resp.status_code == 503
        limiter.throttle.assert_called_once_with("203.0.113.9", "qwen3:14b")


class TestRejectedGrants:
    """A grant event set by ``_dispatch_error_cleanup`` is a rejection, not a
    grant: dispatch FAILED, so forwarding would hit Ollama (and increment
    in-flight counters) for a request the scheduler could not dispatch —
    the same unmarked-grant class as the swept-request bug."""

    @pytest.mark.asyncio
    async def test_rejected_grant_returns_502_and_does_not_forward(self):
        async def rejecting_enqueue(queued: QueuedRequest):
            event = asyncio.Event()
            event.rejected = "dispatch_error"  # type: ignore[attr-defined]
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=rejecting_enqueue)

        post_mock = AsyncMock()
        with patch.object(proxy._http, "post", post_mock), \
             patch.object(proxy._http, "stream", MagicMock()) as stream_mock:
            req = _make_request(
                body=b'{"model": "qwen3:14b", "prompt": "hi", "stream": false}'
            )
            resp = await proxy.handle_request(req)

        assert resp.status_code == 502
        assert "dispatch" in json.loads(bytes(resp.body)).get("error", "")
        post_mock.assert_not_called()
        stream_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_model_over_the_whole_budget_gets_a_clear_503(self):
        """Retrying cannot help, so the answer must not read as a transient 502."""
        async def rejecting_enqueue(queued: QueuedRequest):
            event = asyncio.Event()
            event.rejected = "exceeds_vram_budget"  # type: ignore[attr-defined]
            event.set()
            return event, lambda: None, lambda: None

        proxy = OllamaProxy(BrokerConfig(), enqueue_fn=rejecting_enqueue)

        post_mock = AsyncMock()
        with patch.object(proxy._http, "post", post_mock):
            req = _make_request(
                body=b'{"model": "huge:70b", "prompt": "hi", "stream": false}'
            )
            resp = await proxy.handle_request(req)

        body = json.loads(bytes(resp.body))
        assert resp.status_code == 503
        assert body["reason_code"] == "vram_budget_exceeded"
        assert "huge:70b" in body["error"]
        post_mock.assert_not_called()
