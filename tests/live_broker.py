"""A real broker process beside a stand-in Ollama, for tests that need both on sockets.

Nothing here is a mock of BASTION: the broker is started the way a user starts it,
and every request crosses a real port. Only Ollama and the graphics card are made up.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
START_SECONDS = 30.0
GIB = 1024**3


class StandInOllama(ThreadingHTTPServer):
    """Answers what BASTION and a client ask of Ollama, and remembers every request."""

    daemon_threads = True

    def __init__(self, models: dict[str, float]) -> None:
        super().__init__(("127.0.0.1", 0), _OllamaHandler)
        self.models = {name: int(size_gb * GIB) for name, size_gb in models.items()}
        self.loaded: set[str] = set()
        self.kept: set[str] = set()  # asked for with keep_alive -1
        self.in_ram: set[str] = set()  # these take no memory on the card
        self.seen: list[tuple[str, str, dict[str, Any]]] = []

    @property
    def port(self) -> int:
        return int(self.server_address[1])


class _OllamaHandler(BaseHTTPRequestHandler):
    server: StandInOllama

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _answer(self, body: bytes, kind: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 — the base class names it
        self.server.seen.append(("GET", self.path, {}))
        names = {"/api/tags": self.server.models, "/api/ps": self.server.loaded}.get(self.path)
        if names is None:
            self._answer(b"Ollama is running", "text/plain")
            return
        self._answer(json.dumps({"models": [
            {"name": name, "model": name, "size": self.server.models[name],
             "size_vram": 0 if name in self.server.in_ram else self.server.models[name],
             # Ollama gives a model that it never unloads a time centuries away.
             **({"expires_at": "2318-01-01T00:00:00Z"} if name in self.server.kept else {})}
            for name in list(names)
        ]}).encode())

    def do_POST(self) -> None:  # noqa: N802
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(("POST", self.path, asked))
        if self.path == "/api/generate" and asked.get("keep_alive") == 0:
            self.server.loaded.discard(asked["model"])
        elif self.path == "/api/generate":
            self.server.loaded.add(asked["model"])
            if asked.get("keep_alive") == -1:
                self.server.kept.add(asked["model"])
        self._answer(json.dumps(
            {"model": asked.get("model"), "response": "a stand-in answer", "done": True}
        ).encode())


@contextmanager
def stand_in_ollama(models: dict[str, float]) -> Iterator[StandInOllama]:
    """A stand-in Ollama on a free port. *models* gives each model's size in GB."""
    server = StandInOllama(models)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def made_up_card(folder: Path, *, readable: bool = True, total_mb: int = 24564) -> Path:
    """Put an ``nvidia-smi`` for a cool, nearly empty card into *folder*, or one that fails."""
    folder.mkdir(parents=True, exist_ok=True)
    tool = folder / "nvidia-smi"
    tool.write_text(f"""#!{sys.executable}
import sys
if not {readable}:
    sys.exit("Unable to determine the device handle for GPU 0000:01:00.0: Unknown Error")
card = {{"name": "NVIDIA GeForce RTX 4090", "driver_version": "570.00",
        "temperature.gpu": "41", "memory.used": "700", "memory.free": "{total_mb - 700}",
        "memory.total": "{total_mb}", "power.draw": "35.0", "power.limit": "450.0"}}
for word in sys.argv[1:]:
    if word.startswith("--query-gpu="):
        print(", ".join(card.get(field, "[N/A]") for field in word[12:].split(",")))
""")
    tool.chmod(0o755)
    return folder


def clean_environment(home: Path, card: Path) -> dict[str, str]:
    """This process's environment without anything that would steer a broker."""
    steering = ("BASTION_", "XDG_", "OLLAMA_", "PYTHON")
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith(steering) and not name.lower().endswith("_proxy")
    }
    return {
        **env, "HOME": str(home), "PATH": f"{card}{os.pathsep}{env['PATH']}",
        "PYTHONPATH": str(REPO / "src"),
    }


def ask(
    url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """One request on a real socket; the status and the text of the answer."""
    request = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(), headers=headers or {},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=30) as answer:
            return int(answer.status), answer.read().decode()
    except urllib.error.HTTPError as refusal:
        return refusal.code, refusal.read().decode()


@dataclass
class LiveBroker:
    url: str
    admin_url: str
    log: Path

    def last_words(self) -> str:
        return "\n".join(self.log.read_text().splitlines()[-40:])


@contextmanager
def running(
    command: list[str], *, port: int, home: Path, card: Path, admin_port: int | None = None,
    env: dict[str, str] | None = None,
) -> Iterator[LiveBroker]:
    """Run *command*, wait until a broker answers, and stop it the way Ctrl+C does."""
    log = home.parent / f"{home.name}-broker.log"
    live = LiveBroker(
        f"http://127.0.0.1:{port}", f"http://127.0.0.1:{admin_port or port}", log,
    )
    with log.open("w") as out:
        # A session of its own, so that the signal reaches a shell and its child alike.
        process = subprocess.Popen(
            command, cwd=home, env={**clean_environment(home, card), **(env or {})},
            stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
        )
    try:
        deadline = time.monotonic() + START_SECONDS
        while True:
            assert process.poll() is None, f"the broker ended by itself:\n{live.last_words()}"
            assert time.monotonic() < deadline, f"the broker never answered:\n{live.last_words()}"
            try:
                ask(f"{live.admin_url}/broker/livez")
                break  # any answer will do: a broker that wants a key says 401
            except OSError:
                time.sleep(0.1)
        yield live
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGINT)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise AssertionError(f"Ctrl+C did not stop it:\n{live.last_words()}") from None
