"""A program that alternates models is told so, and one that then stops is left alone.

Looking at the detector used to change it: the broker's own two-second loop counted a
new warning each time, and in strict mode it renewed the suspension it looked at.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

import bastion.server as server
from bastion.models import ThrashingDetectionConfig
from bastion.thrashing import ThrashingDetector
from tests.ollama_that_swaps import Broker, Ollama, broker_for

ALICE = {"X-Agent-ID": "alice"}


def _alternate(broker: Broker, times: int) -> list[int]:
    return [
        broker.ask(("a:1b", "b:1b")[n % 2], headers=ALICE).status_code for n in range(times)
    ]


def _counts(broker: Broker) -> tuple[Any, Any]:
    status = broker.http.get("/broker/status").json()
    return status["thrashing_warnings"], status["thrashing_halts"]


def _loaded_pair(tmp_path: Path) -> Ollama:
    ollama = Ollama(tmp_path, a__1b=1.0, b__1b=1.0)
    ollama.has_loaded("a:1b", "b:1b")
    return ollama


def test_nobody_is_warned_while_nobody_asks(tmp_path: Path) -> None:
    with broker_for(_loaded_pair(tmp_path)) as broker:
        _alternate(broker, 8)
        before = _counts(broker)
        for _ in range(5):
            broker.http.get("/broker/thrashing")
        time.sleep(4.5)  # two looks of the broker's own loop
        assert _counts(broker) == before
        assert before[0] == 3, "one for each request from the sixth on"


def test_a_program_that_waited_out_its_suspension_is_served(tmp_path: Path) -> None:
    strict = {"mode": "strict", "cooloff_seconds": 5}
    with broker_for(_loaded_pair(tmp_path), thrashing_detection=strict) as broker:
        assert _alternate(broker, 6) == [200] * 5 + [429]
        told = broker.ask("a:1b", headers=ALICE)
        assert told.status_code == 429
        time.sleep(int(told.headers["Retry-After"]) + 0.1)
        assert [broker.ask("a:1b", headers=ALICE).status_code for _ in range(3)] == [200] * 3
        assert _counts(broker)[1] == 1


@pytest.mark.parametrize("order", [("calm", "wild"), ("wild", "calm")])
def test_the_worst_verdict_does_not_depend_on_who_came_first(
    order: tuple[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    detector = ThrashingDetector(ThrashingDetectionConfig(mode="strict"))
    for agent in order:
        for n in range(8):
            detector.record_request(agent, "ab"[n % 2] if agent == "wild" else "a")
    monkeypatch.setattr(server, "_thrashing_detector", detector)
    assert server._worst_thrashing_verdict() == "halt"


def test_an_agent_not_seen_for_an_hour_is_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr("bastion.thrashing.time.monotonic", lambda: now[0])
    detector = ThrashingDetector(ThrashingDetectionConfig())
    detector.record_request("early", "a")
    now[0] += 3500.0
    detector.record_request("late", "a")
    assert {s.agent_id for s in detector.snapshot()} == {"early", "late"}
    now[0] += 200.0
    assert {s.agent_id for s in detector.snapshot()} == {"late"}
