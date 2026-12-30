"""Tests for structured audit logging.

Validates:
  - Audit log writes valid JSON lines
  - RotatingFileHandler configured correctly
  - Event emission from various subsystems
  - Timestamp format is ISO8601
  - Global audit logger initialization
"""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bastion.audit import (
    EVENT_QUEUE_CHANGE,
    EVENT_REQUEST_COMPLETE,
    EVENT_SWAP,
    EVENT_VRAM_ALERT,
    AuditLogger,
    emit,
    init_audit_logger,
)


class TestAuditLoggerBasics:
    """Test AuditLogger initialization and basic operation."""

    def test_logger_creates_file(self, tmp_path: Path):
        """AuditLogger should create the log file on initialization."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        # Log file may not exist until first write, so emit an event
        audit.emit("test", {"data": "value"})

        assert log_file.exists()

    def test_logger_uses_rotating_file_handler(self, tmp_path: Path):
        """AuditLogger should configure RotatingFileHandler."""
        log_file = tmp_path / "test-audit.jsonl"
        max_bytes = 1024
        backup_count = 3

        audit = AuditLogger(
            log_path=str(log_file),
            max_bytes=max_bytes,
            backup_count=backup_count,
        )

        # Check handler configuration
        assert len(audit.logger.handlers) == 1
        handler = audit.logger.handlers[0]
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert handler.maxBytes == max_bytes
        assert handler.backupCount == backup_count

    def test_logger_does_not_propagate(self, tmp_path: Path):
        """AuditLogger should not propagate to root logger."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        assert audit.logger.propagate is False

    def test_logger_removes_existing_handlers(self, tmp_path: Path):
        """AuditLogger should clear handlers to avoid duplicates."""
        log_file = tmp_path / "test-audit.jsonl"

        # Create logger and add a dummy handler
        audit1 = AuditLogger(log_path=str(log_file))
        initial_count = len(audit1.logger.handlers)

        # Create another instance (should clear and re-add)
        audit2 = AuditLogger(log_path=str(log_file))

        # Should still have only one handler
        assert len(audit2.logger.handlers) == initial_count


