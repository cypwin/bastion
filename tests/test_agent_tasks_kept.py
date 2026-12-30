"""An agent's task with persistence on: it can be read back, also after a restart.

The task store's database wrapper had async methods where the plain store has
ordinary ones. The A2A handler calls them like the plain store's, so nothing ran:
the agent got a 201, the card did the work, and every later question got a 404.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bastion.models import A2ATaskRecord, A2ATaskState
from bastion.persistence import DatabaseManager, PersistentTaskStore
from bastion.taskstore import TaskStore
from tests.live_run_a import LiveBroker, StandInOllama

KEPT = {"a2a": {"enabled": True}, "persistence": {"enabled": True}}
ENDED = ("completed", "failed", "canceled")


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    stand_in = StandInOllama().start()
    yield stand_in
    stand_in.stop()


def _give(broker: LiveBroker, prompt: str) -> str:
    status, task = broker.post("/a2a/tasks", {
        "skill_id": "infer", "input_params": {"model": "small:1b", "prompt": prompt},
    })
    assert status == 201
    return task["id"]


def _state(broker: LiveBroker, task_id: str) -> str:
    status, task = broker.get(f"/a2a/tasks/{task_id}")
    assert status == 200, task
    return task["status"]["state"]


def _rows(broker: LiveBroker) -> dict[str, tuple[str, str]]:
    with sqlite3.connect(broker.data / "bastion.db") as db:
        found = db.execute("SELECT task_id, state, payload FROM task_state").fetchall()
    db.close()
    return {task_id: (state, payload) for task_id, state, payload in found}


def _stream(broker: LiveBroker, task_id: str) -> list[dict[str, Any]]:
    """The events of a task's stream, which has to end by itself."""
    status, answer = broker.get(f"/a2a/tasks/{task_id}/stream", timeout=5)
    assert status == 200
    lines = [line for line in answer["raw"].splitlines() if line]
    return [json.loads(line.removeprefix("data: "))["statusUpdate"] for line in lines]


