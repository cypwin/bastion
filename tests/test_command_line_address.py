"""What ``--host`` and ``--port`` say holds for the whole broker, not only its socket.

The guard, the start-up warnings, the self-test and the agent card all read the
address from the config. Each test starts ``python -m bastion`` as a user does and
talks to it over the network.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from bastion.auth import is_public_bind, public_bind_auth_error
from bastion.models import AuthConfig, ServerConfig
from tests.live_net_a import StandInOllama, stand_in_ollama

SRC = Path(__file__).resolve().parents[1] / "src"
KEY = {"Authorization": "Bearer k"}
LOGIN = {"auth": {"enabled": True, "api_keys": ["k"]}}


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    with stand_in_ollama() as one:
        yield one


def _free_port(host: str = "127.0.0.1") -> int:
    with socket.create_server((host, 0), family=_family(host)) as sock:
        return sock.getsockname()[1]


def _family(host: str) -> socket.AddressFamily:
    return socket.AF_INET6 if ":" in host else socket.AF_INET


class Started:
    def __init__(self, process: subprocess.Popen[bytes], log: Path) -> None:
        self.process = process
        self._log = log

    def log(self) -> str:
        return self._log.read_text()

    def logged(self, text: str) -> str:
        """The log once it holds ``text`` (the self-test runs a second after the start)."""
        deadline = time.monotonic() + 20
        while text not in self.log() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert text in self.log(), self.log()
        return self.log()


@contextmanager
def _bastion(
    tmp_path: Path, ollama: StandInOllama, config: dict[str, Any], *arguments: str,
    **variables: str,
) -> Iterator[Started]:
    """``python -m bastion`` with a clean environment, where no nvidia-smi is found."""
    path = tmp_path / "broker.yaml"
    path.write_text(yaml.safe_dump({
        "ollama": {"host": "127.0.0.1", "port": ollama.port}, "gpu": {"total_vram_gb": 24},
        **config,
    }))
    log = tmp_path / "log"
    environment = {
        "HOME": str(tmp_path), "PATH": str(tmp_path), "PYTHONPATH": str(SRC),
        "BASTION_CONFIG_DIR": str(tmp_path / "cfg"), "BASTION_DATA_DIR": str(tmp_path / "data"),
        **variables,
    }
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "bastion", "--config", str(path), *arguments],
            env=environment, cwd=tmp_path, stdout=out, stderr=out,
        )
    try:
        yield Started(process, log)
    finally:
        process.terminate()
        process.wait(20)


def _client(broker: Started, port: int, host: str = "127.0.0.1") -> httpx.Client:
    deadline = time.monotonic() + 30
    while True:
        try:
            socket.create_connection((host, port), timeout=1).close()
            break
        except OSError:
            assert broker.process.poll() is None and time.monotonic() < deadline, broker.log()
            time.sleep(0.05)
    shown = f"[{host}]" if ":" in host else host
    return httpx.Client(base_url=f"http://{shown}:{port}", timeout=20, trust_env=False)


def test_opening_the_broker_by_flag_lets_the_network_in_and_warns(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    port = _free_port()
    config = {**LOGIN, "a2a": {"enabled": True}}
    with (
        _bastion(tmp_path, ollama, config, "--host", "0.0.0.0", "--port", str(port)) as broker,
        _client(broker, port) as client,
    ):
        answer = client.get("/api/tags", headers={"Host": f"192.168.1.5:{port}", **KEY})
        assert answer.status_code == 200, answer.text
        assert client.get("/api/tags", headers={"Host": "evil.example"}).status_code == 401
    assert "Rate limiting is DISABLED" in broker.log()
    assert "a2a.tokens" in broker.log()


def test_closing_the_broker_by_flag_puts_the_guard_up(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    port = _free_port()
    config = {"server": {"host": "0.0.0.0"}}
    with (
        _bastion(tmp_path, ollama, config, "--host", "127.0.0.1", "--port", str(port)) as broker,
        _client(broker, port) as client,
    ):
        for path in ("/broker/status", "/api/tags"):
            assert client.get(path, headers={"Host": "evil.example"}).status_code == 400
            assert client.get(path).status_code == 200
    assert "0.0.0.0" not in broker.log()


@pytest.mark.parametrize("login", [False, True], ids=["open", "key for everyone"])
@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1"])
def test_the_self_test_and_the_card_use_the_address_from_the_flags(
    tmp_path: Path, ollama: StandInOllama, host: str, login: bool,
) -> None:
    """It asked 127.0.0.1 and the config's port, and blamed Ollama for the silence."""
    try:
        port = _free_port(host)
    except OSError:
        pytest.skip(f"this machine has no {host}")
    config: dict[str, Any] = {"a2a": {"enabled": True}}
    if login:
        config["auth"] = {**LOGIN["auth"], "require_auth_loopback": True}
    with (
        _bastion(tmp_path, ollama, config, "--host", host, "--port", str(port)) as broker,
        _client(broker, port, host) as client,
    ):
        log = broker.logged("Self-test: proxy passthrough OK")
        assert "Self-test: the broker answers" in log
        card = client.get("/.well-known/agent-card.json").json()
        shown = f"[{host}]" if ":" in host else host
        assert card["serviceEndpoint"] == f"http://{shown}:{port}/a2a"


