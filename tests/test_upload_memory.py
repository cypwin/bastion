"""What the broker holds in memory while a request body arrives.

Ollama's own client sends a model file with ``POST /api/blobs/sha256:…``. The
broker streamed only ``PUT``, which no Ollama client uses, so importing a model
through it read the whole file into memory, gigabytes on the process that is
there to keep the machine alive. A body that did not say its length was also read
to its end before the size limit was looked at, once for a metrics label and once
more by the proxy.

These tests drive the real ``create_app()`` with bodies sent in pieces, and count
how many pieces the broker has taken in. No network.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from starlette.requests import ClientDisconnect, Request

import bastion.server as server
from bastion.management_gate import ENV_VAR
from bastion.models import BrokerConfig, CircuitBreakerConfig
from bastion.proxy import OllamaProxy

BLOB = "/api/blobs/sha256:" + "a" * 64
PIECE = b"x" * 1024
FACTORIES = [server.create_app, server.create_proxy_app]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(ENV_VAR, raising=False)
    saved = server._proxy
    yield
    server._proxy = saved


class _Wire(httpx.AsyncBaseTransport):
    """Stands in for Ollama: takes the body piece by piece and answers."""

    def __init__(
        self, status: int = 201, answer: bytes = b"", *, stops_after: int | None = None,
        kind: str = "application/json",
    ) -> None:
        self.stops_after = stops_after
        self.kind = kind
        self.closed = 0
        self.status = status
        self.answer = answer
        self.pieces = 0
        self.requests: list[httpx.Request] = []
        self.on_piece: Any = lambda: None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert isinstance(request.stream, httpx.AsyncByteStream)
        before = self.pieces
        async for piece in request.stream:
            if piece:
                self.pieces += 1
                self.on_piece()
            if self.stops_after is not None and self.pieces - before >= self.stops_after:
                raise httpx.WriteError("connection reset", request=request)
        return httpx.Response(
            self.status, stream=_Answer(self), headers={"content-type": self.kind},
        )


class _Answer(httpx.AsyncByteStream):
    """Ollama's answer; ``b"!"`` in it means that the connection breaks there."""

    def __init__(self, wire: _Wire) -> None:
        self.wire = wire

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for line in self.wire.answer.splitlines(keepends=True):
            if line == b"!":
                raise httpx.ReadError("connection lost")
            yield line

    async def aclose(self) -> None:
        self.wire.closed += 1


class _Client:
    """Sends a body in pieces, the way uvicorn hands it over, and keeps the answer."""

    def __init__(self, pieces: list[bytes], *, leaves_after: int | None = None) -> None:
        self.pieces = pieces
        self.taken = 0
        self.leaves_after = leaves_after
        self.status: int | None = None
        self.body = b""

    async def receive(self) -> dict[str, Any]:
        if self.leaves_after is not None and self.taken >= self.leaves_after:
            return {"type": "http.disconnect"}
        if self.taken < len(self.pieces):
            piece = self.pieces[self.taken]
            self.taken += 1
            return {
                "type": "http.request", "body": piece,
                "more_body": self.taken < len(self.pieces),
            }
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")


def _app(
    factory: Any, wire: _Wire, config: BrokerConfig | None = None,
) -> tuple[Any, OllamaProxy]:
    config = config or BrokerConfig()
    app = factory(config)
    proxy = OllamaProxy(config)
    proxy._http = httpx.AsyncClient(transport=wire)
    server._proxy = proxy
    return app, proxy


async def _call(
    app: Any, client: _Client, method: str, path: str, *, length: int | None = None,
    chunked: bool = False,
) -> None:
    headers = [(b"host", b"127.0.0.1:11434"), (b"content-type", b"application/json")]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    if chunked:
        headers.append((b"transfer-encoding", b"chunked"))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 11434),
    }
    await asyncio.wait_for(app(scope, client.receive, client.send), timeout=10)


# ── A model file is passed on as it comes in ────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize("says_length", [True, False], ids=["with length", "no length"])
async def test_a_model_file_is_never_held_in_memory(
    factory: Any, method: str, says_length: bool,
) -> None:
    """At no time has the broker taken in more than a piece or two it has not sent on."""
    client = _Client([PIECE] * 200)
    wire = _Wire()
    held: list[int] = []
    wire.on_piece = lambda: held.append(client.taken - wire.pieces)
    app, _proxy = _app(factory, wire)
    await _call(app, client, method, BLOB, length=200 * 1024 if says_length else None)
    assert wire.pieces == 200, "the whole file has to arrive"
    assert max(held) <= 2
    assert client.status == 201


