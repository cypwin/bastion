"""An intent whose client died does not stay for ever, and with it a priority for its ID."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import bastion.server as server_mod
from tests.live_run_b import LiveBroker


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[LiveBroker]:
    live = LiveBroker(monkeypatch, tmp_path)
    yield live
    live.close()


def test_an_intent_nobody_uses_is_forgotten(
    broker: LiveBroker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_mod, "_INTENT_LIFETIME_SECONDS", 1.0)

    def declare() -> str:
        return broker.post("/broker/intent", {"model_sequence": ["a:1b"]})[1]["intent_id"]

    forgotten, used = declare(), declare()
    for _ in range(6):
        time.sleep(0.25)
        body = broker.generate("a:1b", "x")
        assert broker.ask(
            "POST", "/api/generate", body, headers={"X-Broker-Intent": used},
        )[0] == 200
    assert list(broker.get("/broker/intents")["intents"]) == [used]
    assert broker.post(f"/broker/intent/{forgotten}/complete")[0] == 404