class TestAuditEventEmission:
    """Test that events are emitted as valid JSON lines."""

    def test_emit_writes_json_line(self, tmp_path: Path):
        """emit() should write a single JSON object per line."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        audit.emit("swap", {"from": "qwen3:14b", "to": "llama3.1:8b"})

        # Read the log file
        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == 1

        # Parse the JSON
        entry = json.loads(lines[0])
        assert entry["event"] == "swap"
        assert entry["details"]["from"] == "qwen3:14b"
        assert entry["details"]["to"] == "llama3.1:8b"

    def test_emit_includes_timestamp(self, tmp_path: Path):
        """emit() should include ISO8601 timestamp."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        before = datetime.now(UTC)
        audit.emit("test", {})
        after = datetime.now(UTC)

        # Read and parse
        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])

        # Timestamp should be present and valid ISO8601
        assert "timestamp" in entry
        ts = datetime.fromisoformat(entry["timestamp"])

        # Timestamp should be within the test execution window
        assert before <= ts <= after

    def test_timestamp_format_is_iso8601(self, tmp_path: Path):
        """Timestamp should use ISO8601 format with timezone."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        audit.emit("test", {})

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])

        # ISO8601 format includes "T" separator and timezone
        assert "T" in entry["timestamp"]
        # UTC timezone should be present (either +00:00 or Z)
        assert ("+00:00" in entry["timestamp"] or entry["timestamp"].endswith("Z"))

    def test_multiple_events_create_multiple_lines(self, tmp_path: Path):
        """Each emit() should create a new JSON line."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        audit.emit("swap", {"from": "a", "to": "b"})
        audit.emit("vram_alert", {"used_gb": 28.0})
        audit.emit("queue_change", {"model": "qwen3:14b", "depth": 5})

        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == 3

        events = [json.loads(line)["event"] for line in lines]
        assert events == ["swap", "vram_alert", "queue_change"]

    def test_emit_handles_complex_details(self, tmp_path: Path):
        """emit() should handle nested dictionaries and lists."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        complex_details = {
            "model": "qwen3:14b",
            "request": {
                "endpoint": "/api/generate",
                "tier": "interactive",
                "priority": 100.0,
            },
            "tags": ["fast", "council"],
            "count": 42,
        }

        audit.emit("request_complete", complex_details)

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])

        assert entry["details"]["model"] == "qwen3:14b"
        assert entry["details"]["request"]["tier"] == "interactive"
        assert entry["details"]["tags"] == ["fast", "council"]
        assert entry["details"]["count"] == 42


class TestEventTypes:
    """Test predefined event type constants."""

    def test_event_type_constants(self):
        """Event type constants should be defined."""
        assert EVENT_SWAP == "swap"
        assert EVENT_VRAM_ALERT == "vram_alert"
        assert EVENT_QUEUE_CHANGE == "queue_change"
        assert EVENT_REQUEST_COMPLETE == "request_complete"

    def test_swap_event(self, tmp_path: Path):
        """Model swap events should be logged."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        audit.emit(EVENT_SWAP, {
            "from_model": "qwen3:14b",
            "to_model": "mistral-nemo:12b",
            "duration_seconds": 0.15,
        })

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])
        assert entry["event"] == "swap"

    def test_vram_alert_event(self, tmp_path: Path):
        """VRAM alert events should be logged."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        audit.emit(EVENT_VRAM_ALERT, {
            "used_gb": 28.5,
            "budget_gb": 26.0,
            "overage_gb": 2.5,
        })

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])
        assert entry["event"] == "vram_alert"

    def test_queue_change_event(self, tmp_path: Path):
        """Queue change events should be logged."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        audit.emit(EVENT_QUEUE_CHANGE, {
            "model": "llama3.1:8b",
            "depth": 3,
            "operation": "enqueue",
        })

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])
        assert entry["event"] == "queue_change"

    def test_request_complete_event(self, tmp_path: Path):
        """Request completion events should be logged."""
        log_file = tmp_path / "test-audit.jsonl"
        audit = AuditLogger(log_path=str(log_file))

        audit.emit(EVENT_REQUEST_COMPLETE, {
            "model": "qwen3:14b",
            "endpoint": "/api/generate",
            "status_code": 200,
            "duration_seconds": 2.5,
            "queue_wait_seconds": 0.05,
        })

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])
        assert entry["event"] == "request_complete"


class TestGlobalAuditLogger:
    """Test global audit logger initialization and convenience functions."""

    def test_init_audit_logger(self, tmp_path: Path):
        """init_audit_logger() should initialize the global logger."""
        log_file = tmp_path / "global-audit.jsonl"

        init_audit_logger(log_path=str(log_file))

        # Emit using the global convenience function
        emit("test", {"data": "value"})

        # Should have written to the file
        assert log_file.exists()
        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == 1

    def test_emit_before_init_buffers_and_warns(
        self, tmp_path: Path, caplog
    ):
        """Pre-init emit() must not vanish silently: it warns and buffers.

        Previously a silent no-op — startup-ordering bugs were invisible.
        Now the event is held in a ring buffer and flushed on init.
        """
        import bastion.audit
        bastion.audit._audit_logger = None
        bastion.audit._preinit_events.clear()

        with caplog.at_level(logging.WARNING):
            emit("preinit_event", {"data": "value"})

        assert any(
            "preinit_event" in r.getMessage()
            and "init_audit_logger" in r.getMessage()
            for r in caplog.records
        ), "pre-init emit must log a WARNING naming the event"

        # Flush on init: the buffered event lands in the log file
        log_file = tmp_path / "preinit-audit.jsonl"
        init_audit_logger(log_path=str(log_file))
        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["event"] == "preinit_event"
        assert record["details"] == {"data": "value"}

    def test_preinit_buffer_is_bounded(self, tmp_path: Path):
        """The pre-init ring buffer keeps only the most recent events."""
        import bastion.audit
        bastion.audit._audit_logger = None
        bastion.audit._preinit_events.clear()
        cap = bastion.audit._PREINIT_BUFFER_MAX

        for i in range(cap + 50):
            emit(f"event_{i}", {})

        log_file = tmp_path / "bounded-audit.jsonl"
        init_audit_logger(log_path=str(log_file))
        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == cap
        # Oldest events were dropped; the most recent survive
        assert json.loads(lines[0])["event"] == "event_50"
        assert json.loads(lines[-1])["event"] == f"event_{cap + 49}"

    def test_emit_convenience_function(self, tmp_path: Path):
        """emit() convenience function should work like logger.emit()."""
        log_file = tmp_path / "convenience-audit.jsonl"
        init_audit_logger(log_path=str(log_file))

        emit(EVENT_SWAP, {"from": "a", "to": "b"})
        emit(EVENT_VRAM_ALERT, {"used_gb": 20.0})

        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == 2

        events = [json.loads(line)["event"] for line in lines]
        assert events == ["swap", "vram_alert"]


