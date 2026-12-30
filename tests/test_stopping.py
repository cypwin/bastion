"""What a stop and a restart do to requests that wait, run or watch.

Each test runs ``python -m bastion`` as a process and sends it a real signal: the order
of things on a stop is the server's, the signal handlers' and the broker's together.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from fastapi.responses import StreamingResponse

from bastion.taskstore import CUT_OFF
from tests.live_run_b import (
    QUICK_SCHEDULER,
    BrokerProcess,
    FakeOllama,
    _Client,
    _Pending,
    wait_until,
)


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Any]:
    started: list[BrokerProcess] = []

    def begin(**config: Any) -> BrokerProcess:
        broker = BrokerProcess(tmp_path / f"broker-{len(started)}", **config)
        started.append(broker)
        return broker

    yield begin
    for broker in started:
        broker.close()


def _with_limit(seconds: float) -> dict[str, Any]:
    return {**QUICK_SCHEDULER, "shutdown_timeout_seconds": seconds}


def _restart(broker: BrokerProcess, timeout: float) -> float:
    """Ask for a restart, and wait until the new process answers; how long that took."""
    def booted() -> float:
        if not broker.is_up():
            return 0.0
        with contextlib.suppress(OSError):  # closed since
            return broker.admin("GET", "/broker/version")[1]["boot_time_unix"]
        return 0.0

    before, began = booted(), time.monotonic()
    assert before
    assert broker.admin("POST", "/broker/control/restart")[0] == 202
    wait_until(lambda: booted() > before, timeout, "the broker to come back")
    return time.monotonic() - began


def _running(broker: BrokerProcess, name: str) -> None:
    wait_until(lambda: name in broker.ollama.names("start"), what=f"{name} to run")


@pytest.mark.parametrize(
    ("two_port", "sig"),
    [
        pytest.param(False, signal.SIGTERM, id="one port"),
        pytest.param(True, signal.SIGTERM, id="two ports"),
        pytest.param(False, signal.SIGINT, id="one port, Ctrl-C"),
        pytest.param(True, signal.SIGINT, id="two ports, Ctrl-C"),
    ],
)
def test_a_stop_refuses_what_waits_and_lets_what_runs_finish(
    start: Any, two_port: bool, sig: signal.Signals,
) -> None:
    broker = start(two_port=two_port)
    running = broker.later("/api/generate", broker.generate("a:1b", "running", take_s=2.0))
    _running(broker, "running")
    waiting = {
        name: broker.later("/api/generate", broker.generate("a:1b", name, take_s=5.0))
        for name in ("second", "third", "fourth")
    }
    wait_until(lambda: broker.status()["queue_depth"] == 3)

    took = broker.stop(sig)

    assert running.result()[0] == 200
    for pending in waiting.values():
        status, answer = pending.result()
        assert (status, answer["reason_code"]) == (503, "draining")
        assert "stopping" in answer["reason"]
    assert broker.ollama.names("start") == ["running"], "no work starts after the signal"
    assert took < 6
    assert broker.process.returncode == 0
    assert "Traceback" not in broker.log


def test_a_stop_does_not_wait_longer_than_its_limit(start: Any) -> None:
    broker = start(scheduler=_with_limit(1.0))
    whole = broker.later("/api/generate", broker.generate("a:1b", "whole", take_s=20.0))
    _running(broker, "whole")
    stream = broker.later(
        "/api/generate", broker.generate("a:1b", "waits", stream=True, take_s=20.0),
    )
    wait_until(lambda: broker.status()["queue_depth"] == 1)

    took = broker.stop()

    assert 0.9 < took < 5
    status, answer = whole.result()
    assert status == 503
    assert "not done in time" in answer["error"]
    assert stream.result()[0] == 503
    assert broker.process.returncode == 0
    assert "Traceback" not in broker.log


def test_a_stream_the_stop_cuts_off_says_so(start: Any) -> None:
    broker = start(scheduler=_with_limit(1.0))
    stream = broker.later(
        "/api/generate", broker.generate("a:1b", "stream", stream=True, take_s=20.0, chunks=100),
    )
    _running(broker, "stream")

    assert broker.stop() < 5

    status, answer = stream.result()
    assert status == 200
    assert "not done in time" in answer.strip().splitlines()[-1]
    assert "Traceback" not in broker.log


def test_an_open_event_stream_does_not_hold_up_a_restart(start: Any) -> None:
    broker = start()
    watcher = broker.open("/broker/snapshot/stream", method="GET")
    assert watcher.recv(100)
    booted = broker.get("/broker/version")["boot_time_unix"]

    assert broker.post("/broker/control/restart")[0] == 202
    wait_until(lambda: not broker.is_up(), 5, "the port to close")
    wait_until(broker.is_up, 10, "the broker to come back")
    assert broker.get("/broker/version")["boot_time_unix"] > booted
    watcher.close()


def test_a_restart_lets_a_long_answer_finish(start: Any) -> None:
    """Nobody kills the process here, so the limit of a stop does not apply."""
    broker = start(scheduler=_with_limit(0.5))
    running = broker.later("/api/generate", broker.generate("a:1b", "long", take_s=4.0))
    _running(broker, "long")
    waiting = broker.later("/api/generate", broker.generate("a:1b", "waits", take_s=4.0))
    wait_until(lambda: broker.status()["queue_depth"] == 1)

    assert broker.post("/broker/control/restart")[0] == 202
    status, answer = waiting.result(3)
    assert status == 503
    assert "restarting" in answer["reason"]
    assert running.result()[0] == 200
    wait_until(broker.is_up, 15, "the broker to come back")
    assert broker.ollama.names("start") == ["long"]


@pytest.mark.parametrize("two_port", [False, True], ids=["one port", "two ports"])
def test_a_client_that_stopped_reading_does_not_keep_the_port_shut(
    start: Any, two_port: bool,
) -> None:
    """Its answer is over and its slot is free. Only the rest of the bytes is on the way."""
    broker = start(proxy={"inference_timeout_seconds": 40.0}, two_port=two_port)
    paused = broker.open("/api/generate", broker.generate("a:1b", "x" * 8_000_000))
    assert paused.recv(100)
    wait_until(lambda: not broker.inflight())

    assert 2.5 < _restart(broker, 25) < 15
    paused.close()
    assert "Traceback" not in broker.log


def test_a_client_that_reads_on_gets_the_rest_of_its_answer(start: Any) -> None:
    broker = start()
    reader = broker.open("/api/generate", broker.generate("a:1b", "x" * 8_000_000))
    assert reader.recv(100)
    wait_until(lambda: not broker.inflight())
    broker.process.send_signal(signal.SIGTERM)
    time.sleep(1.0)
    size = 100
    while piece := reader.recv(1 << 20):
        size += len(piece)
    reader.close()
    assert size > 8_000_000
    assert broker.process.wait(10) == 0


@pytest.mark.parametrize("two_port", [False, True], ids=["one port", "two ports"])
def test_a_stop_catches_a_preload_that_still_reads_the_card(start: Any, two_port: bool) -> None:
    """It has passed every check but the last, and its load would begin after the signal."""
    broker = start(two_port=two_port, card_answers_after=1.0)
    broker.ollama.load_s = 20.0
    preload = _Pending(lambda: broker.admin("POST", "/broker/preload", body={"model": "b:1b"}))
    time.sleep(3.5)  # between its third reading and the fourth, after which it loads
    assert broker.ollama.names("load") == [], "too late to prove anything"

    assert broker.stop() < 10

    status, answer, _ = preload.result()
    assert (status, answer["reason_code"]) == (503, "draining")
    assert broker.ollama.names("load") == []
    assert "Traceback" not in broker.log


# ---------------------------------------------------------------------------
# Work that has no slot of its own
# ---------------------------------------------------------------------------


def test_a_preload_that_waits_starts_no_load_after_the_signal(start: Any) -> None:
    """It waits for the load before it, which lasts as long as that request's answer."""
    broker = start()
    running = broker.later("/api/generate", broker.generate("a:1b", "running", take_s=1.5))
    _running(broker, "running")
    preload = broker.later("/broker/preload", {"model": "b:1b"})
    time.sleep(0.3)
    broker.ollama.load_s = 20.0

    took = broker.stop()

    assert running.result()[0] == 200
    status, answer = preload.result()
    assert (status, answer["reason_code"]) == (503, "draining")
    assert "stopping" in answer["reason"]
    assert broker.ollama.names("load") == ["a:1b"]
    assert took < 5
    assert "Traceback" not in broker.log