def test_the_self_test_tells_no_outbound_proxy_the_key(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    """The self-test sends the key, and a network address is rarely in ``NO_PROXY``."""
    port = _free_port("127.0.0.2")
    flags = ("--host", "127.0.0.2", "--port", str(port))
    with stand_in_ollama() as proxy:
        variables = {
            "HTTP_PROXY": f"http://127.0.0.1:{proxy.port}", "NO_PROXY": "localhost,127.0.0.1",
        }
        with _bastion(tmp_path, ollama, LOGIN, *flags, **variables) as broker:
            broker.logged("Self-test: all checks passed")
        assert proxy.seen == []


def test_two_ports_follow_the_flags(tmp_path: Path, ollama: StandInOllama) -> None:
    port, admin = _free_port(), _free_port()
    flags = ("--host", "127.0.0.2", "--port", str(port), "--admin-port", str(admin))
    with (
        _bastion(tmp_path, ollama, {"server": {"host": "0.0.0.0"}}, *flags) as broker,
        _client(broker, port, "127.0.0.2") as proxy, _client(broker, admin, "127.0.0.2") as admins,
    ):
        broker.logged("Self-test: proxy passthrough OK")
        evil = {"Host": "evil.example"}
        assert proxy.get("/api/tags", headers=evil).status_code == 400
        assert admins.get("/broker/status", headers=evil).status_code == 400


def test_an_empty_host_is_every_address_and_needs_a_login(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    """A template with an unset variable leaves ``host: ""``."""
    config = {"server": {"host": "", "port": _free_port()}}
    with _bastion(tmp_path, ollama, config) as broker:
        assert broker.process.wait(30) == 1
    assert "Refusing to start" in broker.log()


@pytest.mark.parametrize(
    ("host", "public"),
    [("", True), (" ", True), ("::", True), ("0.0.0.0", True), ("192.168.1.10", True),
     ("fe80::1", True), ("nas.lan", True), ("127.evil.example", True),
     ("::1", False), ("[::1]", False), ("127.0.0.2", False), ("localhost", False),
     ("LOCALHOST", False)],
)
def test_which_addresses_count_as_open_to_others(host: str, public: bool) -> None:
    assert is_public_bind(host) is public
    assert (public_bind_auth_error(AuthConfig(enabled=False), host) is not None) is public


def test_an_ipv6_address_makes_a_working_url() -> None:
    assert ServerConfig(host="::1", port=1).external_url == "http://[::1]:1"
    assert ServerConfig(host="", port=1).external_url == "http://localhost:1"


def test_the_name_the_test_client_uses_is_not_let_in(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    """A neighbour could answer for a bare name; ``conftest`` lets it in for the tests only."""
    port = _free_port()
    with (
        _bastion(tmp_path, ollama, {}, "--port", str(port)) as broker,
        _client(broker, port) as client,
    ):
        name = {"Host": "testserver"}
        assert client.get("/broker/status", headers=name).status_code == 400
        page = {**name, "Origin": "http://testserver"}
        assert client.post("/broker/drain", headers=page).status_code == 400
        assert client.post(
            "/broker/drain", headers={"Origin": "http://testserver"},
        ).status_code == 403
