"""The API page against the program: the same routes, the same fields, the same metrics.

A reader builds a client from ``docs/api.md`` alone. A route that is missing there is lost
to them, and an example with a made-up field costs them an evening.
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Iterator
from typing import Any

import pytest

import bastion.server as server
from bastion.models import BrokerConfig
from tests.live_broker import (
    REPO,
    LiveBroker,
    ask,
    free_port,
    made_up_card,
    running,
    stand_in_ollama,
)
from tests.routes import routes_of

PAGE = (REPO / "docs/api.md").read_text()
MODEL, OTHER = "mymodel:8b", "other:1b"

# FastAPI adds this one beside its own docs page, for a kind of login BASTION doesn't have.
NOT_OURS = {"/docs/oauth2-redirect"}
# FastAPI's own pages answer HEAD too. The page lists HEAD where a client may rely on it.
API_PAGES = {"/broker/docs", "/broker/redoc", "/broker/openapi.json"}

Routes = dict[str, set[str]]


def _section(title: str) -> str:
    """The text under one ``## `` heading."""
    found = re.search(rf"^## {re.escape(title)}$(.*?)(?=^## |\Z)", PAGE, re.M | re.S)
    assert found, f"docs/api.md has no section {title!r} any more"
    return found[1]


def _listed() -> Routes:
    rows = re.findall(r"^\| `(/\S*)` \| ([A-Z, ]+) \|", _section("Every Route"), re.M)
    assert len(rows) == len({path for path, _ in rows}), "a route is listed twice"
    return {path: set(methods.split(", ")) for path, methods in rows}


def _real(*apps: Any) -> Routes:
    found: Routes = {}
    for app in apps:
        for path, methods in routes_of(app).items():
            if path not in NOT_OURS:
                kept = methods - {"HEAD"} if path in API_PAGES else methods
                found.setdefault(path, set()).update(kept)
    return found


def test_the_table_lists_every_route_of_the_app_and_no_other() -> None:
    assert _listed() == _real(server.create_app(BrokerConfig()))


def test_two_ports_answer_the_same_routes_between_them() -> None:
    config = BrokerConfig()
    ports = server.create_proxy_app(config), server.create_admin_app(config)
    assert _listed() == _real(*ports)


def _headings() -> list[tuple[str, str]]:
    return re.findall(r"^#### `([A-Z]+) (/\S*)`$", PAGE, re.M)


def test_every_section_about_a_route_is_about_one_that_exists() -> None:
    listed = _listed()
    known = {(method, path) for path, methods in listed.items() for method in methods}
    # Ollama's own routes reach the app through one pattern.
    strange = [f"{method} {path}" for method, path in _headings()
               if (method, path) not in known and not path.startswith("/api/")]
    assert strange == []


def test_every_link_in_the_table_leads_to_a_section() -> None:
    """GitHub makes the anchor from the heading: lower case, no punctuation, dashes."""
    anchors = {
        re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        for heading in re.findall(r"^#{2,4} (.+)$", PAGE, re.M)
    }
    links = set(re.findall(r"\]\(#([^)]+)\)", PAGE))
    assert links
    assert links - anchors == set()


# ── Every metric is on the page, and the other way round ─────────────────


def test_the_page_names_every_metric_and_no_other() -> None:
    client = pytest.importorskip("prometheus_client")
    metrics = {
        sample if family.type != "counter" else f"{sample}_total"
        for family in client.REGISTRY.collect()
        for sample in [family.name] if sample.startswith("bastion_")
    }
    named = re.search(r"^#### `GET /broker/metrics`$(.*?)^#### ", PAGE, re.M | re.S)
    assert named
    assert set(re.findall(r"`(bastion_\w+)`", named[1])) == metrics


# ── The examples hold fields that a real answer has ──────────────────────

# The keys of these are names of models, processes or intents, not fields.
KEYED_BY_NAME = {"queue_by_model", "inflight", "model_allocations", "own_pids", "intents"}


def _example(heading: str) -> Any:
    """The first JSON block after ``**Response`` in the section of one route."""
    section = PAGE.split(f"#### `{heading}`\n", 1)[1].split("\n#### ", 1)[0]
    blocks = re.search(r"\*\*Response.*?^```json\n(.*?)^```", section, re.M | re.S)
    assert blocks, f"{heading} has no example answer"
    return json.loads(blocks[1])


def _made_up(example: Any, real: Any, where: str = "") -> list[str]:
    """The fields of the example that the real answer does not have, or has as another kind."""
    if example is None or real is None:
        return []
    if isinstance(example, dict) and isinstance(real, dict):
        name = where.rsplit(".", 1)[-1]
        if name in KEYED_BY_NAME or where == "/broker/queue.models":
            return []
        return [
            fault for key, value in example.items()
            for fault in (_made_up(value, real[key], f"{where}.{key}") if key in real
                          else [f"{where}.{key}"])
        ]
    if isinstance(example, list) and isinstance(real, list):
        return _made_up(example[0], real[0], f"{where}[0]") if example and real else []
    numbers = (int, float)
    same = type(example) is type(real) or (
        isinstance(example, numbers) and isinstance(real, numbers)
        and not isinstance(example, bool) and not isinstance(real, bool)
    )
    return [] if same else [f"{where} is {type(real).__name__}"]


def test_the_comparison_notices_a_made_up_field() -> None:
    real = {"a": 1, "b": [{"c": True}], "d": None}
    assert _made_up({"a": 2, "b": [{"c": False}], "d": "x"}, real) == []
    assert _made_up({"e": 1}, real) == [".e"]
    assert _made_up({"b": [{"f": 1}]}, real) == [".b[0].f"]
    assert _made_up({"b": [{"c": 1}]}, real) == [".b[0].c is bool"]