async def _progress(ollama: FakeOllama) -> StreamingResponse:
    async def lines() -> AsyncIterator[bytes]:
        for i in range(200):
            yield json.dumps({"status": f"part {i}"}).encode() + b"\n"
            await asyncio.sleep(0.1)

    ollama.note("start", "call")
    return StreamingResponse(lines(), media_type="application/x-ndjson")


async def _silent(ollama: FakeOllama) -> None:
    ollama.note("start", "call")
    await asyncio.sleep(20)


@pytest.mark.parametrize(
    ("path", "body", "expected", "two_port"),
    [
        ("/v1/messages", _Client().generate("a:1b", "call", take_s=20.0), 503, False),
        ("/api/pull", {"model": "a:1b"}, 200, False),
        ("/api/pull", {"model": "a:1b", "stream": False}, 503, False),
        ("/api/blobs/sha256:abc", {}, 503, False),
        ("/api/create", {"model": "new"}, 200, False),
        ("/broker/preload", {"model": "b:1b"}, 503, False),
        ("/broker/preload", {"model": "b:1b"}, 503, True),
    ],
    ids=[
        "a forwarded answer", "a download", "a download without progress lines", "an upload",
        "a model being built", "a preload", "a preload, two ports",
    ],
)
def test_a_stop_tells_a_call_without_a_slot_why_it_ends(
    start: Any, path: str, body: dict[str, Any], expected: int, two_port: bool,
) -> None:
    broker = start(scheduler=_with_limit(1.0), two_port=two_port)
    broker.ollama.app.post("/v1/messages")(broker.ollama._generate)

    @broker.ollama.app.post("/api/pull")
    @broker.ollama.app.post("/api/create")
    async def work(request: Request) -> Any:
        if (await request.json()).get("stream", True):
            return await _progress(broker.ollama)
        return await _silent(broker.ollama)

    @broker.ollama.app.post("/api/blobs/{digest}")
    async def take_file(digest: str) -> None:
        await _silent(broker.ollama)

    assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    broker.ollama.load_s = 20.0
    ask = broker.admin if path.startswith("/broker/") else broker.ask
    call = _Pending(lambda: ask("POST", path, body=body)[:2])
    wait_until(lambda: {"call", "b:1b"} & {name for _, name, _ in broker.ollama.diary})
    time.sleep(0.2)

    took = broker.stop()

    status, answer = call.result()
    assert status == expected
    last = str(answer["error"]) if status == 503 else answer.strip().splitlines()[-1]
    assert "stopping" in last
    assert "not done in time" in last
    assert 0.9 < took < 5
    assert "Traceback" not in broker.log


