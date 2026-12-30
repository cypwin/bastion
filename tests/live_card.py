"""A real broker in its own process, with stand-ins for the card, the fan and Ollama.

For tests that need the whole way: a request on a socket, the broker's own loops, its
answer on a socket, and the dashboard that reads it. Nothing here touches this machine's
card, its fan or its Ollama.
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
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import yaml

from bastion.dashboard.app import BastionDashboard

ROOT = Path(__file__).resolve().parent.parent

# What a card chooses for its own fan, from this temperature on.
OWN_FAN_CURVE = ((0, 0), (50, 20), (60, 35), (70, 55), (80, 75), (90, 100))

_NVIDIA_SMI = """#!{python} -IS
import json, sys
state = json.load(open({state!r}))
args = sys.argv[1:]
cards = list(enumerate(state["cards"]))
if "-i" in args:
    wanted = args[args.index("-i") + 1]
    cards = [(n, card) for n, card in cards if str(n) == wanted]
if not cards:
    print("No devices were found")
    sys.exit(6)
asked = next((a.split("=", 1)[1] for a in args if a.startswith("--query-gpu=")), None)
if state["lost"]:
    print("Unable to determine the device handle for GPU0000:01:00.0: Unknown Error")
    sys.exit(15)
if asked is None:
    sys.exit(0)
for number, card in cards:
    heat = card["temperature.gpu"]
    own = max(speed for start, speed in {curve!r} if heat >= start)
    said = {{"index": number, "fan.speed": own if state["held"] is None else state["held"], **card}}
    if state["no_fan_speed"]:
        said["fan.speed"] = "[Unknown Error]"
    print(", ".join(str(said.get(column, "[N/A]")) for column in asked.split(",")))
"""

# Stands in for sudo, so everything up to the root-owned helper is the real thing.
_SUDO = """#!{python} -IS
import json, os, sys
speed = sys.argv[-1]
state = json.load(open({state!r}))
if state["no_rule"]:
    sys.exit("sudo: a password is required")
failed = state["fails"] > 0
if failed:
    state["fails"] -= 1
    state["failed"].append(speed)
else:
    state["held"] = None if speed == "auto" else int(speed)
    state["written"].append(speed)
with open({state!r} + ".fan", "w") as new:
    json.dump(state, new)
os.replace({state!r} + ".fan", {state!r})
if failed:
    sys.exit("Error: GPUTargetFanSpeed was not set")
