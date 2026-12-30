"""Who may post tasks when the broker is open to the network, and for how long.

A task runs a model and can hold the card, so a caller who needs the key for
``/api`` needs it for ``/a2a`` as well. Real requests on a real socket. A caller from
elsewhere is played by a forwarding header, the mark of a request that is not local.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from bastion.__main__ import _security_banner_lines
from bastion.auth import issue_token
from bastion.models import A2AConfig, AuthConfig, BrokerConfig, ServerConfig
from bastion.paths import token_path
from bastion.server import create_admin_app, create_app
from tests.live_net_a import StandInOllama, live_config, running_broker, stand_in_ollama

ELSEWHERE = {"X-Forwarded-For": "192.168.1.50"}
PRELOAD = {"skill_id": "preload", "params": {"model": "big:20b", "num_requests": 1}}
ROUTES = [
    ("POST", "/a2a/tasks"), ("GET", "/a2a/tasks/x"), ("GET", "/a2a/tasks/x/stream"),
    ("DELETE", "/a2a/tasks/x"), ("GET", "/a2a/stats"), ("GET", "/a2a/extended-card"),
    ("POST", "/a2a/leases/x/heartbeat"), ("DELETE", "/a2a/leases/x"),
]


@pytest.fixture(autouse=True)
def _data_dir(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    with stand_in_ollama() as one:
        yield one


def _network(ollama: StandInOllama, **a2a: Any) -> BrokerConfig:
    issue_token()
    return live_config(
        ollama, server=ServerConfig(host="0.0.0.0"), auth=AuthConfig(enabled=True),
        a2a=A2AConfig(enabled=True, **a2a),
    )


def _finished(client: httpx.Client, task_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        task = client.get(f"/a2a/tasks/{task_id}").json()
        if task["status"]["state"] in ("completed", "failed"):
            return task
        time.sleep(0.05)
    raise AssertionError("the task never finished")


@pytest.mark.parametrize("factory", [create_app, create_admin_app], ids=["one port", "two"])
def test_a_neighbour_without_the_key_runs_nothing(ollama: StandInOllama, factory: Any) -> None:
    """With two ports, the agent routes are on the second one only."""
    with running_broker(_network(ollama), factory) as client:
        for method, path in ROUTES:
            answer = client.request(method, path, json=PRELOAD, headers=ELSEWHERE)
            assert answer.status_code == 401, (method, path)
    assert ollama.asked("/api/generate") == []


def test_the_brokers_key_opens_the_agent_routes(ollama: StandInOllama) -> None:
    with running_broker(_network(ollama)) as client:
        key = {**ELSEWHERE, "Authorization": f"Bearer {token_path().read_text()}"}
        assert client.post("/a2a/tasks", json=PRELOAD, headers=key).status_code == 201


def test_a_program_on_this_machine_still_needs_none(ollama: StandInOllama) -> None:
    with running_broker(_network(ollama)) as client:
        assert client.post("/a2a/tasks", json=PRELOAD).status_code == 201


def test_a_token_of_its_own_is_the_only_key_once_there_is_one(ollama: StandInOllama) -> None:
    with running_broker(_network(ollama, tokens=["for-agents"])) as client:
        agent = {**ELSEWHERE, "Authorization": "Bearer for-agents"}
        admin = {**ELSEWHERE, "Authorization": f"Bearer {token_path().read_text()}"}
        assert client.get("/a2a/stats", headers=agent).status_code == 200
        assert client.get("/a2a/stats", headers=admin).status_code == 401
        assert client.get("/a2a/stats").status_code == 401


def test_the_warning_says_which_key_the_agents_need(ollama: StandInOllama) -> None:
    text = "\n".join(_security_banner_lines(_network(ollama)))
    assert "a2a.tokens" in text
    assert "OPEN" not in text


@pytest.mark.parametrize("asked_for", [1e9, 3601])
def test_no_agent_takes_the_card_for_good(ollama: StandInOllama, asked_for: float) -> None:
    task = {**PRELOAD, "params": {**PRELOAD["params"], "timeout_seconds": asked_for}}
    with running_broker(_network(ollama)) as client:
        done = _finished(client, client.post("/a2a/tasks", json=task).json()["id"])
        assert done["status"]["state"] == "failed"
        assert "3600 at most" in done["status"]["message"]
        assert client.get("/broker/status").json()["active_leases"] == []
    assert ollama.asked("/api/generate") == []


@pytest.mark.parametrize(
    ("limits", "asked_for"),
    [({}, 3600), ({"reservation_max_timeout_seconds": 86400}, 7200),
     # A default above the limit is the operator's own word, so it holds.
     ({"reservation_timeout_seconds": 7200}, None)],
)
def test_control_a_reservation_within_the_limit_is_made(
    ollama: StandInOllama, limits: dict[str, float], asked_for: float | None,
) -> None:
    params = {**PRELOAD["params"], **({"timeout_seconds": asked_for} if asked_for else {})}
    with running_broker(_network(ollama, **limits)) as client:
        posted = client.post("/a2a/tasks", json={**PRELOAD, "params": params}).json()
        assert _finished(client, posted["id"])["status"]["state"] == "completed"
    assert ollama.asked("/api/generate")[0].body["keep_alive"] == (asked_for or 7200)