@pytest.mark.parametrize("stream", [False, True], ids=["whole answer", "stream"])
def test_a_stop_ends_an_answer_from_the_cloud_too(start: Any, stream: bool) -> None:
    """It has no slot, because it has no part of the card."""
    broker = start(scheduler=_with_limit(1.0))
    broker.ollama.installed.append("big:cloud")
    broker.ollama.remote.add("big:cloud")
    answer = broker.later("/api/generate", broker.generate(
        "big:cloud", "cloud", stream=stream, take_s=20.0, chunks=100,
    ))
    _running(broker, "cloud")
    assert broker.inflight() == {}

    assert 0.9 < broker.stop() < 5

    status, said = answer.result()
    assert status == (200 if stream else 503)
    assert "not done in time" in (said if stream else said["error"])
    assert "Traceback" not in broker.log


@pytest.mark.parametrize("two_port", [False, True], ids=["one port", "two ports"])
def test_a_preload_may_finish_within_the_limit(start: Any, two_port: bool) -> None:
    broker = start(two_port=two_port)
    assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    broker.ollama.load_s = 2.0
    preload = _Pending(lambda: broker.admin("POST", "/broker/preload", body={"model": "b:1b"}))
    wait_until(lambda: "b:1b" in broker.ollama.names("load"))

    took = broker.stop()

    assert preload.result()[:2] == (200, {"status": "loaded", "model": "b:1b"})
    assert took < 5
    assert "Traceback" not in broker.log


@pytest.mark.parametrize("work", ["a preload", "a watched task"])
@pytest.mark.parametrize("two_port", [False, True], ids=["one port", "two ports"])
def test_a_second_ctrl_c_waits_for_nothing(start: Any, two_port: bool, work: str) -> None:
    broker = start(two_port=two_port, a2a={"enabled": True})
    preload = None
    assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    if work == "a preload":
        broker.ollama.load_s = 20.0
        preload = _Pending(
            lambda: broker.admin("POST", "/broker/preload", body={"model": "b:1b"}),
        )
        wait_until(lambda: "b:1b" in broker.ollama.names("load"))
    else:
        task = _task(broker, "infer", prompt="agent", options={"take_s": 20.0})
        _running(broker, "agent")
        _watch(broker, task)
    broker.process.send_signal(signal.SIGINT)
    time.sleep(0.5)
    assert broker.process.poll() is None

    assert broker.stop(signal.SIGINT) < 3
    if preload is not None:
        assert "told to stop at once" in preload.result()[1]["error"]


# ---------------------------------------------------------------------------
# An agent's task
# ---------------------------------------------------------------------------


