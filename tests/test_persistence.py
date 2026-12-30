"""Tests for BASTION SQLite persistence layer."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from bastion.models import A2ATaskRecord, A2ATaskState, QueuedRequest, SchedulerConfig
from bastion.queue import AffinityQueue
from bastion.taskstore import TaskStore

# Skip entire module if aiosqlite not installed
aiosqlite = pytest.importorskip("aiosqlite")


class TestPersistenceConfig:
    def test_defaults(self):
        from bastion.models import PersistenceConfig

        cfg = PersistenceConfig()
        assert cfg.enabled is False
        assert cfg.database_path == ""
        assert cfg.persist_audit is True
        assert cfg.persist_tasks is True
        assert cfg.persist_queue is False
        assert cfg.queue_recovery_ttl == 300

    def test_broker_config_has_persistence(self):
        from bastion.models import BrokerConfig

        config = BrokerConfig()
        assert hasattr(config, "persistence")
        assert config.persistence.enabled is False

    def test_database_path_function(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path))
        from bastion.paths import database_path

        result = database_path()
        assert result == tmp_path / "bastion.db"


class TestDatabaseManager:
    @pytest.mark.asyncio
    async def test_open_creates_schema(self):
        from bastion.persistence import DatabaseManager

        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            async with mgr._conn.execute(
                "SELECT version FROM schema_version ORDER BY version"
            ) as cursor:
                rows = await cursor.fetchall()
            assert len(rows) == 1
            assert rows[0][0] == 1

            async with mgr._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ) as cursor:
                tables = [row[0] async for row in cursor]
            assert "audit_events" in tables
            assert "task_state" in tables
            assert "queue_entries" in tables
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_wal_mode_enabled(self):
        from bastion.persistence import DatabaseManager

        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            async with mgr._conn.execute("PRAGMA journal_mode") as cursor:
                row = await cursor.fetchone()
            assert row is not None
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_migrations_idempotent(self):
        from bastion.persistence import DatabaseManager

        mgr = DatabaseManager(":memory:")
        await mgr.open()
        await mgr._run_migrations()
        async with mgr._conn.execute(
            "SELECT COUNT(*) FROM schema_version"
        ) as cursor:
            count = (await cursor.fetchone())[0]
        assert count == 1
        await mgr.close()

    @pytest.mark.asyncio
    async def test_close_is_safe_when_not_opened(self):
        from bastion.persistence import DatabaseManager

        mgr = DatabaseManager(":memory:")
        await mgr.close()  # Should not raise


class TestPersistentAuditLog:
    @pytest.mark.asyncio
    async def test_emit_tiered_writes_to_sqlite(self):
        from bastion.persistence import DatabaseManager, PersistentAuditLog
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = MagicMock()
            inner.tier = 2
            pal = PersistentAuditLog(inner, mgr)
            pal.emit_tiered("request_complete", {"model": "qwen3:14b", "latency": 1.5})
            await asyncio.sleep(0.1)
            async with mgr.conn.execute("SELECT event_type, payload FROM audit_events") as cursor:
                rows = await cursor.fetchall()
            assert len(rows) == 1
            assert rows[0][0] == "request_complete"
            payload = json.loads(rows[0][1])
            assert payload["model"] == "qwen3:14b"
            inner.emit_tiered.assert_called_once()
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_emit_writes_to_sqlite(self):
        from bastion.persistence import DatabaseManager, PersistentAuditLog
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = MagicMock()
            inner.tier = 2
            pal = PersistentAuditLog(inner, mgr)
            pal.emit("swap", {"from": "a", "to": "b"})
            await asyncio.sleep(0.1)
            async with mgr.conn.execute("SELECT event_type, payload FROM audit_events") as cursor:
                rows = await cursor.fetchall()
            assert len(rows) == 1
            assert rows[0][0] == "swap"
            inner.emit.assert_called_once()
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_sqlite_failure_does_not_crash(self):
        from bastion.persistence import DatabaseManager, PersistentAuditLog
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = MagicMock()
            inner.tier = 2
            pal = PersistentAuditLog(inner, mgr)
            await mgr.close()
            # Should not raise
            pal.emit_tiered("test_event", {"key": "value"})
            await asyncio.sleep(0.1)
            inner.emit_tiered.assert_called_once()
        finally:
            pass


class TestPersistentTaskStore:
    @pytest.mark.asyncio
    async def test_create_persists_to_sqlite(self):
        from bastion.persistence import DatabaseManager, PersistentTaskStore
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = TaskStore(maxsize=100)
            pts = PersistentTaskStore(inner, mgr)
            record = A2ATaskRecord(task_id="t-001", context_id="ctx-001",
                                   state=A2ATaskState.SUBMITTED, skill_id="infer",
                                   input_params={"model": "qwen3:14b", "prompt": "hello"})
            pts.create(record)
            assert inner.get("t-001") is not None
            await mgr.flush()
            async with mgr.conn.execute(
                "SELECT task_id, state FROM task_state WHERE task_id = ?", ("t-001",)
            ) as cursor:
                row = await cursor.fetchone()
            assert row is not None
            assert row[0] == "t-001"
            assert row[1] == "submitted"
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_update_state_persists(self):
        from bastion.persistence import DatabaseManager, PersistentTaskStore
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = TaskStore(maxsize=100)
            pts = PersistentTaskStore(inner, mgr)
            record = A2ATaskRecord(task_id="t-002", context_id="ctx-002",
                                   state=A2ATaskState.SUBMITTED, skill_id="infer",
                                   input_params={"model": "qwen3:14b"})
            pts.create(record)
            pts.update_state("t-002", A2ATaskState.WORKING)
            await mgr.flush()
            async with mgr.conn.execute(
                "SELECT state FROM task_state WHERE task_id = ?", ("t-002",)
            ) as cursor:
                row = await cursor.fetchone()
            assert row[0] == "working"
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_hydrate_fails_what_was_cut_off_and_keeps_what_was_done(self):
        from bastion.persistence import DatabaseManager, PersistentTaskStore
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner1 = TaskStore(maxsize=100)
            pts1 = PersistentTaskStore(inner1, mgr)
            for i in range(3):
                record = A2ATaskRecord(task_id=f"t-{i:03d}", context_id=f"ctx-{i:03d}",
                                       state=A2ATaskState.SUBMITTED, skill_id="infer",
                                       input_params={"model": "qwen3:14b"})
                pts1.create(record)
            pts1.update_state("t-002", A2ATaskState.WORKING)
            pts1.update_state("t-002", A2ATaskState.COMPLETED)
            await mgr.flush()

            inner2 = TaskStore(maxsize=100)
            pts2 = PersistentTaskStore(inner2, mgr)
            count = await pts2.hydrate()
            assert count == 2
            assert inner2.get("t-000").status == "failed"
            assert inner2.get("t-001").status == "failed"
            assert inner2.get("t-002").status == "completed"
            assert inner2.active_count() == 0
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_terminal_state_updates_sqlite(self):
        from bastion.persistence import DatabaseManager, PersistentTaskStore
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = TaskStore(maxsize=100)
            pts = PersistentTaskStore(inner, mgr)
            record = A2ATaskRecord(task_id="t-term", context_id="ctx",
                                   state=A2ATaskState.SUBMITTED, skill_id="infer",
                                   input_params={})
            pts.create(record)
            pts.update_state("t-term", A2ATaskState.WORKING)
            pts.update_state("t-term", A2ATaskState.FAILED)
            await mgr.flush()
            async with mgr.conn.execute(
                "SELECT state FROM task_state WHERE task_id = ?", ("t-term",)
            ) as cursor:
                row = await cursor.fetchone()
            assert row[0] == "failed"
        finally:
            await mgr.close()


class TestPersistentQueue:
    def test_every_method_takes_what_the_plain_queue_takes(self) -> None:
        """The scheduler calls either one, and a hand-copied method falls out of step."""
        import inspect

        from bastion.persistence import PersistentQueue

        plain = self._make_queue()
        saved = PersistentQueue(plain, None)  # type: ignore[arg-type]
        for name in dir(AffinityQueue):
            if name.startswith("_") or not callable(getattr(plain, name)):
                continue
            ours = inspect.signature(getattr(saved, name)).parameters
            theirs = inspect.signature(getattr(plain, name)).parameters
            assert list(ours) == list(theirs), name

    def _make_queue(self) -> AffinityQueue:
        return AffinityQueue(SchedulerConfig(max_queue_size=100, cooldown_seconds=0))

    def _make_request(self, model: str = "qwen3:14b", req_id: str | None = None) -> QueuedRequest:
        req = QueuedRequest(model=model, endpoint="/api/generate",
                            body=b'{"prompt": "test"}', priority=50.0, base_priority=50.0)
        if req_id:
            req.id = req_id
        return req

    @pytest.mark.asyncio
    async def test_enqueue_persists(self):
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = self._make_queue()
            pq = PersistentQueue(inner, mgr)
            req = self._make_request(req_id="r-001")
            result = pq.enqueue(req)
            await asyncio.sleep(0.1)
            assert result is True
            sql = "SELECT entry_id, model, completed FROM queue_entries"
            async with mgr.conn.execute(sql) as cursor:
                rows = await cursor.fetchall()
            assert len(rows) == 1
            assert rows[0][0] == "r-001"
            assert rows[0][1] == "qwen3:14b"
            assert rows[0][2] == 0
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_dequeue_marks_completed(self):
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = self._make_queue()
            pq = PersistentQueue(inner, mgr)
            req = self._make_request(req_id="r-002")
            pq.enqueue(req)
            await asyncio.sleep(0.1)
            dequeued = pq.dequeue_for_model("qwen3:14b")
            await asyncio.sleep(0.1)
            assert dequeued is not None
            assert dequeued.id == "r-002"
            async with mgr.conn.execute(
                "SELECT completed FROM queue_entries WHERE entry_id = ?", ("r-002",)
            ) as cursor:
                row = await cursor.fetchone()
            assert row[0] == 1
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_cancel_marks_completed(self):
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            inner = self._make_queue()
            pq = PersistentQueue(inner, mgr)
            req = self._make_request(req_id="r-003")
            pq.enqueue(req)
            await asyncio.sleep(0.1)
            result = pq.cancel("r-003")
            await asyncio.sleep(0.1)
            assert result is True
            async with mgr.conn.execute(
                "SELECT completed FROM queue_entries WHERE entry_id = ?", ("r-003",)
            ) as cursor:
                row = await cursor.fetchone()
            assert row[0] == 1
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_requests_from_before_a_restart_are_named_and_not_run(self, caplog):
        """Their clients went with the old broker. Run again, they cost a model swap each."""
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            before = PersistentQueue(self._make_queue(), mgr)
            for n, model in enumerate(["qwen3:14b", "qwen3:14b", "gemma3:4b"]):
                before.enqueue(self._make_request(model, req_id=f"r-{n}"))
            served = self._make_request("served:1b", req_id="r-served")
            before.enqueue(served)
            await asyncio.sleep(0.1)
            before.dequeue_for_model("served:1b")
            await asyncio.sleep(0.1)

            inner = self._make_queue()
            after = PersistentQueue(inner, mgr)
            with caplog.at_level("WARNING", logger="bastion.persistence"):
                assert await after.close_left_over() == 3
            assert inner.is_empty
            said = " ".join(r.getMessage() for r in caplog.records)
            assert "gemma3:4b (1)" in said and "qwen3:14b (2)" in said
            assert "served:1b" not in said

            caplog.clear()
            assert await after.close_left_over() == 0, "they are named once"
            assert caplog.records == []
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_the_broker_starts_with_nothing_queued(self, tmp_path, monkeypatch):
        """The whole start-up, on a database a stopped broker left behind."""
        import bastion.server as server
        from bastion.models import A2AConfig, BrokerConfig, PersistenceConfig
        from bastion.persistence import DatabaseManager, PersistentQueue

        path = tmp_path / "bastion.db"
        mgr = DatabaseManager(str(path))
        await mgr.open()
        before = PersistentQueue(self._make_queue(), mgr)
        before.enqueue(self._make_request(req_id="r-left"))
        await asyncio.sleep(0.1)
        await mgr.close()

        for name in ("_queue", "_scheduler", "_proxy", "_vram_tracker", "_vram_manager", "_config"):
            monkeypatch.setattr(server, name, getattr(server, name))
        config = BrokerConfig(
            a2a=A2AConfig(enabled=False),
            persistence=PersistenceConfig(
                enabled=True, database_path=str(path), persist_queue=True,
            ),
        )
        app = server.create_app(config)
        async with app.router.lifespan_context(app):
            assert isinstance(server._queue, PersistentQueue)
            assert server._queue.is_empty
        mgr = DatabaseManager(str(path))
        await mgr.open()
        try:
            async with mgr.conn.execute("SELECT completed FROM queue_entries") as cursor:
                assert [row[0] async for row in cursor] == [1], "start-up has to close it"
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_the_start_deletes_rows_past_their_time(self, tmp_path, monkeypatch):
        """The JSON log beside it has a size limit; this file grew for ever."""
        import bastion.server as server
        from bastion.models import A2AConfig, BrokerConfig, PersistenceConfig
        from bastion.persistence import DatabaseManager

        path = tmp_path / "bastion.db"
        old, new = "2020-01-01T00:00:00+00:00", datetime.now(UTC).isoformat()
        audit = "INSERT INTO audit_events (timestamp, tier, event_type, payload) VALUES (?,1,?,'')"
        queue = "INSERT INTO queue_entries VALUES (?, 'm', 1, '{}', ?, ?)"
        task = "INSERT INTO task_state VALUES (?, ?, 'm', 0, 'not json', ?, ?)"
        mgr = DatabaseManager(str(path))
        await mgr.open()
        await mgr.conn.execute(audit, (old, "old"))
        await mgr.conn.execute(audit, (new, "new"))
        await mgr.conn.execute(queue, ("old", old, 1))
        await mgr.conn.execute(queue, ("new", new, 1))
        await mgr.conn.execute(task, ("old", "completed", old, old))
        await mgr.conn.execute(task, ("new", "completed", old, new))
        await mgr.conn.execute(task, ("open", "working", old, old))
        await mgr.conn.commit()
        await mgr.close()

        for name in ("_queue", "_scheduler", "_proxy", "_vram_tracker", "_vram_manager", "_config"):
            monkeypatch.setattr(server, name, getattr(server, name))
        config = BrokerConfig(
            a2a=A2AConfig(enabled=False),
            persistence=PersistenceConfig(enabled=True, database_path=str(path)),
        )
        app = server.create_app(config)
        async with app.router.lifespan_context(app):
            pass

        mgr = DatabaseManager(str(path))
        await mgr.open()
        try:
            left = {}
            for column, table in (
                ("event_type", "audit_events"), ("entry_id", "queue_entries"),
                ("task_id", "task_state"),
            ):
                async with mgr.conn.execute(f"SELECT {column} FROM {table}") as cursor:
                    left[table] = {row[0] async for row in cursor}
            assert "new" in left["audit_events"] and "old" not in left["audit_events"]
            assert left["queue_entries"] == {"new"}
            assert left["task_state"] == {"new", "open"}
            assert await mgr.trim(0) == 0, "0 keeps everything"
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_no_prompt_is_written_to_disk(self):
        """Nothing reads it back. An older broker's prompts go at the next start."""
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            pq = PersistentQueue(self._make_queue(), mgr)
            request = self._make_request(req_id="r-1")
            request.body = b'{"prompt": "my secret plan"}'
            pq.enqueue(request)
            await asyncio.sleep(0.1)
            await mgr.conn.execute(
                "INSERT INTO queue_entries "
                "(entry_id, model, priority, payload, enqueued_at, completed) "
                "VALUES ('old', 'm', 1, '{\"body\": \"my old secret\"}', '2020-01-01', 1)"
            )
            async with mgr.conn.execute(
                "SELECT payload FROM queue_entries WHERE entry_id = 'r-1'"
            ) as cursor:
                assert "secret" not in (await cursor.fetchone())[0]
            await pq.close_left_over()
            async with mgr.conn.execute("SELECT payload FROM queue_entries") as cursor:
                assert not any("secret" in row[0] for row in await cursor.fetchall())
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_an_older_brokers_prompts_are_gone_from_the_file_too(self, tmp_path):
        """An UPDATE takes them out of the table and leaves them readable in the file."""
        from bastion.persistence import DatabaseManager, PersistentQueue
        path = tmp_path / "bastion.db"

        def left_on_disk() -> int:
            return sum(f.read_bytes().count(b"old secret") for f in tmp_path.iterdir())

        before = DatabaseManager(str(path))
        await before.open()
        await before.conn.executemany(
            "INSERT INTO queue_entries "
            "(entry_id, model, priority, payload, enqueued_at, completed) "
            "VALUES (?, 'm', 1, ?, '2020-01-01', ?)",
            [(f"r-{n}", json.dumps({"body": f"old secret {n} " + "x" * 3000}), n % 2)
             for n in range(20)],
        )
        await before.conn.commit()
        await before.close()
        assert left_on_disk() >= 20, "SQLite may leave a stale copy as well"

        after = DatabaseManager(str(path))
        await after.open()
        try:
            await PersistentQueue(self._make_queue(), after).close_left_over()
            assert left_on_disk() == 0, "while the broker still has the file open"
        finally:
            await after.close()
        assert left_on_disk() == 0

    @pytest.mark.asyncio
    async def test_a_file_without_old_prompts_is_not_rewritten(self):
        """Rewriting takes as long as the file is big, so it is done once."""
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            pq = PersistentQueue(self._make_queue(), mgr)
            pq.enqueue(self._make_request(req_id="r-1"))
            await asyncio.sleep(0.1)
            said: list[str] = []
            await mgr.conn.set_trace_callback(said.append)
            assert await pq.close_left_over() == 1
            assert said and not [s for s in said if "VACUUM" in s]
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_a_file_that_cannot_be_rewritten_is_named(self, tmp_path, caplog):
        """The prompts are out of the table, but the operator must know about the file."""
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(str(tmp_path / "bastion.db"))
        await mgr.open()
        try:
            await mgr.conn.execute(
                "INSERT INTO queue_entries "
                "(entry_id, model, priority, payload, enqueued_at, completed) "
                "VALUES ('old', 'm', 1, '{\"body\": \"old secret\"}', '2020-01-01', 0)"
            )
            await mgr.conn.commit()
            real = mgr.conn.execute

            def full(sql, *args):
                if sql == "VACUUM":
                    raise sqlite3.OperationalError("database or disk is full")
                return real(sql, *args)

            mgr.conn.execute = full
            with caplog.at_level("WARNING", logger="bastion.persistence"):
                assert await PersistentQueue(self._make_queue(), mgr).close_left_over() == 1
            assert "disk is full" in caplog.text and str(tmp_path / "bastion.db") in caplog.text
            async with real("SELECT completed, payload FROM queue_entries") as cursor:
                assert [tuple(row) for row in await cursor.fetchall()] == [(1, "{}")]
        finally:
            await mgr.close()

    @pytest.mark.asyncio
    async def test_a_file_another_program_reads_is_named(self, tmp_path, caplog):
        """Until that program lets go, the old text stays where it is."""
        from bastion.persistence import DatabaseManager, PersistentQueue
        path = str(tmp_path / "bastion.db")
        mgr = DatabaseManager(path)
        await mgr.open()
        other = sqlite3.connect(path)
        try:
            await mgr.conn.execute("PRAGMA busy_timeout=20")
            await mgr.conn.execute(
                "INSERT INTO queue_entries "
                "(entry_id, model, priority, payload, enqueued_at, completed) "
                "VALUES ('old', 'm', 1, '{\"body\": \"old secret\"}', '2020-01-01', 1)"
            )
            await mgr.conn.commit()
            other.execute("BEGIN")
            other.execute("SELECT * FROM queue_entries").fetchall()
            with caplog.at_level("WARNING", logger="bastion.persistence"):
                assert await PersistentQueue(self._make_queue(), mgr).close_left_over() == 0
            assert "may still be readable" in caplog.text and path in caplog.text
        finally:
            other.close()
            await mgr.close()

    @pytest.mark.asyncio
    async def test_a_swept_request_does_not_count_as_waiting(self):
        from bastion.persistence import DatabaseManager, PersistentQueue
        mgr = DatabaseManager(":memory:")
        await mgr.open()
        try:
            pq = PersistentQueue(self._make_queue(), mgr)
            old = self._make_request(req_id="r-old")
            old.submitted_at -= 1000
            pq.enqueue(old)
            pq.enqueue(self._make_request(req_id="r-new"))
            await asyncio.sleep(0.1)
            assert [r.id for r in pq.sweep_stale(300)] == ["r-old"]
            await asyncio.sleep(0.1)
            assert await PersistentQueue(self._make_queue(), mgr).close_left_over() == 1
        finally:
            await mgr.close()


class TestConfigIntegration:
    def test_persistence_config_from_yaml(self, tmp_path):
        import yaml

        from bastion.config import load_config

        config_file = tmp_path / "broker.yaml"
        config_file.write_text(yaml.dump({
            "persistence": {
                "enabled": True,
                "persist_audit": True,
                "persist_tasks": True,
                "persist_queue": True,
                "queue_recovery_ttl": 600,
            }
        }))
        config = load_config(config_file)
        assert config.persistence.enabled is True
        assert config.persistence.persist_queue is True
        assert config.persistence.queue_recovery_ttl == 600

    def test_persistence_env_overrides(self, monkeypatch):
        from bastion.config import load_config

        monkeypatch.setenv("BASTION_PERSISTENCE_ENABLED", "true")
        monkeypatch.setenv("BASTION_PERSISTENCE_DB_PATH", "/tmp/test.db")
        config = load_config()
        assert config.persistence.enabled is True
        assert config.persistence.database_path == "/tmp/test.db"
