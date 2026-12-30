"""Whose address the rate limit and the lockout count, measured on a real socket.

The server under the app can replace a connection's address with the one in
``X-Forwarded-For`` before the app sees the request. A test that calls the app
directly can't notice that. So these tests run the real ``bastion`` start-up, take
the servers it built, and talk to them over TCP. Nothing here needs Ollama or a GPU.
"""

from __future__ import annotations

import signal
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml

from bastion import __main__ as cli
from bastion import server as broker

SECURITY_DOC = Path(__file__).resolve().parents[1] / "docs" / "security.md"
KEY = "the-right-key"
ALICE, BOB = "192.168.1.50", "192.168.1.51"
BURST = 3
# One new token a minute, so that none arrives while a test runs.
LIMIT = {"enabled": True, "requests_per_minute": 1, "burst": BURST}
AUTH = {"enabled": True, "api_keys": [KEY], "lockout": {"threshold": BURST}}
ONE_PORT, TWO_PORTS = {}, {"admin_port": 9999}

Start = Callable[..., list[httpx.Client]]


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Start]:
    """Start the broker the way the command does; return one client per port it opens."""
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    monkeypatch.setattr(broker, "_config", None)
    monkeypatch.setattr(broker, "_proxy", None)
    monkeypatch.setattr(broker, "_restart_handler", None)
    on_term = signal.getsignal(signal.SIGTERM)
    running: list[tuple[uvicorn.Server, threading.Thread]] = []
    clients: list[httpx.Client] = []

    def _start(**config: Any) -> list[httpx.Client]:
        path = tmp_path / "broker.yaml"
        path.write_text(yaml.safe_dump(config))
        built: list[uvicorn.Config] = []

        async def note(self: uvicorn.Server, sockets: Any = None) -> None:
            built.append(self.config)
            self.started = True

        with monkeypatch.context() as patch:
            patch.setattr(uvicorn.Server, "serve", note)
            patch.setattr("sys.argv", ["bastion", "--config", str(path)])
            cli.main()

        for made in built:
            made.port = 0  # any free one
            made.lifespan = "off"  # no scheduler, no call to Ollama
            server = uvicorn.Server(made)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            running.append((server, thread))
            deadline = time.monotonic() + 20
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "no server came up"
                time.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            clients.append(httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False))
        return clients

    yield _start

    for client in clients:
        client.close()
    for server, thread in running:
        server.should_exit = True
        thread.join(timeout=10)
    signal.signal(signal.SIGTERM, on_term)


def ask(client: httpx.Client, forwarded_for: str, key: str = "") -> int:
    """One request that carries *forwarded_for*; return its status."""
    headers = {"X-Forwarded-For": forwarded_for}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    for path in ("/broker/queue", "/api/tags"):  # the proxy's own port has no first one
        status = client.get(path, headers=headers).status_code
        if status != 404:
            break
    return status


def visit(client: httpx.Client, forwarded_for: str) -> int:
    """One request to the page that needs no key; return its status."""
    return client.get("/", headers={"X-Forwarded-For": forwarded_for}).status_code


def made_up(count: int) -> list[str]:
    return [f"10.0.0.{n}" for n in range(1, count + 1)]


def documented_proxy() -> list[str]:
    """The ``trusted_proxies`` that the security guide gives for its nginx example."""
    blocks = SECURITY_DOC.read_text().split("```yaml")[1:]
    listed = [
        parsed["rate_limit"]["trusted_proxies"]
        for parsed in (yaml.safe_load(block.split("```")[0]) for block in blocks)
        if "trusted_proxies" in parsed.get("rate_limit", {})
    ]
    assert listed, "the guide does not say to list the proxy"
    return list(listed[0])


@pytest.mark.parametrize("environment", [None, "*"], ids=["plain", "FORWARDED_ALLOW_IPS=*"])
@pytest.mark.parametrize("ports", [ONE_PORT, TWO_PORTS], ids=["one port", "two ports"])
def test_twenty_made_up_addresses_share_one_limit(
    start: Start, monkeypatch: pytest.MonkeyPatch, ports: dict[str, int], environment: str | None,
) -> None:
    if environment:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", environment)
    proxy, *_ = start(server=ports, rate_limit=LIMIT)
    answers = [visit(proxy, address) for address in made_up(20)]
    assert answers == [200] * BURST + [429] * (20 - BURST)


