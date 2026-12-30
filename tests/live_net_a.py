"""A real broker on a real socket, in front of a stand-in Ollama.

For tests about what a client can send: the request goes through uvicorn, every
middleware, the queue and the scheduler, and the stand-in records what came out at
the other end. The stand-in refuses a foreign ``Origin`` before it does anything,
as Ollama does, so a test can tell which of the two said no.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import uvicorn

from bastion.models import (
    BrokerConfig,
    GPUConfig,
    ModelInfo,
    OllamaConfig,
    SchedulerConfig,
    ServerConfig,
    SwapBrakeConfig,
)
from bastion.server import create_app

GB = 1024**3
# Two models that do not fit beside each other on the card of `live_config`.
SIZES = {"big:20b": 20, "other:7b": 7}


@dataclass
class Seen:
    """One request as it reached the stand-in."""

    method: str
    path: str
    headers: dict[str, str]
    body: dict[str, Any]


@dataclass
class StandInOllama:
    port: int = 0
    loaded: list[str] = field(default_factory=list)
    seen: list[Seen] = field(default_factory=list)
    unloaded: list[str] = field(default_factory=list)

    def asked(self, path: str) -> list[Seen]:
        return [one for one in self.seen if one.path == path]

    def answer(self, one: Seen) -> tuple[int, dict[str, Any]]:
        self.seen.append(one)
        origin = one.headers.get("origin")
        if origin and not origin.startswith(("http://localhost", "http://127.0.0.1", "app://")):
            return 403, {}
        if one.path == "/api/ps":
            return 200, {"models": [
                {"name": n, "model": n, "size": SIZES[n] * GB, "size_vram": SIZES[n] * GB}
                for n in self.loaded
            ]}
        if one.path == "/api/tags":
            return 200, {"models": [
                {"name": n, "model": n, "size": size * GB} for n, size in SIZES.items()
            ]}
        if one.path in ("/api/generate", "/api/chat"):
            if one.method != "POST":
                return 405, {"error": "method not allowed"}
            model = one.body.get("model")
            if not model:
                return 400, {"error": "model is required"}
            if one.body.get("keep_alive") == 0:
                self.unloaded.append(model)
                if model in self.loaded:
                    self.loaded.remove(model)
            elif model not in self.loaded:
                self.loaded.append(model)
            return 200, {"model": model, "response": "hi", "done": True}
        return 200, {}


@contextmanager
def stand_in_ollama(*loaded: str) -> Iterator[StandInOllama]:
    ollama = StandInOllama(loaded=list(loaded))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _answer(self) -> None:
            if "chunked" in self.headers.get("Transfer-Encoding", ""):
                raw = b""
                while size := int(self.rfile.readline(), 16):
                    raw += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
            else:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {}
            headers: dict[str, str] = {}
            for name, value in self.headers.items():  # one sent twice is one list
                before = headers.get(name.lower())
                headers[name.lower()] = value if before is None else f"{before}, {value}"
            status, answer = ollama.answer(
                Seen(self.command, self.path.split("?")[0], headers, body)
            )
            out = json.dumps(answer).encode() + b"\n"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(out)

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = _answer  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    ollama.port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield ollama
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def live_config(ollama: StandInOllama, **changes: Any) -> BrokerConfig:
    """A broker for a 24 GB card that holds one of the two models at a time."""
    config = BrokerConfig(
        ollama=OllamaConfig(host="127.0.0.1", port=ollama.port),
        server=ServerConfig(host="127.0.0.1", port=0),
        gpu=GPUConfig(total_vram_gb=24.0, headroom_gb=1.0, hardware_margin_gb=1.0),
        # No waiting between loads, so a test sees a swap at once.
        scheduler=SchedulerConfig(
            cooldown_seconds=0.0, residency_cache_ttl_seconds=0.0,
            swap_brake=SwapBrakeConfig(min_spacing_seconds=0.0, refill_per_minute=6000.0),
        ),
        models={name: ModelInfo(vram_gb=size) for name, size in SIZES.items()},
    )
    return config.model_copy(update=changes)


@contextmanager
def running_broker(
    config: BrokerConfig, factory: Callable[[BrokerConfig], Any] = create_app,
) -> Iterator[httpx.Client]:
    """Serve the app on the address its config names; yields a client on loopback."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((config.server.host, 0))
    config.server.port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        factory(config), log_level="warning", ws="none",
    ))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the broker did not start"
            time.sleep(0.02)
        with httpx.Client(
            base_url=f"http://127.0.0.1:{config.server.port}", timeout=30, trust_env=False,
        ) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(20)
        sock.close()