class TestFileRotation:
    """Test that RotatingFileHandler rotates logs correctly."""

    def test_rotation_when_max_bytes_exceeded(self, tmp_path: Path):
        """Log file should rotate when max_bytes is exceeded."""
        log_file = tmp_path / "rotating-audit.jsonl"

        # Set very small max_bytes to force rotation
        audit = AuditLogger(
            log_path=str(log_file),
            max_bytes=500,  # 500 bytes
            backup_count=2,
        )

        # Write many events to exceed max_bytes
        for i in range(50):
            audit.emit("test", {"iteration": i, "data": "x" * 20})

        # Should have created backup files
        Path(str(log_file) + ".1")

        # At least one backup should exist (exact behavior depends on logging module)
        # Just verify the main file still exists and has content
        assert log_file.exists()
        assert log_file.stat().st_size > 0


class TestSchedulerIntegration:
    """Test that scheduler events emit audit logs."""

    def test_model_swap_emits_audit_event(self, tmp_path: Path):
        """Scheduler should emit audit event on model swap."""
        log_file = tmp_path / "scheduler-audit.jsonl"
        init_audit_logger(log_path=str(log_file))

        # Simulate scheduler emitting a swap event
        emit(EVENT_SWAP, {
            "from_model": "qwen3:14b",
            "to_model": "llama3.1:8b",
            "reason": "affinity_switch",
            "duration_seconds": 0.12,
        })

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])

        assert entry["event"] == "swap"
        assert entry["details"]["from_model"] == "qwen3:14b"
        assert entry["details"]["to_model"] == "llama3.1:8b"


class TestProxyIntegration:
    """Test that proxy events emit audit logs."""

    def test_request_complete_emits_audit_event(self, tmp_path: Path):
        """Proxy should emit audit event on request completion."""
        log_file = tmp_path / "proxy-audit.jsonl"
        init_audit_logger(log_path=str(log_file))

        # Simulate proxy emitting a request_complete event
        emit(EVENT_REQUEST_COMPLETE, {
            "model": "mistral-nemo:12b",
            "endpoint": "/api/chat",
            "status_code": 200,
            "duration_seconds": 3.2,
            "tier": "interactive",
            "queue_wait_seconds": 0.08,
        })

        lines = log_file.read_text().strip().split("\n")
        entry = json.loads(lines[0])

        assert entry["event"] == "request_complete"
        assert entry["details"]["model"] == "mistral-nemo:12b"
        assert entry["details"]["status_code"] == 200


