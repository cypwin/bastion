"""Stand-ins for the card and for Ollama, for tests that run the real command.

The command runs the way a stranger runs it: in its own process, in its own folder, with
real sockets. Only the card and Ollama are played, because a test machine has neither.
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
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import bastion

# The package under test, wherever it was imported from.
SOURCE = Path(bastion.__file__).resolve().parents[1]
GB = 1024**3

# File sizes as `ollama list` gives them for the usual downloads.
LLAMA_8B = 4_920_753_328  # 4.6 GB: books 5.7 GB
QWEN_8B = 5_225_388_164  # 4.9 GB: books 6.1 GB
QWEN_14B = 9_276_198_565  # 8.6 GB: books 10.8 GB
NOMIC = 274_302_450  # nomic-embed-text, 0.3 GB: books 0.3 GB


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Ollama:
    """What the stand-in has installed, and what it was sent."""

    def __init__(self, models: Mapping[str, int | dict[str, Any]]) -> None:
        self.tags = [
            {"name": name, "model": name, **(about if isinstance(about, dict) else {"size": about})}
            for name, about in models.items()
        ]
        self.show: dict[str, dict[str, Any]] = {}
        self.loaded: list[dict[str, Any]] = []
        self.keeps_models_loaded = False  # True: a model that was used stays in /api/ps
        self.received: list[tuple[str, dict[str, Any]]] = []
        self.port = 0

    def sent_to(self, path: str) -> list[dict[str, Any]]:
        return [body for where, body in self.received if where == path]

    def use(self, name: str, keep_alive: Any) -> None:
        """Load a model, or unload it for ``keep_alive: 0``. It takes a fifth more than its file."""
        name = name if ":" in name else f"{name}:latest"
        others = [model for model in self.loaded if model["name"] != name]
        size = next((tag["size"] for tag in self.tags if tag["name"] == name), 0) * 6 // 5
        used = {"name": name, "model": name, "size": size, "size_vram": size}
        self.loaded = others if keep_alive == 0 else [*others, used]


@contextmanager
def ollama(
    models: Mapping[str, int | dict[str, Any]] | None = None, port: int = 0,
) -> Iterator[Ollama]:
    """A real HTTP server that answers the routes BASTION uses, on a free port."""
    state = Ollama(models or {})

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, body: Any, status: int = 200) -> None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response_only(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 — the base class names it
            routes = {
                "/": "Ollama is running",
                "/api/tags": {"models": state.tags},
                "/api/ps": {"models": state.loaded},
            }
            if self.path in routes:
                self._answer(routes[self.path])
            else:
                self._answer("404 page not found", 404)

        def do_POST(self) -> None:  # noqa: N802
            sent = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            state.received.append((self.path, sent))
            if self.path == "/api/show":
                self._answer(state.show.get(str(sent.get("model")), {}))
            else:
                if state.keeps_models_loaded and sent.get("model"):
                    state.use(sent["model"], sent.get("keep_alive"))
                self._answer({"model": sent.get("model"), "response": "ok", "done": True})

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    state.port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


_NVIDIA_SMI = """#!{python} -IS
import sys
card = {card!r}
for argument in sys.argv[1:]:
    if argument.startswith("--query-gpu="):
        wanted = argument.split("=", 1)[1].split(",")
        print(", ".join(str(card.get(column, "[N/A]")) for column in wanted))
"""


def card(
    folder: Path, name: str = "NVIDIA GeForce RTX 4060", total_mb: int = 8188,
    used_mb: int = 600, power_limit_w: float = 115.0, silent_about: Collection[str] = (),
) -> Path:
    """A folder for PATH with an nvidia-smi that reports this card.

    It answers ``[N/A]`` for the columns that begin with a word in *silent_about*.
    """
    where = folder / "card"
    where.mkdir(parents=True, exist_ok=True)
    smi = where / "nvidia-smi"
    said = {
        "name": name, "driver_version": "580.1",
        "memory.total": total_mb, "memory.used": used_mb, "memory.free": total_mb - used_mb,
        "temperature.gpu": 41, "power.draw": 12.5, "power.limit": power_limit_w,
        "utilization.gpu": 0,
    }
    said = {column: value for column, value in said.items()
            if column.split(".")[0] not in silent_about}
    smi.write_text(_NVIDIA_SMI.format(python=sys.executable, card=said))
    smi.chmod(0o755)
    return where


def lost_card(folder: Path) -> Path:
    """A folder for PATH with an nvidia-smi that can't reach its card."""
    where = folder / "card"
    where.mkdir(parents=True, exist_ok=True)
    smi = where / "nvidia-smi"
    smi.write_text(
        "#!/bin/sh\n"
        "echo 'Unable to determine the device handle for GPU0: Unknown Error'\n"
        "exit 15\n",
    )
    smi.chmod(0o755)
    return where


def environment(home: Path, path: Path | None = None, **more: str) -> dict[str, str]:
    """A stranger's environment: no BASTION variable set, and no program found by chance."""
    empty = home / "no-programs"
    empty.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": str(path or empty), "HOME": str(home), "PYTHONPATH": str(SOURCE),
        "BASTION_CONFIG_DIR": str(home / "config"), "BASTION_DATA_DIR": str(home / "data"),
        **more,
    }


def run(
    home: Path, *arguments: str, path: Path | None = None, module: str = "bastion",
    timeout: float = 60, **more: str,
) -> subprocess.CompletedProcess[str]:
    """Run ``bastion`` (or another module) to its end."""
    return subprocess.run(
        [sys.executable, "-m", module, *arguments], cwd=home,
        env=environment(home, path, **more), capture_output=True, text=True, timeout=timeout,
        check=False,
    )


def ask(
    port: int, path: str, body: dict[str, Any] | None = None, timeout: float = 30,
) -> tuple[int, Any]:
    """One request to a server on this machine, with its status and its JSON."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with opener.open(request, timeout=timeout) as answer:
            status, text = int(answer.status), answer.read().decode()
    except urllib.error.HTTPError as refused:
        status, text = refused.code, refused.read().decode()
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


@contextmanager
def broker(
    home: Path, port: int, *arguments: str, path: Path | None = None, **more: str,
) -> Iterator[subprocess.Popen[bytes]]:
    """A running broker, up and answering. It is stopped at the end if it still runs."""
    log = home / "broker.log"
    with log.open("ab") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "bastion", "--port", str(port), *arguments], cwd=home,
            env=environment(home, path, **more), stdout=out, stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if ask(port, "/broker/livez", timeout=2)[0] in (200, 401):  # 401: it wants a key
                    break
            except OSError:
                pass
            if process.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"the broker did not come up:\n{log.read_text()}")
            time.sleep(0.1)
        yield process
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.kill(process.pid, signal.SIGKILL)
                process.wait()