"""


def card(name: str, total_mb: int, heat: int = 45, used_mb: int = 500) -> dict[str, Any]:
    return {
        "name": name, "temperature.gpu": heat, "memory.used": used_mb,
        "memory.free": total_mb - used_mb, "memory.total": total_mb,
        "power.draw": 60.0, "power.limit": 350.0,
    }


class Machine:
    """The cards and their fan, as the stand-in tools see them."""

    def __init__(self, folder: Path, *cards: dict[str, Any]) -> None:
        self.folder = folder
        self.tools = folder / "tools"
        self.tools.mkdir(parents=True)
        self._state = folder / "machine.json"
        self._put({"cards": list(cards)})
        names = {"python": sys.executable, "state": str(self._state), "curve": OWN_FAN_CURVE}
        for tool, text in (("nvidia-smi", _NVIDIA_SMI), ("sudo", _SUDO)):
            path = self.tools / tool
            path.write_text(text.format(**names))
            path.chmod(0o755)

    def _put(self, state: dict[str, Any]) -> None:
        new = self._state.with_suffix(".new")
        fresh = {
            "held": None, "written": [], "lost": False, "no_rule": False,
            "no_fan_speed": False, "fails": 0, "failed": [],
        }
        new.write_text(json.dumps(fresh | state))
        os.replace(new, self._state)

    def _get(self) -> dict[str, Any]:
        return json.loads(self._state.read_text())

    @property
    def path(self) -> str:
        return f"{self.tools}{os.pathsep}/usr/bin{os.pathsep}/bin"

    def heat(self, celsius: int, number: int = 0) -> None:
        state = self._get()
        state["cards"][number]["temperature.gpu"] = celsius
        self._put(state)

    def change(self, **state: Any) -> None:
        """``lost``: the card can't be read. ``no_rule``: sudo wants a password.

        ``no_fan_speed``: only the fan's speed can't be read. ``fails``: so many of the next
        fan writes fail, and the fan stays as it is.
        """
        self._put(self._get() | state)

    def reset(self) -> None:
        """Back to a cool card that runs its own fan, with nothing written yet."""
        self._put({"cards": self._get()["cards"]})
        self.heat(45)

    @property
    def held(self) -> int | None:
        """The speed the fan is held at, or ``None`` while the card runs it."""
        return self._get()["held"]

    @property
    def written(self) -> list[str]:
        """Every speed that was set, in order."""
        return self._get()["written"]

    @property
    def failed(self) -> list[str]:
        """Every speed that was asked for and not set, in order."""
        return self._get()["failed"]

    def own_choice(self, number: int = 0) -> int:
        heat = self._get()["cards"][number]["temperature.gpu"]
        return max(speed for start, speed in OWN_FAN_CURVE if heat >= start)


class _Ollama(BaseHTTPRequestHandler):
    """Knows one model and answers at once."""

    protocol_version = "HTTP/1.1"

    def _answer(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._answer(200, {
            "/api/tags": {"models": [
                {"name": "tiny:1b", "size": 10**9}, {"name": "x[/x]:latest", "size": 10**9},
            ]},
            "/api/version": {"version": "0.0.0"},
        }.get(self.path, {"models": []}))

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path != "/api/show" and body.get("model") == "tiny:1b":
            self._answer(200, {"model": "tiny:1b", "response": "ok", "done": True})
        else:
            self._answer(404, {"error": f"model '{body.get('model')}' not found"})

    def log_message(self, *_args: Any) -> None:
        pass


async def screen_text(url: str, layout: str = "standard") -> str:
    """Open the real dashboard on the broker, refresh once, and return what it shows."""
    app = BastionDashboard(url=url, interval=3600.0, auto_fan=False, layout_mode=layout)
    async with app.run_test(size=(200, 80)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Broker:
    """A running ``bastion`` process."""

    def __init__(self, url: str, process: subprocess.Popen[bytes], log: Path) -> None:
        self.url = url
        self._process = process
        self._log = log

    @property
    def log(self) -> str:
        return self._log.read_text()

    def status(self) -> dict[str, Any]:
        return httpx.get(f"{self.url}/broker/status", timeout=10, trust_env=False).json()

    def stop(self) -> None:
        if self._process.poll() is None:
            self._process.send_signal(signal.SIGTERM)
            try:
                self._process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=5)


def environment(machine: Machine) -> dict[str, str]:
    return {
        "PATH": machine.path, "PYTHONPATH": str(ROOT / "src"), "HOME": str(machine.folder),
        "XDG_CONFIG_HOME": str(machine.folder / "config"),
        "BASTION_DATA_DIR": str(machine.folder / "data"),
    }


@contextmanager
def ollama() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Ollama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def running_broker(machine: Machine, **settings: Any) -> Iterator[Broker]:
    """Start ``python -m bastion`` on a free port and wait until it answers."""
    with ollama() as ollama_port:
        port = free_port()
        config = machine.folder / "broker.yaml"
        config.write_text(yaml.safe_dump({
            "server": {"port": port}, "ollama": {"port": ollama_port}, **settings,
        }))
        log = machine.folder / "broker.log"
        with log.open("wb") as out:
            process = subprocess.Popen(
                [sys.executable, "-m", "bastion", "--config", str(config)],
                stdout=out, stderr=out, env=environment(machine), cwd=machine.folder,
            )
        broker = Broker(f"http://127.0.0.1:{port}", process, log)
        try:
            _wait_until_up(broker, process)
            yield broker
        finally:
            broker.stop()


def _wait_until_up(broker: Broker, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and process.poll() is None:
        try:
            if httpx.get(f"{broker.url}/broker/livez", timeout=2, trust_env=False).is_success:
                return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise AssertionError(f"the broker did not come up:\n{broker.log[-3000:]}")
