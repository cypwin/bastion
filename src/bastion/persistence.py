"""Optional SQLite persistence for BASTION.

Provides DatabaseManager (connection lifecycle + migrations) and persistent
wrappers for AuditLogger, TaskStore, and AffinityQueue. All wrappers use
composition: reads stay in-memory, writes dual-write to SQLite.

Requires: pip install "bastion-broker[persistence]"  (aiosqlite)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from bastion.models import A2ATaskRecord, A2ATaskState
from bastion.paths import open_private
from bastion.taskstore import CUT_OFF

logger = logging.getLogger(__name__)

# How long a stop waits for the writes that are left. One that has begun may take
# SQLite's own 5 s more, and service managers kill what does not stop in time.
_LAST_WRITES_SECONDS = 3.0

_ENDED = frozenset({A2ATaskState.COMPLETED, A2ATaskState.FAILED, A2ATaskState.CANCELED})

MIGRATIONS: dict[int, list[str]] = {
    1: [
        """CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            tier INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            model TEXT,
            client_ip TEXT,
            content_hash TEXT,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )""",
        "CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_events(timestamp)",
        "CREATE INDEX IF NOT EXISTS idx_audit_event_type ON audit_events(event_type)",
        """CREATE TABLE IF NOT EXISTS task_state (
            task_id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            model TEXT,
            priority INTEGER NOT NULL DEFAULT 0,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_task_state ON task_state(state)",
        """CREATE TABLE IF NOT EXISTS queue_entries (
            entry_id TEXT PRIMARY KEY,
            model TEXT NOT NULL,
            priority INTEGER NOT NULL,
            payload TEXT NOT NULL,
            enqueued_at TEXT NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX IF NOT EXISTS idx_queue_pending ON queue_entries(completed, enqueued_at)",
    ],
}


# Rows nothing reads any more. A waiting request or an open task is none, however old.
_TRIM = (
    "DELETE FROM audit_events WHERE timestamp < ?",
    "DELETE FROM queue_entries WHERE completed = 1 AND enqueued_at < ?",
    "DELETE FROM task_state WHERE state IN ('completed', 'failed', 'canceled') "
    "AND updated_at < ?",
)


class DatabaseManager:
    """Owns the aiosqlite connection lifecycle and runs migrations."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._turn = asyncio.Lock()
        # The event loop holds only a weak reference to a task.
        self._writes: set[asyncio.Task[None]] = set()

    async def open(self) -> None:
        """Open connection, enable WAL mode, run migrations."""
        if self._db_path != ":memory:":
            self._keep_private()
        self._conn = await aiosqlite.connect(self._db_path)
        try:
            await self._conn.execute("PRAGMA journal_mode=WAL")
            # Overwrite what is deleted: a dropped row can hold an answer.
            await self._conn.execute("PRAGMA secure_delete=ON")
            await self._ensure_schema_version_table()
            await self._run_migrations()
        except BaseException:
            await self.close()  # its thread would keep the process from ending
            raise

    def _keep_private(self) -> None:
        """Close the file to other users. SQLite gives its side files the same mode."""
        with contextlib.suppress(OSError):  # connecting says what is wrong with the path
            os.close(open_private(self._db_path, os.O_RDWR | os.O_CREAT))
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(OSError):
                os.chmod(self._db_path + suffix, 0o600)

    async def rewrite(self) -> None:
        """Write the whole file anew, so that nothing taken out of a table stays in it.

        SQLite leaves old text readable in the file until something else needs the
        space. This takes as long as the file is big, and as much free disk again.
        """
        try:
            await self.conn.execute("VACUUM")
            async with self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cursor:
                busy, *_ = await cursor.fetchone() or (0,)
            if busy:
                raise RuntimeError("another program has it open")
        except Exception as e:
            logger.warning(
                "Old prompts are out of the database but may still be readable in %s: %s. "
                "Run VACUUM on it later", self._db_path, e,
            )

    async def undo(self) -> None:
        """Leave a transaction that failed half-way."""
        with contextlib.suppress(Exception):
            await self.conn.rollback()

    def write_soon(self, write: Callable[..., Awaitable[None]], *args: Any) -> None:
        """Run ``write(*args)`` in the background, after the writes that wait already.

        One at a time, because what the connection has been given can't be taken back.
        While another program has the database locked, each write waits for SQLite's
        whole time limit, and a stop would have to sit through all of them.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def in_turn() -> None:
            async with self._turn:
                await write(*args)

        task = loop.create_task(in_turn())
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    async def flush(self) -> None:
        """Wait until the database holds everything written so far."""
        while self._writes:
            await asyncio.wait(self._writes)

    async def trim(self, keep_days: int) -> int:
        """Delete what ended more than *keep_days* ago; say how many rows went.

        0 keeps everything. The file does not get smaller, but SQLite fills the space
        again before the file grows.
        """
        if keep_days <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).isoformat()
        deleted = 0
        try:
            for statement in _TRIM:
                async with self.conn.execute(statement, (cutoff,)) as cursor:
                    deleted += max(0, cursor.rowcount)
            await self.conn.commit()
        except Exception as e:
            logger.warning("Could not delete old rows from %s: %s", self._db_path, e)
            await self.undo()
            return 0
        if deleted:
            logger.info("Deleted %d database rows older than %d days", deleted, keep_days)
        return deleted

    async def close(self) -> None:
        """Finish the writes that wait, for some seconds at most, and close.

        Safe to call if not opened.
        """
        if self._conn is None:
            return
        try:
            async with asyncio.timeout(_LAST_WRITES_SECONDS):
                await self.flush()
        except TimeoutError:
            logger.warning(
                "%d change(s) did not get into the database before the broker stopped. "
                "%s is slow, or another program has it locked", len(self._writes), self._db_path,
            )
            for write in self._writes:
                write.cancel()
        await self._conn.close()
        self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        """Return the active connection. Raises RuntimeError if not opened."""
        if self._conn is None:
            raise RuntimeError("DatabaseManager not opened")
        return self._conn

    async def _ensure_schema_version_table(self) -> None:
        """Create the schema_version table if it does not exist."""
        await self.conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )"""
        )
        await self.conn.commit()

    async def _run_migrations(self) -> None:
        """Apply any unapplied migrations in ascending version order."""
        async with self.conn.execute(
            "SELECT version FROM schema_version ORDER BY version"
        ) as cursor:
            applied = {row[0] async for row in cursor}

        for version in sorted(MIGRATIONS.keys()):
            if version in applied:
                continue
            logger.info("Applying migration v%d", version)
            for sql in MIGRATIONS[version]:
                await self.conn.execute(sql)
            await self.conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                (version, datetime.now(UTC).isoformat()),
            )
            await self.conn.commit()
            logger.info("Migration v%d applied", version)