@pytest.mark.asyncio
async def test_a_create_order_is_streamed_too() -> None:
    """/api/create has no size limit either, so it must not be collected first."""
    client = _Client([b'{"model":"x",', *[PIECE] * 100])
    wire = _Wire(200, b'{"status":"success"}\n')
    held: list[int] = []
    wire.on_piece = lambda: held.append(client.taken - wire.pieces)
    app, _proxy = _app(server.create_app, wire)
    await _call(app, client, "POST", "/api/create")
    assert max(held) <= 2
    assert (client.status, client.body) == (200, b'{"status":"success"}\n')


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 201, 400, 500])
async def test_the_answer_to_an_upload_keeps_its_status(status: int) -> None:
    """A file that arrived damaged is a 400. Told 200, the client goes on without it."""
    wire = _Wire(status, b'{"error":"digest mismatch"}' if status >= 400 else b"")
    app, _proxy = _app(server.create_app, wire)
    client = _Client([PIECE])
    await _call(app, client, "POST", BLOB, length=1024)
    assert client.status == status
    assert client.body == wire.answer


@pytest.mark.asyncio
async def test_an_upload_with_no_ollama_behind_it_is_a_502() -> None:
    class _Gone(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

    app, proxy = _app(server.create_app, _Gone())  # type: ignore[arg-type]
    client = _Client([PIECE])
    await _call(app, client, "POST", BLOB, length=1024)
    assert client.status == 502
    assert "unavailable" in json.loads(client.body)["error"]
    assert proxy.circuit_breaker is not None
    assert proxy.circuit_breaker._consecutive_failures == 1


@pytest.mark.asyncio
async def test_a_client_that_leaves_mid_upload_is_not_ollamas_fault() -> None:
    """Three cancelled imports must not trip the circuit breaker for everyone."""
    config = BrokerConfig(circuit_breaker=CircuitBreakerConfig(failure_threshold=1))
    app, proxy = _app(server.create_app, _Wire(), config)
    client = _Client([PIECE] * 10, leaves_after=3)
    try:
        await _call(app, client, "POST", BLOB, length=10 * 1024)
    except ClientDisconnect:
        pytest.fail("the disconnect must be handled, not raised")
    assert proxy.circuit_breaker is not None
    assert proxy.circuit_breaker.state == "closed"


@pytest.mark.asyncio
async def test_an_upload_that_ollama_cuts_short_does_not_block_everyone() -> None:
    """It stops listening when it has the file already. That is no sign of being down."""
    config = BrokerConfig(circuit_breaker=CircuitBreakerConfig(failure_threshold=2))
    app, proxy = _app(server.create_app, _Wire(stops_after=3), config)
    for _ in range(4):
        client = _Client([PIECE] * 10)
        await _call(app, client, "POST", BLOB, length=10 * 1024)
        assert client.status == 502
        assert "before all of it was sent" in json.loads(client.body)["error"]
    assert proxy.circuit_breaker is not None
    assert proxy.circuit_breaker.state == "closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/create", BLOB])
async def test_an_ollama_that_dies_after_the_whole_upload_is_down(path: str) -> None:
    """Nothing was left to send, so it did not hang up on an upload it had no use for."""
    class _Dies(_Wire):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await super().handle_async_request(request)
            raise httpx.RemoteProtocolError("Server disconnected", request=request)

    wire = _Dies()
    app, proxy = _app(server.create_app, wire)
    client = _Client([PIECE] * 3)
    await _call(app, client, "POST", path)
    assert wire.pieces == 3
    assert client.status == 502
    assert "unavailable" in json.loads(client.body)["error"]
    assert proxy.circuit_breaker is not None
    assert proxy.circuit_breaker._consecutive_failures == 1


@pytest.mark.asyncio
async def test_an_answer_nobody_takes_still_frees_the_connection() -> None:
    """The client left before the first byte of the answer, so its body never runs."""
    wire = _Wire(200, b'{"status":"success"}\n')
    _application, proxy = _app(server.create_app, wire)
    client = _Client([b"{}"])

    async def gone(_message: Any) -> None:
        raise OSError("the client left")

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "method": "POST",
        "path": "/api/create", "query_string": b"", "headers": [], "client": ("127.0.0.1", 1),
    }
    response = await proxy.handle_request(Request(scope, client.receive))
    assert wire.closed == 0
    with pytest.raises(ClientDisconnect):
        await response(scope, client.receive, gone)
    assert wire.closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "failures"), [(b"{}\n", 0), (b'{"status":"writing"}\n!', 1)],
    ids=["whole", "broken off"],
)
async def test_the_connection_to_ollama_is_closed_after_the_answer(
    answer: bytes, failures: int,
) -> None:
    wire = _Wire(200, answer, kind="application/x-ndjson; charset=utf-8")
    app, proxy = _app(server.create_app, wire)
    seen: list[dict[bytes, bytes]] = []
    client = _Client([b"{}"])
    keep = client.send

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            seen.append(dict(message["headers"]))
        await keep(message)

    client.send = send  # type: ignore[method-assign]
    await _call(app, client, "POST", "/api/create")
    assert wire.closed == 1
    assert seen[0][b"content-type"] == b"application/x-ndjson; charset=utf-8"
    assert proxy.circuit_breaker is not None
    assert proxy.circuit_breaker._consecutive_failures == failures


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exempt", "path"),
    [
        ("/api/chat", "/api/chat"), ("/api/", "/api/generate"),
        ("/v1/", "/v1/chat/completions"), ("/", "/api/embed"),
    ],
)
async def test_a_route_without_a_size_limit_still_waits_in_line(exempt: str, path: str) -> None:
    """The limit is one thing, the queue another. Streamed, it would go around both."""
    config = _small_limit()
    config.proxy.body_limit_exempt_paths = {exempt}
    wire = _Wire(200, b'{"done":true}')
    app, proxy = _app(server.create_app, wire, config)
    queued: list[str] = []

    async def enqueue(request: Any) -> Any:
        queued.append(request.endpoint)
        granted = asyncio.Event()
        granted.set()
        return granted, lambda: None, lambda: None

    proxy._enqueue_fn = enqueue
    body = json.dumps({
        "model": "x", "stream": False, "messages": [], "input": "x", "prompt": "y" * 9000,
    }).encode()
    client = _Client([body])
    await _call(app, client, "POST", path, length=len(body))
    assert client.status == 200
    assert len(queued) == 1