@pytest.mark.parametrize("ports", [ONE_PORT, TWO_PORTS], ids=["one port", "two ports"])
def test_a_made_up_address_does_not_escape_the_lockout(
    start: Start, ports: dict[str, int],
) -> None:
    clients = start(server=ports, auth=AUTH)
    assert len(clients) == (2 if ports else 1)
    for client in clients:
        guesses = [ask(client, address, "wrong") for address in made_up(BURST + 2)]
        assert guesses == [401] * BURST + [429] * 2


@pytest.mark.parametrize("ports", [ONE_PORT, TWO_PORTS], ids=["one port", "two ports"])
def test_two_callers_behind_a_listed_proxy_have_separate_limits(
    start: Start, ports: dict[str, int],
) -> None:
    trusted = {"trusted_proxies": documented_proxy()}
    proxy, *_ = start(server=ports, rate_limit={**LIMIT, **trusted})
    assert [visit(proxy, ALICE) for _ in range(BURST + 1)] == [200] * BURST + [429]
    assert visit(proxy, BOB) == 200


@pytest.mark.parametrize("ports", [ONE_PORT, TWO_PORTS], ids=["one port", "two ports"])
def test_two_callers_behind_a_listed_proxy_have_separate_lockouts(
    start: Start, ports: dict[str, int],
) -> None:
    # The rate limit is off here: the lockout uses the list all the same.
    trusted = {"trusted_proxies": documented_proxy()}
    for client in start(server=ports, auth=AUTH, rate_limit=trusted):
        assert [ask(client, ALICE, "wrong") for _ in range(BURST)] == [401] * BURST
        assert ask(client, ALICE, KEY) == 429
        assert ask(client, BOB, KEY) not in (401, 429)


def test_a_listed_proxy_that_adds_to_the_header_is_believed_only_for_what_it_added(
    start: Start,
) -> None:
    # Many proxies keep what the caller sent and put the caller's real address behind it.
    trusted = {"trusted_proxies": documented_proxy()}
    [client] = start(rate_limit={**LIMIT, **trusted}, auth=AUTH)
    answers = [visit(client, f"{address}, {ALICE}") for address in made_up(BURST + 1)]
    assert answers == [200] * BURST + [429]
    assert visit(client, f"{ALICE}, {BOB}") == 200


def test_callers_behind_a_proxy_that_is_not_listed_share_one_limit(start: Start) -> None:
    trusted = {"trusted_proxies": ["192.0.2.1"]}
    [client] = start(rate_limit={**LIMIT, **trusted})
    assert [visit(client, ALICE) for _ in range(BURST)] == [200] * BURST
    assert visit(client, BOB) == 429


@pytest.mark.parametrize(
    ("trusted", "local_program"),
    [([], 429), (documented_proxy(), 200)],
    ids=["unlisted", "listed"],
)
def test_local_programs_share_a_limit_with_strangers_until_the_proxy_is_listed(
    start: Start, trusted: list[str], local_program: int,
) -> None:
    [client] = start(rate_limit={**LIMIT, "trusted_proxies": trusted}, auth=AUTH)
    assert [ask(client, ALICE) for _ in range(BURST + 1)] == [401] * BURST + [429]
    assert client.get("/").status_code == local_program


def test_a_listed_network_is_believed_as_a_whole_and_the_start_says_so(
    start: Start, caplog: pytest.LogCaptureFixture,
) -> None:
    [client] = start(rate_limit={**LIMIT, "trusted_proxies": ["127.0.0.0/8"]})
    assert [visit(client, address) for address in made_up(BURST + 1)] == [200] * (BURST + 1)
    assert "127.0.0.0/8" in caplog.text


def test_the_documented_nginx_example_names_its_caller() -> None:
    nginx = SECURITY_DOC.read_text().split("```nginx")[1].split("```")[0]
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in nginx
    assert documented_proxy() == ["127.0.0.1"]
    assert "trusted_proxies" in nginx
