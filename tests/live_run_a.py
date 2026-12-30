"""A real broker process with a stand-in for Ollama behind it.

For tests of what a program on the other end of a socket gets. The broker runs as
its own process, on free ports, with its own home folder and an environment built
from nothing, so neither this machine's Ollama nor its settings can take part.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

SRC = Path(__file__).resolve().parent.parent / "src"

# What stands in for nvidia-smi: a card with room that is cool, or one that has gone.
_CARDS = {
    "good": """case "$1" in
  --query-gpu=name,memory.total,power.limit) echo "Stand-in Card, 32000, 450" ;;
  --query-gpu=name) echo "Stand-in Card" ;;
  --query-gpu=temperature.gpu*)
    echo "40, 1000, 31000, 32000, 50, 0, 0, 300, 300, 400, 30, 40, 4, 4, 16, 16, 450" ;;
esac
""",
    "lost": "echo 'No devices were found' >&2\nexit 6\n",
}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class StandInOllama:
    """Answers the routes the broker uses. ``answer`` decides what a prompt gets."""

    def __init__(self, *models: str, port: int | None = None) -> None:
        self.port = port or free_port()
        self.models = models or ("small:1b",)
        self.loaded: set[str] = set()
        self.prompts: list[dict[str, Any]] = []
        self.answer: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]] = self.good_answer
        self.silent = False  # takes a call and never answers it
        self.pause = 0.0  # seconds between the head of an answer to a POST and its body
        self._server: ThreadingHTTPServer | None = None

    @staticmethod
    def good_answer(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = f"answer to {call.get('prompt') or call.get('messages')}"
        return 200, {
            "model": call.get("model"), "response": text, "done": True,
            "message": {"role": "assistant", "content": text},
            "prompt_eval_count": 1, "eval_count": 1,
        }

    def start(self) -> StandInOllama:
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                pass

            def reply(self, status: int, body: dict[str, Any], pause: float = 0.0) -> None:
                raw = json.dumps(body).encode() + b"\n"
                # The broker may have hung up by now, which is what some tests are about.
                with suppress(OSError):
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    time.sleep(pause)
                    self.wfile.write(raw)

            def sent(self) -> bytes:
                if "Content-Length" in self.headers:
                    return self.rfile.read(int(self.headers["Content-Length"]))
                body = b""  # the broker passes an import on in chunks
                while size := int(self.rfile.readline(), 16):
                    body += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
                return body

            def do_GET(self) -> None:  # noqa: N802
                if stand_in.silent:
                    time.sleep(60)
                elif self.path == "/api/tags":
                    self.reply(200, {
                        "models": [{"name": name, "size": 10**9} for name in stand_in.models],
                    })
                elif self.path == "/api/ps":
                    self.reply(200, {"models": [
                        {"name": name, "size": 10**9, "size_vram": 10**9}
                        for name in sorted(stand_in.loaded)
                    ]})
                else:
                    self.reply(200, {"status": "Ollama is running"})

            def do_POST(self) -> None:  # noqa: N802
                call = json.loads(self.sent())
                if call.get("keep_alive") == 0:
                    stand_in.loaded.discard(call["model"])
                    self.reply(200, {"done": True})
                    return
                stand_in.prompts.append(call)
                status, body = stand_in.answer(call)
                if status < 400:
                    stand_in.loaded.add(call["model"])
                self.reply(status, body, stand_in.pause)

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class LiveBroker:
    """``python -m bastion`` on a free port, in front of ``ollama_port``."""

    def __init__(
        self, folder: Path, ollama_port: int, *, config: dict[str, Any] | None = None,
        env: dict[str, str] | None = None, args: tuple[str, ...] = (),
        command: list[str] | None = None, cwd: Path | None = None, umask: int = -1,
        card: str = "good",
    ) -> None:
        self.port = free_port()
        self.home = folder / "home"
        self.data = self.home / "data"
        (self.home / "config").mkdir(parents=True, exist_ok=True)
        settings: dict[str, Any] = {
            "ollama": {"host": "127.0.0.1", "port": ollama_port},
            "server": {"host": "127.0.0.1", "port": self.port},
            "scheduler": {
                "cooldown_seconds": 0.0,
                "swap_rate_warn_threshold": 1000, "swap_rate_critical_threshold": 1000,
                "swap_brake": {"min_spacing_seconds": 0.0, "bucket_capacity": 100.0},
            },
        }
        for section, values in (config or {}).items():
            settings.setdefault(section, {}).update(values)
        config_file = self.home / "config" / "broker.yaml"
        config_file.write_text(yaml.safe_dump(settings))
        self._log_file = folder / f"broker-{self.port}.log"
        programs = folder / "bin"
        programs.mkdir(exist_ok=True)
        (programs / "nvidia-smi").write_text(f"#!/bin/sh\n{_CARDS[card]}")
        (programs / "nvidia-smi").chmod(0o755)
        with self._log_file.open("wb") as log:
            self.process = subprocess.Popen(
                [*(command or [sys.executable, "-m", "bastion"]), "--config", str(config_file),
                 *args],
                stdout=log, stderr=log, cwd=cwd or self.home, umask=umask,
                env={
                    "PATH": str(programs), "HOME": str(self.home),
                    "PYTHONPATH": str(SRC), "BASTION_DATA_DIR": str(self.data),
                    "BASTION_CONFIG_DIR": str(config_file.parent), **(env or {}),
                },
            )

    def __enter__(self) -> LiveBroker:
        try:
            self.wait_until(self._is_up)
        except AssertionError:
            self.stop()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def _is_up(self) -> bool:
        if self.process.poll() is not None:
            raise AssertionError(f"the broker ended by itself:\n{self.log}")
        try:
            return self.get("/broker/livez")[0] in (200, 401)  # 401: up, and wants a key
        except OSError:
            return False

    def wait_until(self, true: Callable[[], bool], seconds: float = 30.0) -> None:
        end = time.monotonic() + seconds
        while not true():
            assert time.monotonic() < end, f"it did not happen in {seconds:.0f} s:\n{self.log}"
            time.sleep(0.05)

    @property
    def log(self) -> str:
        return self._log_file.read_text(errors="replace")

    def get(self, path: str, timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
        return self._ask(path, None, timeout)

    def post(
        self, path: str, body: dict[str, Any], timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        return self._ask(path, body, timeout)

    def _ask(
        self, path: str, body: dict[str, Any] | None, timeout: float,
    ) -> tuple[int, dict[str, Any]]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        # No handler for proxies: the environment of the test run must not matter.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as answer:
                status, raw = answer.status, answer.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {"raw": raw.decode(errors="replace")}