# ── A body that does not say how long it is ─────────────────────────────


def _small_limit() -> BrokerConfig:
    config = BrokerConfig()
    config.proxy.max_request_body_bytes = 4 * 1024
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize(
    "path", ["/api/generate", "/api/show", "/v1/chat/completions", "/v1/messages"],
)
async def test_a_body_with_no_length_is_cut_off_at_the_limit(factory: Any, path: str) -> None:
    client = _Client([PIECE] * 100)
    wire = _Wire()
    app, _proxy = _app(factory, wire, _small_limit())
    await _call(app, client, "POST", path)
    assert client.status == 413
    assert b"too large" in client.body
    assert client.taken <= 6, "the rest of it must stay unread"
    assert wire.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [("DELETE", "/api/create"), ("GET", BLOB), ("HEAD", BLOB), ("DELETE", BLOB)],
)
async def test_only_an_upload_may_be_larger_than_the_limit(method: str, path: str) -> None:
    """No other call on these routes carries a file."""
    client = _Client([PIECE] * 100)
    wire = _Wire()
    app, _proxy = _app(server.create_app, wire, _small_limit())
    await _call(app, client, method, path, chunked=True)
    assert client.status == 413
    assert client.taken <= 6
    assert wire.requests == []


@pytest.mark.asyncio
async def test_a_chunked_body_is_counted_whatever_length_it_claims() -> None:
    """Chunked encoding wins over Content-Length, so the claim says nothing."""
    client = _Client([PIECE] * 100)
    wire = _Wire()
    app, _proxy = _app(server.create_app, wire, _small_limit())
    await _call(app, client, "POST", "/api/generate", length=5, chunked=True)
    assert client.status == 413
    assert client.taken <= 6
    assert wire.requests == []


@pytest.mark.asyncio
async def test_control_a_small_body_with_no_length_goes_through() -> None:
    body = json.dumps({"model": "x", "prompt": "hi", "stream": False}).encode()
    client = _Client([body[:10], body[10:]])
    wire = _Wire(200, b'{"response":"ok","done":true}')
    app, _proxy = _app(server.create_app, wire, _small_limit())
    await _call(app, client, "POST", "/api/generate")
    assert client.status == 200
    assert len(wire.requests) == 1


# ── The metrics label, without a second copy of the body ────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize(
    ("path", "body", "label"),
    [
        ("/api/generate", b'{"model":"qwen3","stream":false}', "qwen3:latest"),
        ("/api/show", b'{"model":"llama3.1:8b"}', "llama3.1:8b"),
        ("/api/show", b"not json", None),
        ("/api/show", b"[1, 2]", None),
        ("/api/show", b'{"model": 5}', None),
        ("/api/show", b"", None),
        ("/api/show", b"[" * 100_000, None),
        ("/v1/chat/completions", b'{"model":"qwen3","messages":[]}', None),
    ],
)
async def test_requests_are_counted_under_their_model(
    factory: Any, path: str, body: bytes, label: str | None,
) -> None:
    app, _proxy = _app(factory, _Wire(200, b'{"done":true}'))
    client = _Client([body])
    with patch("bastion.middleware.record_request") as recorded:
        await _call(app, client, "POST", path, length=len(body))
    assert recorded.call_args.kwargs["model"] == label


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [BLOB, "/api/delete", "/api/generate"])
async def test_the_metrics_middleware_never_reads_a_body(path: str) -> None:
    """It runs before the token gate and before the size limit."""
    from bastion.middleware import MetricsMiddleware

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    client = _Client([PIECE] * 10)
    await _call(MetricsMiddleware(app), client, "POST", path, length=10 * 1024)
    assert client.status == 204
    assert client.taken == 0