def _task(broker: BrokerProcess, skill: str, **params: Any) -> str:
    status, task, _ = broker.admin("POST", "/a2a/tasks", body={
        "skill_id": skill, "params": {"model": "a:1b", **params},
    })
    assert status == 201, task
    return task["id"]


def _watch(broker: BrokerProcess, task_id: str) -> _Pending:
    """Everything the task's event stream says until it ends."""
    watch = _Pending(lambda: broker.admin("GET", f"/a2a/tasks/{task_id}/stream")[1])
    time.sleep(0.3)
    return watch


def test_a_stop_does_not_wait_for_a_task_nobody_watches(start: Any) -> None:
    """Its answer could not be fetched any more: the port is shut, and the next process
    does not know the task."""
    broker = start(a2a={"enabled": True}, scheduler=_with_limit(10.0))
    for model in ("a:1b", "b:1b"):  # so that the two run side by side
        assert broker.post("/api/generate", broker.generate(model, f"load {model}"))[0] == 200
    time.sleep(1.1)  # the broker looks once a second at what is loaded
    _task(broker, "infer", prompt="agent", options={"take_s": 20.0})
    _running(broker, "agent")
    other = broker.later("/api/generate", broker.generate("b:1b", "other", take_s=2.0))
    _running(broker, "other")

    assert broker.stop() < 5

    assert other.result()[0] == 200
    assert broker.ollama.when("dropped", "agent") < broker.ollama.when("end", "other")
    assert "Traceback" not in broker.log


@pytest.mark.parametrize("two_port", [False, True], ids=["one port", "two ports"])
def test_a_watched_task_may_finish_within_the_limit(start: Any, two_port: bool) -> None:
    broker = start(a2a={"enabled": True}, two_port=two_port)
    task = _task(broker, "infer", prompt="agent", options={"take_s": 2.0})
    _running(broker, "agent")
    watch = _watch(broker, task)

    assert broker.stop() < 6

    events = watch.result()
    assert "answer to agent" in events
    assert '"state": "completed"' in events
    assert "Traceback" not in broker.log


@pytest.mark.parametrize("two_port", [False, True], ids=["one port", "two ports"])
def test_a_watched_task_that_takes_too_long_fails_with_the_reason(
    start: Any, two_port: bool,
) -> None:
    broker = start(a2a={"enabled": True}, scheduler=_with_limit(1.0), two_port=two_port)
    task = _task(broker, "infer", prompt="agent", options={"take_s": 20.0})
    _running(broker, "agent")
    watch = _watch(broker, task)

    assert 0.7 < broker.stop() < 5

    last = watch.result().strip().splitlines()[-1]
    assert '"state": "failed"' in last
    assert CUT_OFF in last
    wait_until(lambda: "agent" in broker.ollama.names("dropped"), 3)
    assert "Traceback" not in broker.log


def test_a_batch_begins_no_new_prompt_once_the_broker_stops(start: Any) -> None:
    broker = start(a2a={"enabled": True})
    names = [f"prompt-{i}" for i in range(6)]
    task = _task(broker, "batch_infer", prompts=names, options={"take_s": 1.0})
    _running(broker, "prompt-0")
    watch = _watch(broker, task)

    assert broker.stop() < 4

    assert broker.ollama.names("end") == ["prompt-0"]
    assert broker.ollama.names("start") == ["prompt-0"]
    events = watch.result()
    assert "answer to prompt-0" in events
    assert CUT_OFF in events
    assert '"failed": 5' in events


# ---------------------------------------------------------------------------
# An agent's task that the database keeps
# ---------------------------------------------------------------------------

KEPT = {"a2a": {"enabled": True}, "persistence": {"enabled": True}}


def _stored(broker: BrokerProcess) -> dict[str, tuple[str, str | None]]:
    """The state and the reason the database holds for each task."""
    path = broker.log_path.parent / "data" / "bastion.db"
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT task_id, state, payload FROM task_state").fetchall()
    db.close()
    return {task_id: (state, json.loads(kept)["error"]) for task_id, state, kept in rows}