def test_a_task_can_be_read_back_also_after_a_restart(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    with LiveBroker(tmp_path, ollama.port, config=KEPT) as broker:
        task_id = _give(broker, "SECRET-PROMPT")
        broker.wait_until(lambda: _state(broker, task_id) == "completed")
        first = broker.get(f"/a2a/tasks/{task_id}")[1]["artifacts"]
    assert "answer to SECRET-PROMPT" in json.dumps(first)
    assert "never awaited" not in broker.log
    assert _rows(broker)[task_id][0] == "completed"

    with LiveBroker(tmp_path, ollama.port, config=KEPT) as again:
        status, task = again.get(f"/a2a/tasks/{task_id}")
        assert (status, task["status"]["state"]) == (200, "completed")
        assert task["artifacts"] == first
        [event] = _stream(again, task_id)
        assert (event["status"]["state"], event["final"]) == ("completed", True)
    assert len(ollama.prompts) == 1


def test_a_task_cut_off_by_a_restart_is_failed_and_says_so(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    def slow(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        time.sleep(20)
        return StandInOllama.good_answer(call)

    ollama.answer = slow
    with LiveBroker(tmp_path, ollama.port, config=KEPT) as broker:
        task_id = _give(broker, "SECRET-PROMPT")
        broker.wait_until(lambda: bool(ollama.prompts))
        broker.wait_until(lambda: _rows(broker)[task_id][0] == "working")
        assert "SECRET-PROMPT" not in _rows(broker)[task_id][1]
        broker.process.kill()
        broker.process.wait()

    for _ in range(2):  # and it does not come back to life at the next start
        with LiveBroker(tmp_path, ollama.port, config=KEPT) as again:
            status, task = again.get(f"/a2a/tasks/{task_id}")
            assert (status, task["status"]["state"]) == (200, "failed")
            assert "restarted" in task["status"]["message"]
            [event] = _stream(again, task_id)
            assert (event["status"], event["final"]) == (task["status"], True)
            assert again.get("/a2a/stats")[1]["active_count"] == 0
        assert _rows(again)[task_id][0] == "failed"
    assert len(ollama.prompts) == 1


def test_the_stream_of_a_task_that_was_refused_closes_too(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    """Such a task never ran, so no later event would ever end its stream."""
    with LiveBroker(tmp_path, ollama.port, config=KEPT) as broker:
        for ask, why in (({"skill_id": "nope"}, "Unknown skill"), ({}, "Missing skill_id")):
            task = broker.post("/a2a/tasks", ask)[1]
            assert why in task["status"]["message"]
            [event] = _stream(broker, task["id"])
            assert (event["status"]["state"], event["final"]) == ("failed", True)
            assert why in event["status"]["message"]
        stats = broker.get("/a2a/stats")[1]
        assert (stats["active_count"], stats["completed_count"]) == (0, 2)


def test_a_database_that_is_in_use_does_not_keep_the_broker_from_starting(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    with LiveBroker(tmp_path, ollama.port, config=KEPT) as broker:
        first = _give(broker, "one")
        broker.wait_until(lambda: _state(broker, first) == "completed")
    other = sqlite3.connect(broker.data / "bastion.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    with LiveBroker(tmp_path, ollama.port, config=KEPT) as again:
        assert _state(again, first) == "completed"
        # What it wrote must not lock the broker out for good either.
        other.execute("INSERT INTO schema_version VALUES (99, 'a backup')")
        other.execute("COMMIT")
        other.close()
        second = _give(again, "two")
        again.wait_until(lambda: _rows(again).get(second, ("",))[0] == "completed")
    assert "[WARNING] bastion.persistence" in again.log
    assert "Traceback" not in again.log


@pytest.mark.parametrize("broken", ["the start", "the database"])
def test_a_broker_with_a_database_always_ends(
    tmp_path: Path, ollama: StandInOllama, broken: str,
) -> None:
    """The connection has a thread of its own, and an open one keeps the process alive.

    A service manager then sees a broker that runs, and does not start it again.
    """
    script = "from bastion.__main__ import main\nmain()"
    if broken == "the start":
        script = (
            "from bastion.scheduler import Scheduler\n"
            "async def start(self): raise RuntimeError('no')\n"
            f"Scheduler.start = start\n{script}"
        )
    else:
        (tmp_path / "home" / "data").mkdir(parents=True)
        (tmp_path / "home" / "data" / "bastion.db").write_text("no database " * 100)
    broker = LiveBroker(
        tmp_path, ollama.port, config=KEPT, command=[sys.executable, "-c", script],
    )
    try:
        if broken == "the start":
            assert broker.process.wait(timeout=15) != 0
        else:
            broker.wait_until(broker._is_up)
            broker.process.terminate()
            broker.process.wait(timeout=15)
    finally:
        broker.process.kill()
        broker.process.wait()


def test_a_broker_stops_in_time_while_its_database_is_locked(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    """Each write may wait seconds for the lock. The stop must not wait for all of them."""
    kept = {**KEPT, "persistence": {"enabled": True, "persist_queue": True}}
    with LiveBroker(tmp_path, ollama.port, config=kept) as broker:
        other = sqlite3.connect(broker.data / "bastion.db", isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        for number in range(3):
            task_id = _give(broker, f"task {number}")
            broker.wait_until(lambda task_id=task_id: _state(broker, task_id) == "completed")
            assert broker.post("/api/generate", {
                "model": "small:1b", "prompt": f"request {number}", "stream": False,
            })[0] == 200
        broker.process.terminate()
        began = time.monotonic()
        broker.process.wait(timeout=14)  # the example unit allows 15
        took = time.monotonic() - began
        other.close()
    assert broker.log.count("did not get into the database") == 1, f"after {took:.1f} s"
    assert "Traceback" not in broker.log


async def test_closing_the_database_finishes_the_writes_that_wait(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "bastion.db"))
    await db.open()
    store = PersistentTaskStore(TaskStore(), db)
    for number in range(50):
        store.create(A2ATaskRecord(task_id=f"task {number}", skill_id="infer"))
    await db.close()
    with sqlite3.connect(tmp_path / "bastion.db") as saved:
        assert saved.execute("SELECT COUNT(*) FROM task_state").fetchone() == (50,)
    saved.close()


async def test_tasks_come_back_from_a_database_that_takes_no_writes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    db = DatabaseManager(str(tmp_path / "bastion.db"))
    await db.open()
    try:
        store = PersistentTaskStore(TaskStore(), db, keep_seconds=3600.0)
        for name in ("old", "new"):
            store.create(A2ATaskRecord(task_id=name, skill_id="infer"))
            store.update_state(name, A2ATaskState.WORKING)
            store.update_state(name, A2ATaskState.COMPLETED)
        await db.flush()
        await db.conn.execute(
            "UPDATE task_state SET updated_at = '2020-01-01T00:00:00+00:00' WHERE task_id = 'old'"
        )
        await db.conn.commit()

        await db.conn.execute("PRAGMA query_only=ON")
        fresh = PersistentTaskStore(TaskStore(), db, keep_seconds=3600.0)
        with caplog.at_level(logging.WARNING):
            assert await fresh.hydrate() == 0
        assert fresh.get("new") is not None
        assert fresh.get("old") is None, "its time was over, whether its row could go or not"
        assert len(caplog.records) == 1
        assert not db.conn.in_transaction

        caplog.clear()
        await db.conn.execute("PRAGMA query_only=OFF")
        await db.conn.execute("DROP TABLE task_state")
        with caplog.at_level(logging.WARNING):
            assert await PersistentTaskStore(TaskStore(), db).hydrate() == 0
        assert "can't be read" in caplog.text
    finally:
        await db.close()


async def test_rows_past_their_time_leave_the_database(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "bastion.db"))
    await db.open()
    try:
        store = PersistentTaskStore(TaskStore(), db, keep_seconds=3600.0)
        for name in ("old", "new"):
            store.create(A2ATaskRecord(task_id=name, skill_id="infer"))
            store.update_state(name, A2ATaskState.WORKING)
        await db.flush()
        await db.conn.execute(
            "UPDATE task_state SET updated_at = '2020-01-01T00:00:00+00:00' WHERE task_id = 'old'"
        )
        store.update_state("new", A2ATaskState.COMPLETED)
        await db.flush()
        async with db.conn.execute("SELECT task_id, state FROM task_state") as cursor:
            assert await cursor.fetchall() == [("new", "completed")]

        await db.conn.execute("UPDATE task_state SET updated_at = '2020-01-01T00:00:00+00:00'")
        fresh = PersistentTaskStore(TaskStore(), db, keep_seconds=3600.0)
        assert await fresh.hydrate() == 0
        assert fresh.get("new") is None
        async with db.conn.execute("SELECT COUNT(*) FROM task_state") as cursor:
            assert await cursor.fetchone() == (0,)
    finally:
        await db.close()


@pytest.mark.parametrize("turns", range(1, 7))
async def test_a_change_that_comes_while_the_database_closes_blames_nobody(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, turns: int,
) -> None:
    """A stop writes until the last moment. Only a wait up to the limit means a slow disk.

    The late change comes a few turns of the event loop after the last write, just when
    the one who waited for that write wakes up.
    """
    db = DatabaseManager(str(tmp_path / "bastion.db"))
    await db.open()
    loop = asyncio.get_running_loop()

    async def nothing() -> None: ...

    def later(left: int) -> None:
        if left:
            loop.call_soon(later, left - 1)
        else:
            db.write_soon(nothing)

    async def write() -> None:
        later(turns)

    db.write_soon(write)
    began = time.monotonic()
    await db.close()
    assert time.monotonic() - began < 1
    assert "did not get into the database" not in caplog.text
