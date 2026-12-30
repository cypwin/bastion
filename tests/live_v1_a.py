"""A real broker between a real client and a stand-in for Ollama, over real sockets.

The broker is its own process, started the way a user starts it. The stand-in keeps
the models it has "loaded", writes down every request it gets and when a model goes,
and sends a stream piece by piece: the next piece leaves only when the test says so.
That shows on the client's side whether an answer was held back on the way.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import yaml

import bastion

GB = 1024 ** 3


class StandInOllama:
    """The part of Ollama these tests need, with the state it would have."""

    def __init__(self) -> None:
        self.installed: dict[str, float] = {}  # name -> GB in the file and on the card
        self.loaded: list[str] = []
        self.events: list[str] = []
        self.requests: list[tuple[str, str, Any]] = []
        self.pieces: list[bytes] = []  # what a /v1 passthrough route streams
        self.kind = "text/event-stream"
        self.status = 200
        self.breaks_off = False
        self.next_piece = threading.Semaphore(0)
        self.client_left = threading.Event()
        self.lists_models = True
        handler = type("Handler", (_Handler,), {"ollama": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def bodies(self, path: str) -> list[Any]:
        """What arrived on ``path``, in order."""
        return [body for _, at, body in self.requests if at == path]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ollama: StandInOllama

    def log_message(self, *args: Any) -> None:
        """Say nothing: the test output is for the tests."""

    def do_GET(self) -> None:
        o = self.ollama
        if self.path == "/api/tags":
            if not o.lists_models:
                return self._json(500, {"error": "no list today"})
            return self._json(200, {"models": [
                {"name": name, "model": name, "size": int(gb * GB)}
                for name, gb in o.installed.items()
            ]})
        if self.path == "/api/ps":
            soon = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
            return self._json(200, {"models": [
                {"name": name, "model": name, "size": int(o.installed[name] * GB),
                 "size_vram": int(o.installed[name] * GB), "expires_at": soon}
                for name in o.loaded
            ]})
        return self._json(200, {})

    def do_POST(self) -> None:
        o = self.ollama
        raw = self._body()
        body = json.loads(raw) if raw else {}
        o.requests.append(("POST", self.path, body))
        body = {key.lower(): value for key, value in body.items()}  # as Ollama reads it
        model = body.get("model", "")
        if self.path.startswith("/v1/"):
            return self._stream()
        if " " in model or model.endswith(":"):
            return self._json(400, {"error": "invalid model name"})
        if model not in o.installed:
            return self._json(404, {"error": f"model '{model}' not found"})
        if self.path == "/api/show":
            return self._json(200, {"parameters": ""})
        nothing_asked = not body.get("prompt") and not body.get("messages")
        if nothing_asked and body.get("keep_alive") in (0, "0", "0s"):
            if model in o.loaded:
                o.loaded.remove(model)
                o.events.append(f"unload {model}")
            return self._json(200, {"model": model, "done": True, "done_reason": "unload"})
        if model not in o.loaded:
            o.loaded.append(model)
            o.events.append(f"load {model}")
        return self._json(200, {
            "model": model, "response": "hi", "embeddings": [[0.1]],
            "message": {"role": "assistant", "content": "hi"},
            "done": True, "done_reason": "stop",
        })

    def _body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            pieces = []
            while size := int(self.rfile.readline().split(b";")[0], 16):
                pieces.append(self.rfile.read(size))
                self.rfile.readline()
            self.rfile.readline()
            return b"".join(pieces)
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _json(self, status: int, answer: Any) -> None:
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream(self) -> None:
        o = self.ollama
        self.send_response(o.status)
        self.send_header("Content-Type", o.kind)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.close_connection = True
        try:
            for number, piece in enumerate(o.pieces):
                if number:
                    while not o.next_piece.acquire(timeout=0.05):
                        # Notices a client that has gone, as Ollama does.
                        self.connection.setblocking(False)
                        try:
                            if self.connection.recv(1, socket.MSG_PEEK) == b"":
                                raise ConnectionResetError
                        except BlockingIOError:
                            pass
                        finally:
                            self.connection.setblocking(True)
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                self.wfile.flush()
            if not o.breaks_off:
                self.wfile.write(b"0\r\n\r\n")
        except OSError:
            o.client_left.set()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def running_broker(
    ollama: StandInOllama, folder: Path, **sections: Any,
) -> Iterator[httpx.Client]:
    """A broker process in front of ``ollama``; yields a client that talks to it.

    It sees no graphics card and none of the user's settings, so it decides the same
    way on every machine. ``sections`` are added to its config file.
    """
    port = _free_port()
    config: dict[str, Any] = {
        "server": {"host": "127.0.0.1", "port": port},
        "ollama": {"host": "127.0.0.1", "port": ollama.port},
        "gpu": {"total_vram_gb": 24.0, "headroom_gb": 2.0},
        "scheduler": {
            "cooldown_seconds": 0.0,
            "swap_rate_warn_threshold": 1000, "swap_rate_critical_threshold": 1000,
            "swap_brake": {"min_spacing_seconds": 0.0, "bucket_capacity": 1000.0},
        },
        **sections,
    }
    file = folder / "broker.yaml"
    file.write_text(yaml.safe_dump(config))
    no_tools = folder / "bin"
    no_tools.mkdir()
    env = {
        "PATH": str(no_tools), "HOME": str(folder), "XDG_DATA_HOME": str(folder / "data"),
        "XDG_CONFIG_HOME": str(folder / "config"),
        "PYTHONPATH": str(Path(bastion.__file__).resolve().parents[1]),
    }
    log = folder / "broker.log"
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "bastion", "--config", str(file)],
            env=env, cwd=folder, stdout=out, stderr=subprocess.STDOUT,
        )
        client = httpx.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False,
        )
        try:
            _wait_until_up(client, process, log)
            yield client
        finally:
            client.close()
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _wait_until_up(client: httpx.Client, process: subprocess.Popen[bytes], log: Path) -> None:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline and process.poll() is None:
        try:
            if client.get("/broker/livez").status_code == 200:
                return
        except httpx.TransportError:
            time.sleep(0.05)
    raise AssertionError(f"the broker did not start:{os.linesep}{log.read_text()[-3000:]}")
