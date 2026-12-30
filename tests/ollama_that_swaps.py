"""A broker process, a stand-in Ollama that loads and drops models, and the card they share.

Real sockets on both sides. The stand-in keeps a model for its ``keep_alive``, takes a
moment to load one and to let one go, and lists a model until it is really gone, as
Ollama does. It writes down when each load began and how many ran at once, and it keeps
the figures its ``nvidia-smi`` shows. So a test can compare what the broker says with
what happened to the card.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import yaml

import bastion

GB = 1024 ** 3
TOO_LONG = "a prompt longer than the context"  # gets a 400 from the model
_NEVER_SET = 0.0  # as the end of a model's time: Ollama then lists it as ending now

# A broker whose wall clock another program can set: it is off by what the file says.
_CLOCK_THAT_CAN_BE_SET = """
import pathlib, runpy, sys, time
file, real = pathlib.Path(sys.argv.pop(1)), time.time
time.time = lambda: real() + float(file.read_text())
sys.argv[0] = "bastion"
runpy.run_module("bastion", run_name="__main__")
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Ollama:
    """``models`` gives the size of each installed model, in GB."""

    def __init__(self, folder: Path, card_gb: float = 24.0, **models: float) -> None:
        self.folder = folder
        self.card_gb = card_gb
        self.sizes = {name.replace("__", ":"): gb for name, gb in models.items()}
        self.keep_alive = 300.0  # OLLAMA_KEEP_ALIVE, in seconds
        self.load_seconds = 0.05
        self.unload_seconds = 0.05  # it is still listed meanwhile
        self.answer_seconds = 0.0
        self.says_on_card: dict[str, float] = {}  # a size_vram that is not the truth
        self.in_ram: dict[str, float] = {}  # how much of a model runs from RAM
        self.remote: set[str] = set()  # run on somebody else's machine
        self.only_embeds: set[str] = set()  # refused with a 400 for anything else
        self.breaks = False  # a model gives a 500 for its answer, once it is loaded
        self.hides_busy_models = False  # from its list, as it sometimes does
        self.lists_ends = True  # when each model's time is up; an old Ollama does not say
        self.loads: list[tuple[float, str]] = []  # when each load began, and of what
        self.answers: list[tuple[float, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.most_loads_at_once = 0
        self._loading = 0
        self._loaded: dict[str, float] = {}  # name -> when it goes, in wall time
        self._stays: dict[str, float] = {}  # name -> for how long after each answer
        self._leaving: set[str] = set()
        self._running: dict[str, int] = {}
        self._changed = threading.Condition()
        self.port = _free_port()
        self._show_card()
        self._server: ThreadingHTTPServer | None = None
        self.start()

    # ── what a test does to it ──────────────────────────────────────

    def start(self) -> None:
        handler = type("Handler", (_Handler,), {"ollama": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def restart(self, down_seconds: float) -> None:
        """As ``systemctl restart ollama``: every model is gone afterwards."""
        self.stop()
        with self._changed:
            self._loaded.clear()
            self._show_card()
        time.sleep(down_seconds)
        self.start()

    def has_loaded(self, *names: str) -> None:
        """These were loaded before anybody looked."""
        with self._changed:
            for name in names:
                self._loaded[name] = time.time() + self.keep_alive
                self._stays[name] = self.keep_alive
            self._show_card()

    def gaps(self) -> list[float]:
        """Seconds from the start of one load to the start of the next."""
        began = [at for at, _ in self.loads]
        return [b - a for a, b in zip(began, began[1:], strict=False)]

    # ── what it does by itself ──────────────────────────────────────

    def _on_card(self, name: str) -> float:
        return self.sizes[name] - self.in_ram.get(name, 0.0)

    def _show_card(self) -> None:
        used = 1.0 + sum(self._on_card(name) for name in self._loaded)
        total = self.card_gb
        line = (
            f"40, {used * 1024:.0f}, {(total - used) * 1024:.0f}, {total * 1024:.0f}, 50,"
            " 0, 0, 300, 300, 400, 30, 40, 4, 4, 16, 16, 450"
        )
        new = self.folder / "card.new"
        new.write_text(line + "\n")
        new.replace(self.folder / "card")

    def _expire(self) -> None:
        for name, end in list(self._loaded.items()):
            if end <= time.time() and not self._running.get(name) and name not in self._leaving:
                del self._loaded[name]
                self._show_card()

    def listed(self) -> list[dict[str, Any]]:
        with self._changed:
            self._expire()
            now = datetime.now(UTC)
            return [
                {
                    "name": name, "model": name, "size": int(self.sizes[name] * GB),
                    "size_vram": int(self.says_on_card.get(name, self._on_card(name)) * GB),
                } | ({"expires_at": (
                    now if end == _NEVER_SET else now + timedelta(seconds=end - time.time())
                ).isoformat()} if self.lists_ends else {})
                for name, end in self._loaded.items()
                if not (self.hides_busy_models and self._running.get(name))
            ]

    def _stays_for(self, name: str, keep_alive: Any, loads: bool = False) -> float:
        """The server's own figure counts only when a request that names none loads the model.

        A model that is loaded keeps what it was last told.
        """
        if keep_alive is not None:
            self._stays[name] = float(str(keep_alive).rstrip("s"))
        elif loads:
            self._stays[name] = self.keep_alive
        return self._stays[name]

    def take(self, name: str, keep_alive: Any = None) -> None:
        """Have the model on the card, loading it if need be, and use it."""
        with self._changed:
            self._changed.wait_for(lambda: name not in self._leaving)
            self._expire()
            here = name in self._loaded
            self._running[name] = self._running.get(name, 0) + 1
            if not here:
                self.loads.append((time.monotonic(), name))
                self._loading += 1
                self.most_loads_at_once = max(self.most_loads_at_once, self._loading)
        if not here:
            time.sleep(self.load_seconds)
            with self._changed:
                self._loading -= 1
                stays = self._stays_for(name, keep_alive, loads=True) > 0
                self._loaded[name] = time.time() + 300.0 if stays else _NEVER_SET
                self._show_card()
        self.answers.append((time.monotonic(), name))
        time.sleep(self.answer_seconds)

    def leave(self, name: str, keep_alive: Any) -> None:
        """The answer is out. Without a keep_alive the model starts to go now."""
        with self._changed:
            seconds = self._stays_for(name, keep_alive)
            self._running[name] -= 1
            if name not in self._loaded:
                return
            if seconds > 0:
                self._loaded[name] = time.time() + seconds
                return
            self._leaving.add(name)
        time.sleep(self.unload_seconds)
        with self._changed:
            self._loaded.pop(name, None)
            self._leaving.discard(name)
            self._show_card()
            self._changed.notify_all()


class _Handler(BaseHTTPRequestHandler):
    ollama: Ollama

    def log_message(self, *_: Any) -> None:
        """Say nothing: the output is for the tests."""

    def _reply(self, status: int, answer: Any) -> None:
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def do_GET(self) -> None:  # noqa: N802
        o = self.ollama
        if self.path == "/api/tags":
            self._reply(200, {"models": [
                {"name": name, "size": 384, "remote_host": "https://ollama.com:443"}
                if name in o.remote else {"name": name, "size": int(gb * GB)}
                for name, gb in o.sizes.items()
            ]})
        elif self.path == "/api/ps":
            self._reply(200, {"models": o.listed()})
        else:
            self._reply(200, {"status": "Ollama is running"})

    def do_POST(self) -> None:  # noqa: N802
        o = self.ollama
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        # Capitals make no difference in a model's name.
        stored = {known.lower(): known for known in o.sizes}
        name = stored.get(body["model"].lower(), body["model"])
        keep_alive = body.get("keep_alive")
        answer = {"model": name, "response": "hi", "embeddings": [[0.1]], "done": True}
        o.bodies.append(body)
        if name in o.remote or name.endswith("cloud"):
            self._reply(200, answer)
            return
        if name not in o.sizes:
            self._reply(404, {"error": f"model '{name}' not found"})
            return
        if body.get("think") or (name in o.only_embeds and self.path != "/api/embed"):
            lacks = "thinking" if body.get("think") else "generate"
            self._reply(400, {"error": f'"{name}" does not support {lacks}'})
            return
        if keep_alive == 0 and not body.get("prompt"):
            with o._changed:
                o._loaded.pop(name, None)
                o._show_card()
            self._reply(200, answer)
            return
        o.take(name, keep_alive)
        if o.breaks:
            self._reply(500, {"error": "the model stopped"})
        elif body.get("prompt") == TOO_LONG:
            # The model itself finds this out, so by now it is loaded and has the keep_alive.
            self._reply(400, {"error": "the input length exceeds the context length"})
        else:
            self._reply(200, answer)
        o.leave(name, keep_alive)


class Broker:
    """The client's side of a running broker."""

    def __init__(self, port: int, log: Path, clock: Path) -> None:
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=60, trust_env=False,
        )
        self._log, self._clock = log, clock

    def ask(self, model: str, headers: dict[str, str] | None = None, **more: Any) -> httpx.Response:
        body = {"model": model, "prompt": "x", "stream": False, **more}
        return self.http.post("/api/generate", json=body, headers=headers)

    def ask_together(self, *models: str) -> list[int]:
        with ThreadPoolExecutor(len(models)) as pool:
            return [r.status_code for r in pool.map(self.ask, models)]

    def agent(self, skill: str, **params: Any) -> dict[str, Any]:
        """Give an agent's task to the broker, and wait until it is over."""
        task = self.http.post("/a2a/tasks", json={"skill_id": skill, "params": params}).json()
        while task["status"]["state"] in ("submitted", "working"):
            time.sleep(0.02)
            task = self.http.get(f"/a2a/tasks/{task['id']}").json()
        return dict(task)

    def swaps(self) -> int:
        return int(self.http.get("/broker/status").json()["total_model_swaps"])

    def set_clock(self, off_by_seconds: float) -> None:
        self._clock.write_text(str(off_by_seconds))

    @property
    def log(self) -> str:
        return self._log.read_text(errors="replace")


@contextmanager
def broker_for(ollama: Ollama, **sections: dict[str, Any]) -> Iterator[Broker]:
    """A broker in front of ``ollama``, without any pause that a test does not ask for."""
    folder, port = ollama.folder, _free_port()
    config: dict[str, Any] = {
        "ollama": {"host": "127.0.0.1", "port": ollama.port},
        "server": {"host": "127.0.0.1", "port": port},
        "gpu": {"headroom_gb": 2.0, "hardware_margin_gb": 1.0, "disk_size_vram_factor": 1.0},
        "scheduler": {
            "cooldown_seconds": 0.0,
            "swap_rate_warn_cooldown_seconds": 0.0, "swap_rate_critical_cooldown_seconds": 0.0,
            "swap_brake": {"min_spacing_seconds": 0.0, "bucket_capacity": 1000.0},
        },
    }
    for section, values in sections.items():
        config.setdefault(section, {}).update(values)
    (folder / "broker.yaml").write_text(yaml.safe_dump(config))
    clock = folder / "clock"
    clock.write_text("0")
    programs = folder / "bin"
    programs.mkdir(exist_ok=True)
    smi = programs / "nvidia-smi"
    smi.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        f'  --query-gpu=name,memory.total,power.limit) '
        f'echo "Stand-in Card, {ollama.card_gb * 1024:.0f}, 450" ;;\n'
        '  --query-gpu=name) echo "Stand-in Card" ;;\n'
        f'  --query-gpu=temperature.gpu*) read -r l < "{folder / "card"}"; echo "$l" ;;\nesac\n'
    )
    smi.chmod(0o755)
    log = folder / "broker.log"
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-c", _CLOCK_THAT_CAN_BE_SET, str(clock),
             "--config", str(folder / "broker.yaml")],
            cwd=folder, stdout=out, stderr=subprocess.STDOUT,
            env={
                "PATH": str(programs), "HOME": str(folder),
                "PYTHONPATH": str(Path(bastion.__file__).resolve().parents[1]),
                "BASTION_DATA_DIR": str(folder / "data"),
                "BASTION_CONFIG_DIR": str(folder / "config"),
            },
        )
    broker = Broker(port, log, clock)
    try:
        _wait_until_up(broker, process)
        yield broker
    finally:
        broker.http.close()
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        ollama.stop()


def _wait_until_up(broker: Broker, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline and process.poll() is None:
        try:
            if broker.http.get("/broker/livez").status_code == 200:
                return
        except httpx.TransportError:
            time.sleep(0.05)
    raise AssertionError(f"the broker did not start:\n{broker.log[-3000:]}")
