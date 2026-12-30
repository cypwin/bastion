"""What a declared intent does, with the examples from the guides and a real broker.

The guides once promised that a declaration reserves memory and plans the model loads.
It gives a priority to the requests that name it, and that is all.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from tests.live_broker import (
    REPO,
    StandInOllama,
    ask,
    free_port,
    made_up_card,
    running,
    stand_in_ollama,
)


def _declarations() -> list[dict[str, Any]]:
    """The bodies that docs/api.md posts to ``/broker/intent``, in the order it shows them."""
    page = (REPO / "docs" / "api.md").read_text(encoding="utf-8")
    bodies = re.findall(
        r"^curl -X POST http://localhost:11434/broker/intent \\\n[^\n]*\n  -d '([^']*)'",
        page, flags=re.M,
    )
    assert len(bodies) == 2, "one that needs no configuration, one with a profile"
    return [json.loads(body) for body in bodies]


def _documented_profile() -> str:
    page = (REPO / "docs" / "configuration.md").read_text(encoding="utf-8")
    section = page.split("\n### session_profiles\n", 1)[1].split("\n### ", 1)[0]
    block = re.search(r"```yaml\n(.*?)```", section, flags=re.S)
    assert block is not None
    return block[1]


@dataclass
class Live:
    url: str
    ollama: StandInOllama

    def declare(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        code, text = ask(f"{self.url}/broker/intent", body)
        return code, json.loads(text)

    def tier_of(self, name: str, headers: dict[str, str]) -> str:
        """Send one request as the program *name*; the tier the broker gave it."""
        code, body = ask(
            f"{self.url}/api/generate",
            {"model": "llama3.1:8b", "prompt": "Hello", "stream": False},
            {"X-Agent-ID": name, **headers},
        )
        assert code == 200, body
        recent = json.loads(ask(f"{self.url}/broker/recent")[1])
        entries = recent if isinstance(recent, list) else recent["requests"]
        return str(next(entry["tier"] for entry in entries if entry["source"] == name))


@pytest.fixture(scope="module")
def live(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Live]:
    """A broker with the parameter in its config, and a stand-in Ollama with one model loaded."""
    folder, port = tmp_path_factory.mktemp("intents"), free_port()
    with stand_in_ollama({"llama3.1:8b": 4.6, "nomic-embed-text": 0.3}) as ollama:
        ollama.loaded.add("llama3.1:8b")
        config = folder / "broker.yaml"
        profile = _documented_profile() if request.param else ""
        config.write_text(
            f"ollama: {{port: {ollama.port}}}\nserver: {{port: {port}}}\n{profile}")
        home = folder / "home"
        home.mkdir()
        with running([sys.executable, "-m", "bastion", "--config", str(config)], port=port,
                     home=home, card=made_up_card(folder / "card")) as broker:
            yield Live(broker.url, ollama)


default_install = pytest.mark.parametrize("live", [False], indirect=True, ids=["default"])
with_profile = pytest.mark.parametrize("live", [True], indirect=True, ids=["profile"])


@default_install
def test_the_first_example_of_the_guide_works_without_any_configuration(live: Live) -> None:
    first, _ = _declarations()
    code, answer = live.declare(first)
    assert code == 200, answer


@default_install
def test_a_declaration_loads_and_reserves_nothing(live: Live) -> None:
    def posted() -> list[str]:
        return [path for method, path, _ in live.ollama.seen if method == "POST"]

    before = posted()
    assert live.declare({"model_sequence": ["nomic-embed-text"]})[0] == 200
    status = json.loads(ask(f"{live.url}/broker/status")[1])
    assert (status["queue_depth"], status["vram_ledger"]["reserved_bytes"]) == (0, 0)
    assert posted() == before


@with_profile
def test_the_priority_goes_to_the_requests_that_name_the_intent(live: Live) -> None:
    _, second = _declarations()
    code, answer = live.declare(second)
    assert (code, answer.get("resolved_priority")) == (200, "background"), answer
    named = {"X-Broker-Intent": answer["intent_id"]}
    assert live.tier_of("names-it", named) == "background"
    assert live.tier_of("does-not", {}) == "agent"
    assert live.tier_of("has-both", {**named, "X-Broker-Priority": "pipeline"}) == "pipeline"


@pytest.mark.parametrize("page", [
    "docs/api.md", "docs/architecture.md", "docs/configuration.md",
    "examples/python-client/README.md", "clients/bastion-client/bastion_client/client.py",
    "clients/bastion-client/bastion_client/models.py", "src/bastion/server.py",
    "src/bastion/models.py",
])
def test_no_page_promises_that_a_declaration_plans_ahead(page: str) -> None:
    text = re.sub(r"\s+", " ", (REPO / page).read_text(encoding="utf-8"))
    promises = r"pre-?reserve|pre-?plan|pre-?announce|plan ahead|scheduler optimi[sz]ation"
    assert re.findall(promises, text, flags=re.I) == []


@pytest.mark.parametrize("page", [
    "docs/api.md", "docs/architecture.md", "docs/configuration.md",
])
def test_the_guides_name_the_header_without_which_an_intent_does_nothing(page: str) -> None:
    assert "X-Broker-Intent" in (REPO / page).read_text(encoding="utf-8")
