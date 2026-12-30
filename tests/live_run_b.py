"""A real broker on a real port, in front of a stand-in Ollama that keeps a diary.

What a client does to a connection (hangs up, stops reading, is cut off by a stop)
can't be shown with a mocked request: the server, three middleware layers and the
HTTP client all have a part in it. Both servers here listen on loopback ports.

``LiveBroker`` runs the broker inside the test process, so a test can shorten one of
its limits. ``BrokerProcess`` runs ``python -m bastion``, for stops and restarts.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import uvicorn
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

# What stands in for nvidia-smi, if a test wants one: a cool card with room.
_CARD = """case "$1" in
  --query-gpu=name,memory.total,power.limit) echo "Stand-in Card, 32000, 450" ;;
  --query-gpu=name) echo "Stand-in Card" ;;
  --query-gpu=temperature.gpu*)
    echo "40, 1000, 31000, 32000, 50, 0, 0, 300, 300, 400, 30, 40, 4, 4, 16, 16, 450" ;;
esac
"""

SRC = Path(__file__).resolve().parent.parent / "src"

# No pause that belongs to another test's subject.
QUICK_SCHEDULER: dict[str, Any] = {
    "cooldown_seconds": 0.0,
    "swap_rate_warn_cooldown_seconds": 0.0, "swap_rate_critical_cooldown_seconds": 0.0,
    "swap_brake": {"min_spacing_seconds": 0.0, "bucket_capacity": 100.0},
}


_APP_STATE = (
    "_proxy", "_vram_tracker", "_vram_manager", "_queue", "_scheduler", "_a2a_handler",
    "_a2a_http_client", "_config", "_process_monitor", "_inflight_lock",
    "_thrashing_detector", "_correlation_engine", "_contention_detector",
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_until(true: Callable[[], Any], timeout: float = 10.0, what: str = "") -> Any:
    """Poll until *true* says so; the answer it gave."""
    end = time.monotonic() + timeout
    while True:
        answer = true()
        if answer:
            return answer
        assert time.monotonic() < end, f"waited {timeout:.0f} s for {what or true}"
        time.sleep(0.02)


class FakeOllama:
    """Loads, answers and unloads on paper. A client that leaves ends its work.

    A request says in ``options`` how long it takes (``take_s``), how many chunks it
    streams (``chunks``) and how much padding each one carries (``pad``).
    """

    def __init__(self) -> None:
        self.load_s = 0.0
        self.vram_gb = 1.0
        self.installed = ["a:1b", "b:1b", "c:1b", "d:1b"]
        self.remote: set[str] = set()  # those that run on somebody else's machine
        self.only_embeds: set[str] = set()  # these refuse to generate, like an embedding model
        self.resident: dict[str, float] = {}
        self.num_ctx: dict[str, int | None] = {}  # what each resident model was loaded with
        self.keeps_nothing = False  # as with a keep_alive that has run out
        self.says_num_ctx = True  # an older Ollama leaves it out
        self.busy: dict[str, int] = {}
        self.diary: list[tuple[str, str, float]] = []
        self.app = FastAPI()
        self.app.get("/api/tags")(self._tags)
        self.app.get("/api/ps")(self._ps)
        self.app.post("/api/generate")(self._generate)
        self.app.post("/api/chat")(self._generate)

    # What the tests read -------------------------------------------------------

    def note(self, what: str, name: str) -> None:
        self.diary.append((what, name, time.monotonic()))

    def names(self, what: str) -> list[str]:
        return [name for kind, name, _ in self.diary if kind == what]

    def when(self, what: str, name: str) -> float:
        return next(at for kind, who, at in self.diary if (kind, who) == (what, name))

    # The routes ----------------------------------------------------------------

    async def _tags(self) -> dict:
        return {"models": [
            {"name": n, "size": 384, "remote_host": "https://ollama.com:443"} if n in self.remote
            else {"name": n, "size": 1 << 30} for n in self.installed
        ]}

    async def _ps(self) -> dict:
        size = int(self.vram_gb * (1 << 30))
        return {"models": [
            {"name": n, "size": size, "size_vram": size, "expires_at": None,
             **({"context_length": self.num_ctx.get(n)} if self.says_num_ctx else {})}
            for n in self.resident
        ]}

    async def _load(self, model: str, num_ctx: int | None) -> None:
        # Like the real one, it loads a model anew for another context size.
        if model not in self.resident or self.num_ctx[model] != num_ctx:
            self.note("load", model)
            self.num_ctx[model] = num_ctx
            await asyncio.sleep(self.load_s)
            self.resident[model] = time.monotonic()

    async def _generate(self, request: Request) -> Any:
        body = await request.json()
        model, prompt = body["model"].lower(), str(body.get("prompt", ""))
        options = body.get("options") or {}
        if body.get("keep_alive") == 0 and not prompt:
            self.note("unload while busy" if self.busy.get(model) else "unload", model)
            self.resident.pop(model, None)
            return {"done": True}
        if model not in self.installed:
            return JSONResponse({"error": f"model '{model}' not found"}, 404)
        if model in self.only_embeds:
            return JSONResponse({"error": f'"{model}" does not support generate'}, 400)
        if not prompt and model in self.resident:
            self.note("kept warm", model)
        num_ctx = options.get("num_ctx")
        take_s, chunks = float(options.get("take_s", 0.0)), int(options.get("chunks", 1))
        if not body.get("stream", True):
            return await self._unless_gone(request, self._answer(model, prompt, take_s, num_ctx))
        # Like the real one, it sends the status together with the first piece.
        pad = int(options.get("pad", 0))
        pieces = self._stream(model, prompt, take_s, chunks, pad, num_ctx)
        first = await self._unless_gone(request, anext(pieces))
        return StreamingResponse(
            self._chained(first, pieces), media_type="application/x-ndjson",
        )

    async def _unless_gone(self, request: Request, work: Any) -> Any:
        task = asyncio.ensure_future(work)
        while not task.done():
            if await request.is_disconnected():
                task.cancel()
            await asyncio.wait({task}, timeout=0.02)
        return {"done": True} if task.cancelled() else task.result()

    async def _chained(self, first: Any, rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async with contextlib.aclosing(rest):  # type: ignore[type-var]
            if isinstance(first, bytes):
                yield first
                async for piece in rest:
                    yield piece

    @contextlib.contextmanager
    def _working(self, model: str, prompt: str) -> Iterator[None]:
        self.busy[model] = self.busy.get(model, 0) + 1
        if prompt:
            self.note("start", prompt)
        try:
            yield
        except BaseException:
            self.note("dropped", prompt)
            raise
        finally:
            self.busy[model] -= 1
            if self.keeps_nothing:
                self.resident.pop(model, None)
        if prompt:
            self.note("end", prompt)

    async def _answer(
        self, model: str, prompt: str, take_s: float, num_ctx: int | None,
    ) -> dict:
        with self._working(model, prompt):
            await self._load(model, num_ctx)
            if prompt:
                await asyncio.sleep(take_s)
        return {"model": model, "response": f"answer to {prompt}", "done": True, "eval_count": 5}

    async def _stream(
        self, model: str, prompt: str, take_s: float, chunks: int, pad: int,
        num_ctx: int | None,
    ) -> AsyncIterator[bytes]:
        with self._working(model, prompt):
            await self._load(model, num_ctx)
            for _ in range(chunks):
                await asyncio.sleep(take_s / chunks)
                line = {"model": model, "response": "x" * max(1, pad), "done": False}
                yield json.dumps(line).encode() + b"\n"
            yield json.dumps({"model": model, "response": "", "done": True}).encode() + b"\n"


class _Client:
    """How a test talks to the broker."""

    port: int

    def ask(
        self, method: str, path: str, body: Any = None, timeout: float = 20.0,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        """One request on a connection of its own: status, body, headers."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(
                method, path, None if body is None else json.dumps(body),
                {"content-type": "application/json", "connection": "close", **(headers or {})},
            )
            resp = conn.getresponse()
            raw = resp.read()
            try:
                answer = json.loads(raw)
            except ValueError:
                answer = raw.decode()
            return resp.status, answer, {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()

    def post(self, path: str, body: Any = None, timeout: float = 20.0) -> tuple[int, Any]:
        status, answer, _ = self.ask("POST", path, body, timeout)
        return status, answer

    def get(self, path: str) -> Any:
        return self.ask("GET", path)[1]

    def generate(self, model: str, prompt: str, *, stream: bool = False, **options: Any) -> dict:
        """The body of a generate request."""
        return {"model": model, "prompt": prompt, "stream": stream, "options": options}

    def open(
        self, path: str, body: Any = None, method: str = "POST", buffer: int = 4096,
    ) -> socket.socket:
        """Send a request and keep the socket: read from it, leave it, or close it."""
        raw = b"" if body is None else json.dumps(body).encode()
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
        sock.settimeout(20)
        sock.connect(("127.0.0.1", self.port))
        sock.sendall(
            f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\n\r\n".encode() + raw
        )
        return sock

    def later(self, path: str, body: Any = None, timeout: float = 60.0) -> _Pending:
        """The same as :meth:`post`, on a thread of its own."""
        return _Pending(lambda: self.post(path, body, timeout))

    def status(self) -> dict:
        return self.get("/broker/status")

    def inflight(self) -> dict[str, int]:
        return self.status()["inflight_models"]


class _Pending:
    """An answer that is still to come, and how long it took."""

    def __init__(self, call: Callable[[], Any]) -> None:
        self.answer: Any = None
        self.error: Exception | None = None
        self.took = 0.0

        def run() -> None:
            began = time.monotonic()
            try:
                self.answer = call()
            except Exception as exc:  # noqa: BLE001 - the test looks at it
                self.error = exc
            self.took = time.monotonic() - began

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def result(self, timeout: float = 30.0) -> Any:
        self._thread.join(timeout)
        assert not self._thread.is_alive(), f"no answer after {timeout:.0f} s"
        if self.error is not None:
            raise self.error
        return self.answer


class _Serving:
    """uvicorn servers on a loop and a thread of their own."""

    def __init__(self, *servers: uvicorn.Server) -> None:
        self._servers = servers
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        for server in servers:
            wait_until(lambda s=server: s.started, what="a server to start")

    def _run(self) -> None:
        async def main() -> None:
            await asyncio.gather(*(server.serve() for server in self._servers))

        asyncio.run(main())

    def stop(self, *, at_once: bool = False) -> None:
        for server in self._servers:
            server.should_exit = True
            server.force_exit = at_once
        self._thread.join(15)
        assert not self._thread.is_alive(), "a server did not stop"


def _server(app: Any, port: int) -> uvicorn.Server:
    return uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", timeout_graceful_shutdown=3,
    ))