class PersistentAuditLog:
    """Wraps an AuditLogger to dual-write audit events to SQLite."""

    def __init__(self, inner: Any, db: DatabaseManager) -> None:
        self._inner = inner
        self._db = db

    @property
    def tier(self) -> int:
        return self._inner.tier

    @property
    def logger(self) -> Any:
        return self._inner.logger

    def emit(self, event: str, details: dict[str, Any]) -> None:
        """Emit audit event: JSONL first, then fire-and-forget SQLite insert."""
        self._inner.emit(event, details)
        self._schedule_insert(
            event_type=event, tier=self.tier, payload=details,
            model=details.get("model"), client_ip=details.get("client_ip"),
            content_hash=details.get("content_hash"),
        )

    def emit_tiered(self, event_type: str, data: dict[str, Any],
                    tier_override: int | None = None, auth_token: str | None = None,
                    a2a_identity: dict[str, Any] | None = None, source_ip: str | None = None,
                    prompt: str | None = None, response: str | None = None) -> None:
        """Emit tiered audit event: JSONL first, then fire-and-forget SQLite."""
        self._inner.emit_tiered(event_type=event_type, data=data, tier_override=tier_override,
                                auth_token=auth_token, a2a_identity=a2a_identity,
                                source_ip=source_ip, prompt=prompt, response=response)
        effective_tier = tier_override if tier_override is not None else self.tier
        self._schedule_insert(event_type=event_type, tier=effective_tier, payload=data,
                              model=data.get("model"), client_ip=source_ip,
                              content_hash=data.get("content_hash"))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _schedule_insert(self, event_type: str, tier: int, payload: dict[str, Any],
                         model: str | None = None, client_ip: str | None = None,
                         content_hash: str | None = None) -> None:
        """Fire-and-forget async insert into audit_events."""
        self._db.write_soon(
            self._insert, event_type, tier, payload, model, client_ip, content_hash,
        )

    async def _insert(self, event_type: str, tier: int, payload: dict[str, Any],
                      model: str | None, client_ip: str | None, content_hash: str | None) -> None:
        try:
            await self._db.conn.execute(
                """INSERT INTO audit_events
                   (timestamp, tier, event_type, model, client_ip, content_hash, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (datetime.now(UTC).isoformat(), tier, event_type, model,
                 client_ip, content_hash, json.dumps(payload)),
            )
            await self._db.conn.commit()
        except Exception as e:
            logger.warning("SQLite audit write failed (JSONL is safety net): %s", e)


class PersistentTaskStore:
    """Wraps TaskStore to dual-write task state to SQLite.

    Its methods are ordinary ones wherever the plain store's are, because the A2A
    handler calls both the same way; the database follows in the background. A row
    holds the answer but not the prompt, which nothing reads back.
    """

    outlives_the_broker = True

    def __init__(self, inner: Any, db: DatabaseManager, keep_seconds: float = 3600.0) -> None:
        self._inner = inner
        self._db = db
        self._keep_seconds = keep_seconds

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    # Delegated read methods
    def get(self, task_id: str) -> Any:
        return self._inner.get(task_id)
    def get_active(self, task_id: str) -> A2ATaskRecord | None:
        return self._inner.get_active(task_id)
    def has_task(self, task_id: str) -> bool:
        return self._inner.has_task(task_id)
    def active_count(self) -> int:
        return self._inner.active_count()
    def count_by_state(self, state: str) -> int:
        return self._inner.count_by_state(state)
    def stats(self) -> dict:
        return self._inner.stats()
    def subscribe(self, task_id: str) -> Any:
        return self._inner.subscribe(task_id)
    def unsubscribe(self, task_id: str, queue: Any) -> None:
        return self._inner.unsubscribe(task_id, queue)
    async def notify_subscribers(self, task_id: str, event: dict) -> None:
        return await self._inner.notify_subscribers(task_id, event)
    def start_cleanup(self) -> None:
        self._inner.start_cleanup()
    def stop_cleanup(self) -> None:
        self._inner.stop_cleanup()

    # Write methods (dual-write)
    def create(self, record: A2ATaskRecord) -> str:
        task_id = self._inner.create(record)
        self._schedule_write(record)
        return task_id

    def update_state(self, task_id: str, new_state: A2ATaskState) -> A2ATaskRecord:
        record = self._inner.update_state(task_id, new_state)
        self._schedule_write(record)
        return record

    def _schedule_write(self, record: A2ATaskRecord) -> None:
        """Write the task as it is now, as soon as its turn comes."""
        model = record.input_params.get("model")
        kept = record.model_copy(update={"input_params": {"model": model}})
        row = (
            record.task_id, record.state.value, None if model is None else str(model), 0,
            json.dumps(kept.model_dump(), default=str),
            datetime.fromtimestamp(record.created_at, UTC).isoformat(),
            datetime.fromtimestamp(record.updated_at, UTC).isoformat(),
        )
        self._db.write_soon(self._write, row, record.state in _ENDED)

    async def _write(self, row: tuple[Any, ...], ended: bool) -> None:
        try:
            await self._db.conn.execute(
                """INSERT OR REPLACE INTO task_state
                   (task_id, state, model, priority, payload, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                row,
            )
            if ended:
                await self._drop_old_rows()
            await self._db.conn.commit()
        except Exception as e:
            logger.warning("SQLite task persist failed for %s: %s", row[0], e)

    def _oldest_kept(self) -> str:
        return datetime.fromtimestamp(time.time() - self._keep_seconds, UTC).isoformat()

    async def _drop_old_rows(self) -> None:
        """Delete the tasks that memory has let go of as well."""
        await self._db.conn.execute(
            "DELETE FROM task_state WHERE updated_at < ?", (self._oldest_kept(),),
        )

    async def hydrate(self) -> int:
        """Bring back the tasks of the last run; say how many it had not finished.

        Nothing works on those any more, so they are failed here, in the database
        too. Their agents would otherwise wait for an answer that never comes, and
        the next start would find the same tasks again.

        A database that is locked, full or damaged costs the old tasks at most. The
        broker has to start all the same.
        """
        try:
            await self._drop_old_rows()
            await self._db.conn.commit()
        except Exception as e:
            logger.warning("Old agent tasks stay in the database for now: %s", e)
            # An open transaction would pin what the next query sees, and once another
            # program has written, every write from here would fail.
            await self._db.undo()
        try:
            async with self._db.conn.execute(
                "SELECT task_id, payload FROM task_state WHERE updated_at >= ? "
                "ORDER BY updated_at", (self._oldest_kept(),),
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception as e:
            logger.warning("The agent tasks of the last run can't be read: %s", e)
            return 0
        cut_off = 0
        for task_id, payload in rows:
            try:
                record = A2ATaskRecord(**json.loads(payload))
            except Exception as e:
                logger.warning("Failed to hydrate task %s: %s", task_id, e)
                continue
            if record.state not in _ENDED:
                cut_off += 1
                record.state = A2ATaskState.FAILED
                record.error = CUT_OFF
                record.updated_at = time.time()
                self._schedule_write(record)
            self._inner.keep_ended(record)
        return cut_off


class PersistentQueue:
    """Wraps AffinityQueue to dual-write queue entries to SQLite.

    Only the methods that write to disk are here. Everything else goes straight
    to the plain queue: a hand-made copy of ``pick_next`` once missed a new
    argument, and the scheduler could then load no model at all.
    """

    def __init__(self, inner: Any, db: DatabaseManager) -> None:
        self._inner = inner
        self._db = db

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    # Write methods (dual-write, sync interface matching AffinityQueue)
    def enqueue(self, request: Any) -> bool:
        result = self._inner.enqueue(request)
        if result:
            self._schedule_persist(request)
        return result

    def dequeue_for_model(self, model: str) -> Any:
        request = self._inner.dequeue_for_model(model)
        if request is not None:
            self._schedule_complete(request.id)
        return request

    def cancel(self, request_id: str) -> bool:
        result = self._inner.cancel(request_id)
        if result:
            self._schedule_complete(request_id)
        return result

    def sweep_stale(self, max_age_seconds: float) -> list:
        swept = self._inner.sweep_stale(max_age_seconds)
        for request in swept:
            self._schedule_complete(request.id)
        return swept

    def remove_model(self, model: str) -> list:
        removed = self._inner.remove_model(model)
        for request in removed:
            self._schedule_complete(request.id)
        return removed

    def drain_all(self) -> list:
        drained = self._inner.drain_all()
        for request in drained:
            self._schedule_complete(request.id)
        return drained

    def _schedule_persist(self, request: Any) -> None:
        """Fire-and-forget async persist of a queue entry."""
        self._db.write_soon(self._persist_entry, request)

    def _schedule_complete(self, entry_id: str) -> None:
        """Fire-and-forget async mark-completed."""
        self._db.write_soon(self._mark_completed, entry_id)

    async def _persist_entry(self, request: Any) -> None:
        try:
            # Not the prompt: nothing reads it back.
            payload = json.dumps({"endpoint": request.endpoint})
            await self._db.conn.execute(
                """INSERT OR REPLACE INTO queue_entries
                   (entry_id, model, priority, payload, enqueued_at, completed)
                   VALUES (?, ?, ?, ?, ?, 0)""",
                (
                    request.id,
                    request.model,
                    int(request.base_priority),
                    payload,
                    datetime.now(UTC).isoformat(),
                ),
            )
            await self._db.conn.commit()
        except Exception as e:
            logger.warning("SQLite queue persist failed for %s: %s", request.id, e)

    async def _mark_completed(self, entry_id: str) -> None:
        try:
            await self._db.conn.execute(
                "UPDATE queue_entries SET completed = 1 WHERE entry_id = ?", (entry_id,))
            await self._db.conn.commit()
        except Exception as e:
            logger.warning("SQLite queue completion update failed for %s: %s", entry_id, e)

    async def close_left_over(self) -> int:
        """Close the requests that waited when the last broker stopped; say how many.

        They are named in the log, not queued again. Each belonged to a client whose
        connection went with the old process, so the scheduler would unload one model
        and load another for an answer nobody is there to read.
        """
        query = (
            "SELECT model, COUNT(*) FROM queue_entries "
            "WHERE completed = 0 GROUP BY model ORDER BY model"
        )
        try:
            async with self._db.conn.execute(query) as cursor:
                waiting = {model: count async for model, count in cursor}
        except Exception as e:
            logger.warning("The requests that waited at the last stop can't be read: %s", e)
            return 0
        lost = sum(waiting.values())
        if lost:
            logger.warning(
                "%d request(s) were waiting when the broker last stopped: %s. Their clients "
                "are gone, so they are not run", lost,
                ", ".join(f"{model} ({count})" for model, count in waiting.items()),
            )
        try:
            # Older versions stored the prompts as well; they go here.
            async with self._db.conn.execute(
                "SELECT 1 FROM queue_entries WHERE payload LIKE '%\"body\"%' LIMIT 1"
            ) as cursor:
                prompts = await cursor.fetchone() is not None
            await self._db.conn.execute(
                "UPDATE queue_entries SET completed = 1, payload = '{}' "
                "WHERE completed = 0 OR payload LIKE '%\"body\"%'"
            )
            await self._db.conn.commit()
        except Exception as e:
            logger.warning("Failed to close left-over queue entries: %s", e)
            await self._db.undo()
            return lost
        if prompts:
            await self._db.rewrite()
        return lost
