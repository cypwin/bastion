"""Prompts that version 0.6.0 stored leave the database at the next start.

It kept every waiting request with its whole body. Nothing is recovered from there
any more, so people switch the option off, and the prompts must not outlive that.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.live_run_a import LiveBroker, StandInOllama


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    stand_in = StandInOllama().start()
    yield stand_in
    stand_in.stop()


@pytest.mark.parametrize("persist_queue", [True, False])
def test_prompts_an_older_version_stored_are_gone_after_a_start(
    tmp_path: Path, ollama: StandInOllama, persist_queue: bool,
) -> None:
    config = {"persistence": {"enabled": True, "persist_queue": persist_queue}}
    with LiveBroker(tmp_path, ollama.port, config=config):
        pass  # makes the database
    file = tmp_path / "home" / "data" / "bastion.db"
    db = sqlite3.connect(file)
    db.execute(
        "INSERT INTO queue_entries (entry_id, model, priority, payload, enqueued_at, completed)"
        " VALUES ('old', 'small:1b', 1, ?, '2026-01-01T00:00:00+00:00', 1)",
        (json.dumps({"endpoint": "/api/generate", "body": "SECRET-PROMPT"}),),
    )
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    assert b"SECRET-PROMPT" in file.read_bytes()
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        left = [f.name for f in broker.data.iterdir() if b"SECRET-PROMPT" in f.read_bytes()]
    assert left == []