def _without_proxies(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if not k.lower().endswith("_proxy")}


class LiveBroker(_Client):
    """The broker app and its stand-in Ollama, in this process."""

    def __init__(self, monkeypatch: Any, data: Path, **config: Any) -> None:
        import bastion.server as server_mod
        from bastion.models import BrokerConfig

        for name in set(os.environ) - set(_without_proxies(dict(os.environ))):
            monkeypatch.delenv(name)
        monkeypatch.setenv("BASTION_DATA_DIR", str(data))
        self.ollama = FakeOllama()
        self.port, ollama_port = free_port(), free_port()
        config.setdefault("scheduler", QUICK_SCHEDULER)
        config.setdefault("gpu", {"total_vram_gb": 24})
        self.config = BrokerConfig(
            ollama={"host": "127.0.0.1", "port": ollama_port},
            server={"host": "127.0.0.1", "port": self.port}, **config,
        )
        # The app keeps its state on the module. This one starts clean and leaves no trace.
        for name in _APP_STATE:
            monkeypatch.setattr(server_mod, name, None)
        server_mod._recent_requests.clear()
        self._ollama_serving = _Serving(_server(self.ollama.app, ollama_port))
        self._serving = _Serving(_server(server_mod.create_app(self.config), self.port))

    def close(self) -> None:
        self._serving.stop()
        self._ollama_serving.stop()


