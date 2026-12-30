"""A proxy named in the environment is not for the broker's own calls.

VPN and proxy tools export ``all_proxy`` or ``http_proxy``. The broker talks to an
Ollama on this machine, and the tools here talk to the broker on this machine. Sent
to the proxy, those calls fail, and the prompts in them go somewhere the user never
meant them to go.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests.live_run_a import SRC, LiveBroker, StandInOllama


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    stand_in = StandInOllama().start()
    yield stand_in
    stand_in.stop()


@pytest.fixture
def proxy() -> Iterator[tuple[str, list[str]]]:
    """A web proxy that serves nobody and notes what it was asked for."""
    asked: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            asked.append(self.path)
            self.send_error(502)

        do_POST = do_GET  # noqa: N815

        def log_message(self, *_: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", asked
    server.shutdown()
    server.server_close()


def _without_socks_support(folder: Path) -> str:
    """A module path on which the optional ``socksio`` package can't be imported."""
    hidden = folder / "hidden"
    hidden.mkdir()
    (hidden / "socksio.py").write_text("raise ImportError('not installed')\n")
    return f"{hidden}:{SRC}"


def test_the_broker_starts_and_serves_with_a_socks_proxy_in_the_environment(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    env = {
        "all_proxy": "socks5://127.0.0.1:9", "ALL_PROXY": "socks5://127.0.0.1:9",
        "PYTHONPATH": _without_socks_support(tmp_path),
    }
    with LiveBroker(tmp_path, ollama.port, env=env) as broker:
        status, answer = broker.post(
            "/api/generate", {"model": "small:1b", "prompt": "hi", "stream": False},
        )
    assert (status, answer["response"]) == (200, "answer to hi")


def test_no_call_to_ollama_goes_to_a_web_proxy(
    tmp_path: Path, ollama: StandInOllama, proxy: tuple[str, list[str]],
) -> None:
    address, asked = proxy
    config = {"a2a": {"enabled": True}, "circuit_breaker": {"enabled": False}}
    with LiveBroker(tmp_path, ollama.port, config=config, env={"http_proxy": address}) as broker:
        assert broker.get("/api/tags")[0] == 200
        call = {"model": "small:1b", "prompt": "hi", "stream": False}
        assert broker.post("/api/generate", call)[0] == 200
        assert broker.post("/broker/preload", {"model": "small:1b"})[0] == 200
        _, task = broker.post(
            "/a2a/tasks", {"skill_id": "infer", "input_params": {**call, "prompt": "agent"}},
        )
        broker.wait_until(
            lambda: broker.get(f"/a2a/tasks/{task['id']}")[1]["status"]["state"] == "completed",
        )
        assert broker.post("/broker/unload", {"model": "small:1b"})[0] == 200
        broker.wait_until(lambda: "Self-test: proxy passthrough OK" in broker.log)
    assert "Ollama pre-flight OK" in broker.log
    assert asked == []


@pytest.mark.parametrize("tool", ["--validate", "--detect-models"])
def test_the_checks_before_a_start_ask_ollama_itself(
    tmp_path: Path, ollama: StandInOllama, proxy: tuple[str, list[str]], tool: str,
) -> None:
    address, asked = proxy
    (tmp_path / "bin").mkdir()
    done = subprocess.run(
        [sys.executable, "-m", "bastion", tool, "--ollama-port", str(ollama.port)],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
        env={
            "PATH": str(tmp_path / "bin"), "HOME": str(tmp_path), "PYTHONPATH": str(SRC),
            "http_proxy": address,
        },
    )
    assert "small:1b" in done.stdout or "1 model" in done.stdout, done.stdout + done.stderr
    assert asked == []


def test_the_tools_that_ask_the_broker_ask_it_directly(
    tmp_path: Path, ollama: StandInOllama, proxy: tuple[str, list[str]],
) -> None:
    address, asked = proxy
    with LiveBroker(tmp_path, ollama.port) as broker:
        url = f"http://127.0.0.1:{broker.port}"
        code = (
            "import asyncio, sys\n"
            "from bastion.dashboard import _detect_admin_url\n"
            "from bastion.dashboard.client import BastionClient\n"
            "from bastion.diagnose import _Broker\n"
            "from bastion.stress import StressConfig, check_prerequisites\n"
            "url = sys.argv[1]\n"
            "assert _detect_admin_url(url) == url\n"
            "print('uptime_seconds' in asyncio.run(BastionClient(url).poll()))\n"
            "print(_Broker(url, None).failure)\n"
            "asyncio.run(check_prerequisites(StressConfig(bastion_url=url)))\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", code, url], capture_output=True, text=True, timeout=60,
            env={"PATH": "", "HOME": str(tmp_path), "PYTHONPATH": str(SRC), "http_proxy": address},
        )
    assert done.stdout.split() == ["True", "None"], done.stdout + done.stderr
    assert asked == []


def test_every_http_client_in_the_repository_ignores_the_environments_proxy() -> None:
    root = SRC.parent
    found, wrong = 0, []
    for folder in ("src", "clients", "scripts"):
        for file in (root / folder).rglob("*.py"):
            if "tests" in file.parts:
                continue
            for node in ast.walk(ast.parse(file.read_text())):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "httpx"
                        and node.func.attr in {"AsyncClient", "Client", "get", "post", "stream"}):
                    continue
                found += 1
                # httpx reads the variables only when it has to build the transport itself.
                if not {"trust_env", "transport"} & {word.arg for word in node.keywords}:
                    wrong.append(f"{file.relative_to(root)}:{node.lineno}")
    assert found > 20, "the search finds nothing any more"
    assert wrong == []
