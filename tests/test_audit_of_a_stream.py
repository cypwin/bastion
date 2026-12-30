"""The audit line of a streamed answer is written when the answer ends, not when it starts."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.live_run_b import LiveBroker, wait_until


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[LiveBroker]:
    live = LiveBroker(monkeypatch, tmp_path)
    yield live
    live.close()


def test_the_audit_line_of_a_stream_has_its_duration_and_status(
    broker: LiveBroker, tmp_path: Path,
) -> None:
    def lines() -> list[dict]:
        text = (tmp_path / "bastion-audit.jsonl").read_text()
        events = [json.loads(line) for line in text.splitlines()]
        return [e for e in events if e["event"] == "request_complete"]

    body = broker.generate("a:1b", "one second", stream=True, take_s=1.0, chunks=5)
    assert broker.post("/api/generate", body)[0] == 200
    line = wait_until(lines)[0]
    details = line.get("details", line)
    assert details["dispatch_duration_seconds"] >= 0.9
    assert details["status_code"] == 200

    assert broker.post("/api/generate", broker.generate("typo:7b", "x", stream=True))[0] == 404
    line = wait_until(lambda: lines()[1:])[0]
    assert line.get("details", line)["status_code"] == 404