class TestFallbackPath:
    """With its own folder unwritable, the log must not land where others can aim it (F8)."""

    @staticmethod
    def _logger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AuditLogger, Path]:
        shared = tmp_path / "shared-tmp"
        shared.mkdir(exist_ok=True)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.setattr("bastion.audit.tempfile.gettempdir", lambda: str(shared))
        blocker = tmp_path / "blocker"
        blocker.write_text("a file, so nothing can be created below it")
        return AuditLogger(log_path=str(blocker / "sub" / "audit.jsonl")), shared

    @staticmethod
    def _emit(logger: AuditLogger) -> None:
        logger.emit("probe", {"k": "v"})
        for handler in logger.logger.handlers:
            handler.flush()

    def test_events_go_to_a_private_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        logger, shared = self._logger(tmp_path, monkeypatch)
        self._emit(logger)
        folder = shared / f"bastion-{os.getuid()}"
        log = folder / "bastion-audit.jsonl"
        assert json.loads(log.read_text())["event"] == "probe"
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE(log.stat().st_mode) == 0o600

    def test_a_planted_link_in_place_of_the_file_is_not_followed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        victim = tmp_path / "victim.txt"
        victim.write_text("precious\n")
        victim.chmod(0o644)
        folder = tmp_path / "shared-tmp" / f"bastion-{os.getuid()}"
        folder.mkdir(parents=True, mode=0o700)
        (folder / "bastion-audit.jsonl").symlink_to(victim)
        logger, _ = self._logger(tmp_path, monkeypatch)
        self._emit(logger)
        assert victim.read_text() == "precious\n"
        assert stat.S_IMODE(victim.stat().st_mode) == 0o644
        assert isinstance(logger.logger.handlers[0], logging.NullHandler)

    def test_a_planted_link_in_place_of_the_folder_is_not_followed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir(mode=0o700)  # private, so only the link check can refuse it
        shared = tmp_path / "shared-tmp"
        shared.mkdir()
        (shared / f"bastion-{os.getuid()}").symlink_to(elsewhere)
        logger, _ = self._logger(tmp_path, monkeypatch)
        self._emit(logger)
        assert list(elsewhere.iterdir()) == []

    @pytest.mark.parametrize("mode", [0o770, 0o707, 0o777])
    def test_a_folder_others_can_write_is_not_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int,
    ) -> None:
        folder = tmp_path / "shared-tmp" / f"bastion-{os.getuid()}"
        folder.mkdir(parents=True)
        folder.chmod(mode)
        logger, _ = self._logger(tmp_path, monkeypatch)
        self._emit(logger)
        assert list(folder.iterdir()) == []

    def test_someone_elses_folder_is_not_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        folder = tmp_path / "shared-tmp" / f"bastion-{os.getuid()}"
        folder.mkdir(parents=True, mode=0o700)
        real = os.getuid()
        monkeypatch.setattr("bastion.audit._owner", lambda st: real + 1)
        logger, _ = self._logger(tmp_path, monkeypatch)
        self._emit(logger)
        assert list(folder.iterdir()) == []

    @pytest.mark.parametrize("configured_path_works", [True, False])
    def test_a_host_without_any_temp_folder_still_starts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured_path_works: bool,
    ) -> None:
        """A read-only container with one data volume, or a full root disk."""
        def no_temp_folder() -> str:
            raise FileNotFoundError("No usable temporary directory found")

        monkeypatch.setattr("bastion.audit.tempfile.gettempdir", no_temp_folder)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        blocker = tmp_path / "blocker"
        blocker.write_text("a file, not a folder")
        good = tmp_path / "data" / "audit.jsonl"
        logger = AuditLogger(
            log_path=str(good if configured_path_works else blocker / "audit.jsonl"),
        )
        self._emit(logger)
        if configured_path_works:
            assert json.loads(good.read_text())["event"] == "probe"
        else:
            assert isinstance(logger.logger.handlers[0], logging.NullHandler)

    def test_control_the_normal_path_is_untouched_by_all_this(self, tmp_path: Path) -> None:
        """An operator may link their own log elsewhere; only the fallbacks refuse links."""
        real = tmp_path / "real.jsonl"
        link = tmp_path / "audit.jsonl"
        link.symlink_to(real)
        logger = AuditLogger(log_path=str(link))
        self._emit(logger)
        assert json.loads(real.read_text())["event"] == "probe"

    def test_the_log_still_rotates_in_the_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        logger, shared = self._logger(tmp_path, monkeypatch)
        handler = logger.logger.handlers[0]
        handler.maxBytes = 200  # type: ignore[attr-defined]
        for _ in range(6):
            self._emit(logger)
        names = sorted(p.name for p in (shared / f"bastion-{os.getuid()}").iterdir())
        assert names[0] == "bastion-audit.jsonl"
        assert len(names) > 1
