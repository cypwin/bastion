"""A stand-in Ollama and a broker, both on real sockets.

For what only shows on the wire: a header with a byte outside ASCII, a doubled
slash, a status line, a body's exact bytes. The stand-in sends what a test tells
it to and keeps what it was sent. The broker is the real app under uvicorn,
without its start-up work, so no graphics card and no real Ollama is needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import uvicorn

import bastion.server as server
from bastion.models import BrokerConfig, OllamaConfig
from bastion.proxy import OllamaProxy

JSON = "application/json; charset=utf-8"


@dataclass
class Request:
    """One request as it arrived at the stand-in."""

    method: str
    target: str
    headers: list[tuple[bytes, bytes]]
    body: bytes

    def values(self, name: str) -> list[bytes]:
        return [v for k, v in self.headers if k.lower() == name.lower().encode()]


@dataclass
class Answer:
    """What the stand-in sends back; a float among the pieces is a pause."""

    status: int = 200
    body: bytes | list[bytes | float] = b"{}"
    kind: str = JSON
    headers: dict[str, str] = field(default_factory=dict)
    after: float = 0.0  # seconds before the status line


@dataclass
class Reply:
    """What a client got back."""

    status: int
    headers: dict[str, str]
    body: bytes


async def _read_message(
    reader: asyncio.StreamReader, *, no_body: bool = False,
) -> tuple[bytes, list[tuple[bytes, bytes]], bytes]:
    head = await reader.readuntil(b"\r\n\r\n")
    first, *lines = head[:-4].split(b"\r\n")
    headers = [(k, v.strip()) for k, _, v in (line.partition(b":") for line in lines)]
    named = {k.lower(): v for k, v in headers}
    if no_body:
        return first, headers, b""
    if named.get(b"transfer-encoding", b"").lower() == b"chunked":
        body = b""
        while size := int((await reader.readline()).strip() or b"0", 16):
            body += await reader.readexactly(size)
            await reader.readline()
        await reader.readline()
        return first, headers, body
    if b"content-length" in named:
        return first, headers, await reader.readexactly(int(named[b"content-length"]))
    return first, headers, b""


class StandIn:
    """In Ollama's place: ``answer`` is asked once for each request."""

    def __init__(self, answer: Callable[[Request], Answer]) -> None:
        self.answer = answer
        self.requests: list[Request] = []
        self.hung_up = asyncio.Event()  # the broker closed before the answer began
        self.port = 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            first, headers, body = await _read_message(reader)
            method, target, _ = first.decode("latin-1").split(" ")
            request = Request(method, target, headers, body)
            self.requests.append(request)
            answer = self.answer(request)
            pieces = [answer.body] if isinstance(answer.body, bytes) else answer.body
            whole = isinstance(answer.body, bytes)
            if answer.after:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(reader.read(1), answer.after)
                    self.hung_up.set()
                    return
            lines = [f"HTTP/1.1 {answer.status} X", "Connection: close"]
            if answer.kind:
                lines.append(f"Content-Type: {answer.kind}")
            if whole:
                lines.append(f"Content-Length: {len(pieces[0])}")
            lines += [f"{k}: {v}" for k, v in answer.headers.items()]
            writer.write("\r\n".join([*lines, "", ""]).encode("latin-1"))
            for piece in [] if method == "HEAD" else pieces:
                if isinstance(piece, bytes):
                    writer.write(piece)
                    await writer.drain()
                else:
                    await asyncio.sleep(piece)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the broker hung up
        finally:
            writer.close()


@asynccontextmanager
async def stand_in(answer: Callable[[Request], Answer]) -> AsyncIterator[StandIn]:
    ollama = StandIn(answer)
    listener = await asyncio.start_server(ollama._serve, "127.0.0.1", 0)
    ollama.port = listener.sockets[0].getsockname()[1]
    try:
        yield ollama
    finally:
        listener.close()


@asynccontextmanager
async def broker(
    ollama_port: int, config: BrokerConfig | None = None,
    factory: Callable[[BrokerConfig], Any] = server.create_app,
) -> AsyncIterator[int]:
    """The real app under uvicorn; gives its port. The proxy has no scheduler."""
    config = config or BrokerConfig()
    config.ollama = OllamaConfig(host="127.0.0.1", port=ollama_port)
    saved = server._proxy, server._config
    app = factory(config)
    proxy = server._proxy = OllamaProxy(config)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    running = uvicorn.Server(uvicorn.Config(
        app, lifespan="off", log_config=None, access_log=False, ws="none",
        timeout_graceful_shutdown=5,  # a failed test may leave a connection open
    ))
    task = asyncio.create_task(running.serve(sockets=[listener]))
    try:
        while not running.started:
            await asyncio.sleep(0.01)
        yield listener.getsockname()[1]
    finally:
        running.should_exit = True
        await task
        await proxy.close()
        server._proxy, server._config = saved


async def call(
    port: int, method: str, target: str, body: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Reply:
    """Send exactly these bytes and read the whole answer."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [
        f"{method} {target} HTTP/1.1".encode("latin-1"),
        b"Host: 127.0.0.1:%d" % port, b"Connection: close",
        b"Content-Length: %d" % len(body),
        *(k + b": " + v for k, v in headers or []),
    ]
    try:
        writer.write(b"\r\n".join([*lines, b"", body]))
        first, got, answer = await asyncio.wait_for(
            _read_message(reader, no_body=method == "HEAD"), 15,
        )
    finally:
        writer.close()
    return Reply(
        int(first.split()[1]),
        {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in got}, answer,
    )