@pytest.mark.parametrize("two_port", [False, True], ids=["one port", "two ports"])
@pytest.mark.parametrize("stream", [False, True], ids=["whole answer", "stream"])
def test_a_stop_stores_the_plain_reason_for_every_task_it_cuts_off(
    start: Any, stream: bool, two_port: bool,
) -> None:
    broker = start(**KEPT, scheduler=_with_limit(1.0), two_port=two_port)
    options = {"take_s": 20.0, "chunks": 40}
    tasks = [_task(broker, "infer", prompt="running", stream=stream, options=options)]
    _running(broker, "running")
    tasks += [
        _task(broker, "infer", prompt="waits"),
        _task(broker, "batch_infer", prompts=["waits", "too"]),
        _task(broker, "preload", num_requests=1),
    ]
    wait_until(lambda: broker.status()["queue_depth"] == 3)

    assert 0.9 < broker.stop() < 6

    assert _stored(broker) == dict.fromkeys(tasks, ("failed", CUT_OFF))
    assert broker.ollama.names("start") == ["running"]
    assert "Traceback" not in broker.log
    assert "did not get into the database" not in broker.log


@pytest.mark.parametrize(("skill", "params"), [
    ("infer", {"prompt": "cloud"}), ("batch_infer", {"prompts": ["cloud", "too"]}),
], ids=["infer", "batch"])
def test_a_stop_ends_an_agents_task_in_the_cloud_too(
    start: Any, skill: str, params: dict[str, Any],
) -> None:
    broker = start(**KEPT, scheduler=_with_limit(1.0))
    broker.ollama.installed.append("big:cloud")
    broker.ollama.remote.add("big:cloud")
    task = _task(broker, skill, model="big:cloud", options={"take_s": 20.0}, **params)
    _running(broker, "cloud")
    assert broker.inflight() == {}

    assert 0.9 < broker.stop() < 5

    assert _stored(broker) == {task: ("failed", CUT_OFF)}
    assert broker.ollama.names("start") == ["cloud"]
    wait_until(lambda: broker.ollama.names("dropped") == ["cloud"], 3, "Ollama to be told")
    assert "Traceback" not in broker.log


def test_a_task_the_database_keeps_may_finish_within_the_limit(start: Any) -> None:
    """Nobody watches it, but its answer can be read after the restart."""
    broker = start(**KEPT)
    running = _task(broker, "infer", prompt="agent", options={"take_s": 2.0})
    _running(broker, "agent")
    waiting = _task(broker, "infer", prompt="waits")
    wait_until(lambda: broker.status()["queue_depth"] == 1)

    _restart(broker, 15)

    done = broker.get(f"/a2a/tasks/{running}")
    assert done["status"]["state"] == "completed"
    assert "answer to agent" in json.dumps(done["artifacts"])
    cut_off = broker.get(f"/a2a/tasks/{waiting}")["status"]
    assert (cut_off["state"], cut_off["message"]) == ("failed", CUT_OFF)


def test_a_batch_that_waits_in_line_again_keeps_its_answers_in_a_stop(start: Any) -> None:
    """Ollama dropped its model, so its next prompt is a load, and the brake holds that."""
    broker = start(**KEPT, scheduler={
        "cooldown_seconds": 0.0, "swap_brake": {"min_spacing_seconds": 30.0},
    })
    broker.ollama.resident["a:1b"], broker.ollama.num_ctx["a:1b"] = time.monotonic(), None
    task = _task(broker, "batch_infer", prompts=["one", "two", "three"], options={"take_s": 0.5})
    _running(broker, "one")
    broker.ollama.keeps_nothing = True
    wait_until(lambda: broker.status()["queue_depth"] == 1, what="the batch to wait again")
    assert broker.inflight() == {}, "its slot went back"

    assert broker.stop() < 5

    assert broker.ollama.names("start") == ["one"]
    assert _stored(broker) == {task: ("completed", None)}
    with sqlite3.connect(broker.log_path.parent / "data" / "bastion.db") as db:
        kept = json.loads(db.execute("SELECT payload FROM task_state").fetchone()[0])
    db.close()
    results = kept["output_artifacts"][0]["parts"][0]["data"]["results"]
    assert results[0]["response"] == "answer to one"
    assert [one["error"] for one in results[1:]] == [CUT_OFF, CUT_OFF]


@pytest.mark.parametrize(("skill", "params"), [
    ("infer", {"prompt": "one"}),
    ("infer", {"prompt": "one", "stream": True}),
    ("batch_infer", {"prompts": ["one", "two"]}),
    ("preload", {"num_requests": 1}),
], ids=["infer", "stream", "batch", "preload"])
def test_a_task_refused_in_a_drain_is_not_told_of_a_full_queue(
    start: Any, skill: str, params: dict[str, Any],
) -> None:
    broker = start(**KEPT)
    assert broker.post("/broker/drain", {})[0] == 200
    task = _task(broker, skill, **params)
    wait_until(lambda: broker.get(f"/a2a/tasks/{task}")["status"]["state"] == "failed")
    said = broker.get(f"/a2a/tasks/{task}")["status"]["message"]
    assert said.startswith("Draining: operator request")