CONFIG = f"""
gpu: {{total_vram_gb: 24}}
scheduler: {{cooldown_seconds: 0.1, swap_brake: {{min_spacing_seconds: 0.1}}}}
models: {{"{MODEL}": {{vram_gb: 6.0, tags: [chat]}}}}
session_profiles: {{nightly_summary: {{model_sequence: ["{MODEL}"]}}}}
a2a: {{enabled: true}}
"""


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveBroker]:
    folder = tmp_path_factory.mktemp("api-page")
    (folder / "home").mkdir()
    (folder / "broker.yaml").write_text(CONFIG)
    port = free_port()
    with stand_in_ollama({MODEL: 5.0, OTHER: 1.0}) as ollama:
        command = [sys.executable, "-m", "bastion", "--config", str(folder / "broker.yaml"),
                   "--port", str(port), "--ollama-port", str(ollama.port)]
        with running(command, port=port, home=folder / "home",
                     card=made_up_card(folder / "card")) as broker:
            for _ in range(3):  # /broker/latency leaves a model with fewer samples out
                assert ask(f"{broker.url}/api/generate", {
                    "model": MODEL, "prompt": "Hi", "stream": False,
                }, {"X-Agent-ID": "my-agent"})[0] == 200
            yield broker


@pytest.mark.parametrize("path", [
    path for path, methods in _listed().items()
    if "GET" in methods and path.startswith("/broker/") and "{" not in path
    and path not in API_PAGES
    and path not in {"/broker/metrics", "/broker/livez", "/broker/readyz",  # not JSON
                     "/broker/snapshot/stream", "/broker/intents"}  # looked at further down
])
def test_the_example_of_this_broker_route_is_true(live: LiveBroker, path: str) -> None:
    status, answer = ask(f"{live.url}{path}")
    assert status == 200
    assert _made_up(_example(f"GET {path}"), json.loads(answer), path) == []


def _post(live: LiveBroker, path: str, body: dict[str, Any], wanted: int = 200) -> Any:
    deadline = time.monotonic() + 10
    while True:
        status, answer = ask(f"{live.url}{path}", body)
        if "swap_brake_stall" not in answer or time.monotonic() > deadline:
            break
        time.sleep(0.1)  # a load has just run, and the brake wants a pause
    assert status == wanted, answer
    return json.loads(answer)


def test_the_examples_of_the_intents_are_true(live: LiveBroker) -> None:
    said = _post(live, "/broker/intent", {"profile": "nightly_summary", "client_id": "c"})
    assert _made_up(_example("POST /broker/intent"), said) == []

    listed = json.loads(ask(f"{live.url}/broker/intents")[1])
    [example], [real] = (list(answer["intents"].values())
                         for answer in (_example("GET /broker/intents"), listed))
    assert _made_up(example, real) == []

    done = _post(live, f"/broker/intent/{said['intent_id']}/complete", {})
    assert _made_up(_example("POST /broker/intent/{intent_id}/complete"), done) == []


def test_the_examples_of_the_controls_are_true(live: LiveBroker) -> None:
    for path, body in (
        ("/broker/swap-brake", {"release": False, "ttl_s": 0}),
        ("/broker/drain", {}),
        ("/broker/resume", {}),
        ("/broker/preload", {"model": MODEL}),
    ):
        assert _made_up(_example(f"POST {path}"), _post(live, path, body), path) == []


def test_the_examples_of_the_agent_routes_are_true(live: LiveBroker) -> None:
    def finished(task: str) -> Any:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            answer = json.loads(ask(f"{live.url}/a2a/tasks/{task}")[1])
            if answer["status"]["state"] not in ("submitted", "working"):
                return answer
            time.sleep(0.05)
        raise AssertionError(f"the task never ended: {answer}")

    for path in ("/.well-known/agent-card.json", "/a2a/extended-card", "/a2a/stats"):
        answer = json.loads(ask(f"{live.url}{path}")[1])
        assert _made_up(_example(f"GET {path}"), answer, path) == []

    task = _post(live, "/a2a/tasks", {
        "skill_id": "infer", "params": {"model": MODEL, "prompt": "Hi"},
    }, wanted=201)
    assert _made_up(_example("POST /a2a/tasks"), task) == []
    done = finished(task["id"])
    example = _example("GET /a2a/tasks/{task_id}")
    assert _made_up(example, done) == []
    assert done.keys() == example.keys(), "the page says which fields are gone by then"

    lease = finished(_post(live, "/a2a/tasks", {
        "skill_id": "preload", "params": {"model": MODEL, "num_requests": 5},
    }, wanted=201)["id"])["artifacts"][0]["parts"][0]["data"]
    beat = _post(live, f"/a2a/leases/{lease['lease_id']}/heartbeat",
                 {"fencing_token": lease["fencing_token"]})
    assert _made_up(_example("POST /a2a/leases/{lease_id}/heartbeat"), beat) == []


def test_a_standard_a2a_call_is_refused_as_the_page_says(live: LiveBroker) -> None:
    card = json.loads(ask(f"{live.url}/.well-known/agent-card.json")[1])
    assert card["url"]
    call = {"jsonrpc": "2.0", "id": 1, "method": "message/send"}
    assert ask(live.url, call)[0] == 405
    assert "**This is not an A2A server.**" in _section("A2A Routes (`/a2a/*`)")


@pytest.mark.parametrize(("body", "said"), [
    ({}, "Missing skill_id"),
    ({"skill_id": "message/send"}, "Unknown skill"),
])
def test_a_task_that_is_not_one_is_a_201_that_has_failed(
    live: LiveBroker, body: dict[str, Any], said: str,
) -> None:
    task = _post(live, "/a2a/tasks", body, wanted=201)
    assert task["status"]["state"] == "failed"
    assert said in task["status"]["message"]
