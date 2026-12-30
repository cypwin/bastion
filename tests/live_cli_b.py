"""A broker in its own process, with stand-ins for Ollama and for nvidia-smi.

For what a mock can't show: a broker started the way a user starts it, with a config
file, a command line, real sockets and a log. Nothing here touches a real card or a
real Ollama.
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
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

import bastion

# The code under test, wherever this run imports it from.
SOURCE = Path(bastion.__file__).resolve().parents[1]

_SMI = """#!/bin/sh
for arg in "$@"; do
  case "$arg" in --query-gpu=*) wanted=${arg#--query-gpu=} ;; esac
done
[ -n "$wanted" ] || exit 0
if [ "$wanted" = name ]; then
  read -r failures < "NAME_FAILURES"
  [ "$failures" -eq 0 ] || { echo $((failures - 1)) > "NAME_FAILURES"; exit 9; }
fi
line=""
IFS=,
for field in $wanted; do
  case "$field" in
    name) value="Stand-in GPU" ;;
    driver_version) value="1.0" ;;
    temperature.gpu) read -r value < "TEMPERATURE" ;;
    memory.total) value=24576 ;;
    memory.used) value=500 ;;
    memory.free) value=24076 ;;
    power.limit) value=300.00 ;;
    power.draw) value=60.00 ;;
    *) value="[N/A]" ;;
  esac
  line="$line${line:+, }$value"
done
echo "$line"
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class StandInCard:
    """An ``nvidia-smi`` that reports whatever temperature it was last given."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder / "stand-in-bin"
        self.folder.mkdir(parents=True)
        self._temperature = folder / "temperature"
        self.set_temperature(45)
        self._name_failures = folder / "name-failures"
        self.fail_name_queries(0)
        program = self.folder / "nvidia-smi"
        program.write_text(
            _SMI.replace("TEMPERATURE", str(self._temperature))
            .replace("NAME_FAILURES", str(self._name_failures)),
        )
        program.chmod(0o755)

    def set_temperature(self, celsius: int) -> None:
        # In one step: a reader must never meet an empty file.
        fresh = self._temperature.with_suffix(".new")
        fresh.write_text(f"{celsius}\n")
        fresh.replace(self._temperature)

    def fail_name_queries(self, times: int) -> None:
        """Give no answer the next times someone asks for the card's name alone."""
        self._name_failures.write_text(f"{times}\n")


class StandInOllama:
    """Holds models in "memory" and counts real loads, as Ollama does."""

    def __init__(self, models: dict[str, int], load_seconds: float = 0.0) -> None:
        self.models = models
        self.load_seconds = load_seconds
        self.loaded: list[str] = []
        self.loads: list[tuple[float, str]] = []
        self.keeps_models = False  # an Ollama that ignores a request to unload
        self.only_embed: set[str] = set()  # models that write no text
        # An answer to give in place of loading a model: status and error, or None.
        self.fails: Callable[[str], tuple[int, str] | None] = lambda _name: None
        self.running = 0
        self.most_running = 0
        self.on_change: Callable[[], None] = lambda: None
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802 — the base class names it
                self._answer(outer._get(self.path))

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self._answer(outer._post(self.path, json.loads(body or b"{}")))

            def _answer(self, answer: tuple[int, Any]) -> None:
                status, content = answer
                data = content.encode() if isinstance(content, str) else (
                    json.dumps(content).encode())
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.send_header(
                    "Content-Type",
                    "text/plain" if isinstance(content, str) else "application/json",
                )
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> StandInOllama:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def _entries(self, names: list[str]) -> dict[str, Any]:
        return {"models": [
            {"name": n, "model": n, "size": self.models[n], "size_vram": self.models[n],
             "details": {}} for n in names
        ]}

    def _get(self, path: str) -> tuple[int, Any]:
        if path == "/":
            return 200, "Ollama is running"
        if path == "/api/tags":
            return 200, self._entries(list(self.models))
        if path == "/api/ps":
            with self._lock:
                return 200, self._entries(list(self.loaded))
        if path == "/api/version":
            return 200, {"version": "0.0.0"}
        return 404, {"error": "not found"}

    def _post(self, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        if path == "/api/show":
            able = "embedding" if body.get("model") in self.only_embed else "completion"
            return 200, {"parameters": "", "capabilities": [able]}
        name = body.get("model", "")
        if name not in self.models:
            return 404, {"error": f"model '{name}' not found"}
        if name in self.only_embed:
            return 400, {"error": f'"{name}" does not support generate'}
        if body.get("keep_alive") == 0 and not body.get("prompt"):
            with self._lock:
                if name in self.loaded and not self.keeps_models:
                    self.loaded.remove(name)
            self.on_change()
            return 200, {"model": name, "response": "", "done": True, "done_reason": "unload"}
        if (failure := self.fails(name)) is not None:
            return failure[0], {"error": failure[1]}
        with self._lock:
            self.running += 1
            self.most_running = max(self.most_running, self.running)
            cold = name not in self.loaded
            if cold:
                self.loaded.append(name)
                self.loads.append((time.monotonic(), name))
        if cold:
            time.sleep(self.load_seconds)
            self.on_change()
        with self._lock:
            self.running -= 1
        return 200, {
            "model": name, "response": "Hello.", "done": True, "eval_count": 3,
            "total_duration": 1000, "load_duration": 1000,
        }


def environment(
    home: Path, card: StandInCard | None = None, ollama_port: int | None = None, **more: str,
) -> dict[str, str]:
    """A user's environment with its own home, and no way out through a proxy.

    The broker is always pointed away from the port where a real Ollama may listen.
    """
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("BASTION_", "XDG_")) and not key.lower().endswith("_proxy")
    }
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(SOURCE)
    env["BASTION_OLLAMA_PORT"] = str(ollama_port or free_port())
    if card is not None:
        env["PATH"] = f"{card.folder}{os.pathsep}{env['PATH']}"
    env.update(more)
    return env


class Broker:
    """What a test needs of a running broker: its address, its log, its answers."""

    def __init__(self, port: int, log: Path) -> None:
        self.url = f"http://127.0.0.1:{port}"
        self._log = log

    def log(self) -> str:
        return self._log.read_text(encoding="utf-8")

    def get(self, path: str) -> Any:
        return self._ask(urllib.request.Request(self.url + path))

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._ask(urllib.request.Request(
            self.url + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        ))

    @staticmethod
    def _ask(request: urllib.request.Request) -> Any:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=30) as answer:
            return json.loads(answer.read())


@contextmanager
def broker(
    tmp_path: Path, env: dict[str, str], config: dict[str, Any] | None,
    *arguments: str,
) -> Iterator[Broker]:
    """Start ``python -m bastion`` and stop it again. ``config=None``: no config file."""
    port = free_port()
    log = tmp_path / "broker.log"
    where = tmp_path / "started-here"  # a folder without a config of its own
    where.mkdir(exist_ok=True)
    command = [sys.executable, "-m", "bastion", "--port", str(port), *arguments]
    if config is not None:
        path = tmp_path / "broker.yaml"
        path.write_text(yaml.safe_dump(config))
        command += ["--config", str(path)]
    with log.open("w") as out:
        process = subprocess.Popen(command, cwd=where, env=env, stdout=out, stderr=out)
        try:
            running = Broker(port, log)
            _wait_until_up(process, running)
            yield running
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def _wait_until_up(process: subprocess.Popen[bytes], running: Broker) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        try:
            running.get("/broker/status")
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"the broker did not come up:\n{running.log()}")