class BrokerProcess(_Client):
    """``python -m bastion`` as its own process, in front of a stand-in Ollama."""

    def __init__(
        self, data: Path, *, two_port: bool = False, card_answers_after: float | None = None,
        **config: Any,
    ) -> None:
        self.ollama = FakeOllama()
        self.port, ollama_port = free_port(), free_port()
        self.admin_port = free_port() if two_port else self.port
        config.setdefault("scheduler", QUICK_SCHEDULER)
        config.setdefault("gpu", {"total_vram_gb": 24})
        data.mkdir(parents=True, exist_ok=True)
        tools = data / "empty"
        tools.mkdir()
        if card_answers_after is not None:
            (tools / "nvidia-smi").write_text(
                f"#!/bin/sh\n/bin/sleep {card_answers_after}\n{_CARD}",
            )
            (tools / "nvidia-smi").chmod(0o755)
        (data / "broker.yaml").write_text(yaml.safe_dump({
            "ollama": {"host": "127.0.0.1", "port": ollama_port},
            "server": {"host": "127.0.0.1", "port": self.port}, **config,
        }))
        env = {
            k: v for k, v in _without_proxies(dict(os.environ)).items()
            if not k.startswith("BASTION_")
        }
        env.update(
            PYTHONPATH=str(SRC), HOME=str(data), BASTION_DATA_DIR=str(data / "data"),
            BASTION_CONFIG_DIR=str(data / "config"), BASTION_GIT_SHA="test",
            PATH=str(tools),  # no nvidia-smi but the stand-in: this machine's is not asked
        )
        self._ollama_port = ollama_port
        self._ollama_serving = _Serving(_server(self.ollama.app, ollama_port))
        self.log_path = data / "broker.log"
        args = ["--admin-port", str(self.admin_port)] if two_port else []
        with self.log_path.open("a") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "bastion", "--config", str(data / "broker.yaml"), *args],
                env=env, cwd=data, stdout=log, stderr=subprocess.STDOUT,
            )
        wait_until(self.is_up, 30, "the broker to start")

    def is_up(self) -> bool:
        assert self.process.poll() is None, self.log
        with contextlib.suppress(OSError, http.client.HTTPException):
            up = self.admin("GET", "/broker/livez", timeout=2)[0] == 200
            # With two ports, the other one opens later.
            return up and self.ask("GET", "/", timeout=2)[0] == 200
        return False

    @property
    def log(self) -> str:
        return self.log_path.read_text()

    def admin(self, method: str, path: str, **kw: Any) -> tuple[int, Any, dict[str, str]]:
        """A request to the port that carries ``/broker/*``."""
        other = _Client()
        other.port = self.admin_port
        return other.ask(method, path, **kw)

    def status(self) -> dict:
        return self.admin("GET", "/broker/status")[1]

    def stop(self, sig: signal.Signals = signal.SIGTERM, timeout: float = 30.0) -> float:
        """Send the signal and wait for the end; how long that took."""
        began = time.monotonic()
        self.process.send_signal(sig)
        self.process.wait(timeout)
        return time.monotonic() - began

    def ollama_goes(self) -> None:
        """As when it is killed: its answers break off, and its models are gone."""
        self._ollama_serving.stop(at_once=True)
        self.ollama.resident.clear()

    def ollama_comes_back(self) -> None:
        self._ollama_serving = _Serving(_server(self.ollama.app, self._ollama_port))

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(10)
        self._ollama_serving.stop()
