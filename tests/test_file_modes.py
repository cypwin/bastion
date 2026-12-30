"""What the broker writes is for its owner alone, from the first byte on.

At tier 3 the audit log holds whole prompts and answers, and the database holds the
answers of agent tasks. A mode set once at the start is lost at the first rotation.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from bastion import audit
from bastion.paths import data_dir, harden_audit_log
from tests.live_run_a import LiveBroker, StandInOllama


@pytest.fixture(autouse=True)
def _open_umask() -> Iterator[None]:
    before = os.umask(0o002)
    yield
    os.umask(before)


@pytest.fixture
def _own_audit_logger(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(audit, "_audit_logger", None)
    audit_log = logging.getLogger("bastion.audit")
    before = audit_log.handlers[:]
    yield
    for handler in audit_log.handlers:
        handler.close()
    audit_log.handlers[:] = before


def _mode(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


@pytest.mark.usefixtures("_own_audit_logger")
def test_the_audit_log_stays_private_when_it_rotates(tmp_path: Path) -> None:
    logger = audit.AuditLogger(str(tmp_path / "audit.jsonl"), max_bytes=400, backup_count=2, tier=3)
    for n in range(8):
        logger.emit_tiered("request_complete", {"n": n}, prompt="a private thought " * 5)
    files = {file.name: _mode(file) for file in tmp_path.iterdir()}
    assert files == {
        "audit.jsonl": "0o600", "audit.jsonl.1": "0o600", "audit.jsonl.2": "0o600",
    }


def test_everything_a_running_broker_writes_is_private(tmp_path: Path) -> None:
    ollama = StandInOllama().start()
    config = {"persistence": {"enabled": True, "persist_queue": True}, "audit": {"tier": 3}}
    try:
        with LiveBroker(tmp_path, ollama.port, config=config, umask=0o002) as broker:
            call = {"model": "small:1b", "prompt": "hi", "stream": False}
            assert broker.post("/api/generate", call)[0] == 200
            broker.wait_until((broker.data / "bastion-vram-journal.jsonl").exists)
            found = {file.name: _mode(file) for file in broker.data.iterdir()}
            folder = _mode(broker.data)
    finally:
        ollama.stop()
    assert {"bastion-audit.jsonl", "bastion.db", "bastion.db-wal"} <= set(found)
    assert set(found.values()) == {"0o600"}, found
    assert folder == "0o700"


def test_what_an_older_version_left_open_is_closed_at_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BASTION_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    folder = tmp_path / "bastion"
    folder.mkdir()
    names = ["bastion-audit.jsonl", "bastion-audit.jsonl.3", "bastion-vram-journal.jsonl",
             "bastion.db", "bastion.db-wal"]
    for name in names:
        (folder / name).touch()
    assert _mode(folder) == "0o775"
    harden_audit_log()
    assert _mode(folder) == "0o700"
    assert {_mode(folder / name) for name in names} == {"0o600"}


def test_a_folder_the_user_named_keeps_its_own_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It may hold other programs' files too. Ours in it are private one by one."""
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path))
    tmp_path.chmod(0o755)
    (data_dir() / "bastion-audit.jsonl").touch()
    harden_audit_log()
    assert _mode(tmp_path) == "0o755"
    assert _mode(tmp_path / "bastion-audit.jsonl") == "0o600"
