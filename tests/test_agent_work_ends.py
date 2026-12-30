"""An agent's task, batch and lease hold the card for as long as they are wanted, and no longer.

Against a listening broker with its real queue and scheduler, and a stand-in Ollama that
writes down when it starts, ends and drops each answer.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import bastion.a2a as a2a_mod
import bastion.gpu as gpu_mod
import bastion.server as server_mod
from bastion.models import GPUReading, GPUStatus, ModelLease
from tests.live_run_b import QUICK_SCHEDULER, LiveBroker, wait_until

DECLARED = {"a:1b": {"vram_gb": 1.0}}


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Callable[..., LiveBroker]]:
    live: list[LiveBroker] = []

    def begin(**config: Any) -> LiveBroker:
        live.append(LiveBroker(monkeypatch, tmp_path, a2a={"enabled": True}, **config))
        return live[-1]

    yield begin
    for broker in live:
        broker.close()


def _task(broker: LiveBroker, skill: str, model: str = "a:1b", **params: Any) -> str:
    status, task = broker.post("/a2a/tasks", {
        "skill_id": skill, "params": {"model": model, **params},
    })
    assert status == 201, task
    return task["id"]


def _ended(broker: LiveBroker, task_id: str, timeout: float = 15.0) -> dict:
    def over() -> dict | None:
        task = broker.get(f"/a2a/tasks/{task_id}")
        return task if task["status"]["state"] in ("completed", "failed", "canceled") else None

    return wait_until(over, timeout, "the task to end")


# ---------------------------------------------------------------------------
# Cancelling a task
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("skill", "params"), [
    ("infer", {"prompt": "work"}),
    ("infer", {"prompt": "work", "stream": True}),
    ("batch_infer", {"prompts": ["work", "more work"]}),
], ids=["whole answer", "stream", "batch"])
def test_cancelling_a_running_task_stops_its_work(
    start: Any, skill: str, params: dict[str, Any],
) -> None:
    broker = start()
    task = _task(broker, skill, options={"take_s": 5.0, "chunks": 50}, **params)
    wait_until(lambda: broker.ollama.names("start") == ["work"])

    assert broker.ask("DELETE", f"/a2a/tasks/{task}")[1]["status"] == "canceled"

    wait_until(lambda: broker.ollama.names("dropped") == ["work"], 3, "Ollama to be told")
    wait_until(lambda: not broker.inflight(), 3, "the slot to come back")
    assert broker.post("/api/generate", broker.generate("a:1b", "next"))[0] == 200
    assert broker.ollama.names("start") == ["work", "next"]
    assert broker.get(f"/a2a/tasks/{task}")["status"]["state"] == "canceled"
    assert broker.status()["circuit_breaker"]["consecutive_failures"] == 0


@pytest.mark.parametrize(("skill", "params"), [
    ("infer", {"prompt": "unwanted"}),
    ("batch_infer", {"prompts": ["unwanted", "too"]}),
    ("preload", {"num_requests": 1}),
])
def test_a_task_cancelled_in_the_queue_never_starts(
    start: Any, skill: str, params: dict[str, Any],
) -> None:
    broker = start(models=DECLARED)
    first = broker.later("/api/generate", broker.generate("a:1b", "first", take_s=1.0))
    wait_until(lambda: broker.ollama.names("start") == ["first"])
    task = _task(broker, skill, **params)
    wait_until(lambda: broker.status()["queue_depth"] == 1)

    assert broker.ask("DELETE", f"/a2a/tasks/{task}")[0] == 200
    wait_until(lambda: broker.status()["queue_depth"] == 0, 3, "the queue to empty")

    assert first.result()[0] == 200
    assert broker.post("/api/generate", broker.generate("a:1b", "next"))[0] == 200
    assert broker.ollama.names("start") == ["first", "next"]
    assert broker.status()["active_leases"] == []


def test_the_event_stream_carries_a_whole_answer(start: Any) -> None:
    """Whoever follows a task needs no second request for its answer."""
    broker = start()
    task = _task(broker, "infer", prompt="followed", options={"take_s": 0.5})
    events = broker.ask("GET", f"/a2a/tasks/{task}/stream", timeout=5)[1]
    assert events.index("answer to followed") < events.index('"state": "completed"')


def test_the_event_stream_of_a_finished_task_says_so_and_ends(start: Any) -> None:
    broker = start()
    task = _task(broker, "infer", prompt="quick")
    _ended(broker, task)
    status, events, _ = broker.ask("GET", f"/a2a/tasks/{task}/stream", timeout=5)
    assert status == 200
    assert '"state": "completed"' in events


# ---------------------------------------------------------------------------
# A batch
# ---------------------------------------------------------------------------


def _longest_pause(broker: LiveBroker, names: list[str]) -> float:
    ends = [broker.ollama.when("end", name) for name in names[:-1]]
    starts = [broker.ollama.when("start", name) for name in names[1:]]
    return max(begin - end for end, begin in zip(ends, starts, strict=True))


@pytest.mark.parametrize("resident", [False, True], ids=["loaded for it", "loaded before"])
def test_a_batch_rests_where_single_requests_do(start: Any, resident: bool) -> None:
    broker = start(scheduler={**QUICK_SCHEDULER, "strain_governor": {
        "idle_reset_seconds": 1.0, "pace_after_busy_seconds": 0.5,
        "pace_period_seconds": 0.5, "pace_rest_seconds": 0.8,
    }})
    if resident:
        assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    names = [f"prompt-{i}" for i in range(12)]
    task = _task(broker, "batch_infer", prompts=names, options={"take_s": 0.15})
    result = _ended(broker, task)

    assert result["artifacts"][0]["parts"][0]["data"]["succeeded"] == len(names)
    assert _longest_pause(broker, names) >= 0.7


class _Card(gpu_mod.StubBackend):
    """A card that draws much power while Ollama works, and can fall off the bus."""

    def __init__(self) -> None:
        self.at_work: Callable[[], bool] = lambda: False
        self.gone = False
        self.asked = 0

    async def query_status(self, timeout_seconds: float = 5) -> GPUStatus:
        self.asked += 1
        if self.gone:
            return GPUStatus(reading=GPUReading.UNKNOWN, reading_error="fell off the bus")
        return GPUStatus(
            reading=GPUReading.OK, temperature_c=50, vram_used_mb=1000, vram_free_mb=23000,
            vram_total_mb=24000, power_draw_watts=280.0 if self.at_work() else 30.0,
        )


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> _Card:
    backend = _Card()
    monkeypatch.setattr(gpu_mod, "_backend", backend)
    return backend


@pytest.mark.parametrize("resident", [False, True], ids=["loaded for it", "loaded before"])
def test_a_batch_rests_when_the_card_draws_much_power(
    start: Any, card: _Card, resident: bool,
) -> None:
    broker = start(
        gpu={"total_vram_gb": 24, "max_power_watts": 300},
        observability={"snapshot_interval_s": 0.25},
        scheduler={**QUICK_SCHEDULER, "strain_governor": {
            "pace_after_busy_seconds": 600.0, "pace_power_seconds": 1.0,
            "pace_rest_seconds": 0.8,
        }},
    )
    card.at_work = lambda: any(broker.ollama.busy.values())
    if resident:
        assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    names = [f"prompt-{i}" for i in range(4)]
    _ended(broker, _task(broker, "batch_infer", prompts=names, options={"take_s": 1.3}))
    assert _longest_pause(broker, names) >= 0.7


def test_the_card_is_read_for_as_long_as_a_task_may_go_on_in_a_stop(
    start: Any, card: _Card, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With two ports, this one can be done while an agent still watches on the other."""
    broker = start(observability={"snapshot_interval_s": 0.25})
    handler = server_mod._a2a_handler
    assert handler is not None
    task = _task(broker, "infer", prompt="watched", options={"take_s": 2.0})
    wait_until(lambda: broker.ollama.names("start") == ["watched"])
    handler._store.subscribe(task)
    monkeypatch.setattr(server_mod, "_stop_by", time.monotonic() + 5.0)
    asked = card.asked

    broker._serving.stop()

    assert broker.ollama.names("end") == ["watched"]
    assert card.asked - asked >= 5


def test_a_batch_takes_the_long_cool_down_too(start: Any) -> None:
    broker = start(scheduler={**QUICK_SCHEDULER, "strain_governor": {
        "pace_rest_seconds": 0.0, "cooldown_after_busy_seconds": 1.0, "cooldown_seconds": 1.5,
    }})
    names = [f"prompt-{i}" for i in range(10)]
    task = _task(broker, "batch_infer", prompts=names, options={"take_s": 0.2})
    _ended(broker, task)
    assert _longest_pause(broker, names) >= 1.4


def test_a_batch_keeps_the_gap_between_two_answers(start: Any) -> None:
    broker = start(scheduler={**QUICK_SCHEDULER, "min_inference_gap_seconds": 0.4})
    names = ["one", "two", "three"]
    _ended(broker, _task(broker, "batch_infer", prompts=names))
    pauses = [
        broker.ollama.when("start", b) - broker.ollama.when("end", a)
        for a, b in zip(names, names[1:], strict=False)
    ]
    assert min(pauses) >= 0.38


def test_a_batch_waits_for_a_card_over_its_limits(
    start: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = start()
    hot_until = [0.0]
    monkeypatch.setattr(
        a2a_mod, "gpu_limit_reason",
        lambda _config: "the card is too hot" if time.monotonic() < hot_until[0] else None,
    )
    names = ["one", "two", "three"]
    task = _task(broker, "batch_infer", prompts=names, options={"take_s": 0.5})
    wait_until(lambda: "one" in broker.ollama.names("start"))
    hot_until[0] = time.monotonic() + 1.5
    assert _ended(broker, task)["artifacts"][0]["parts"][0]["data"]["succeeded"] == 3
    assert _longest_pause(broker, names) >= 0.9


def test_a_batch_on_a_card_that_stays_hot_ends_with_the_reason(
    start: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = start(proxy={"queue_timeout_seconds": 3.0})
    monkeypatch.setattr(a2a_mod, "gpu_limit_reason", lambda _config: "the card is too hot")
    result = _ended(broker, _task(broker, "batch_infer", prompts=["one", "two", "three"]))
    data = result["artifacts"][0]["parts"][0]["data"]
    assert (data["succeeded"], data["failed"]) == (1, 2)
    assert "the card is too hot" in data["results"][2]["error"]
    assert broker.ollama.names("start") == ["one"]


def test_a_batch_longer_than_one_answer_may_take_keeps_its_slot(
    start: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_mod, "_ANSWER_GRACE_SECONDS", 0.5)
    broker = start(
        proxy={"inference_timeout_seconds": 1.0},
        gpu={"total_vram_gb": 24, "headroom_gb": 0, "hardware_margin_gb": 0},
    )
    broker.ollama.vram_gb = 15.0  # one at a time
    names = [f"prompt-{i}" for i in range(8)]
    task = _task(broker, "batch_infer", prompts=names, options={"take_s": 0.5})
    wait_until(lambda: broker.ollama.names("start"))
    other = broker.later("/api/generate", broker.generate("b:1b", "other"))
    time.sleep(2.5)
    assert broker.inflight() == {"a:1b": 1}
    assert _ended(broker, task)["status"]["state"] == "completed"
    assert other.result()[0] == 200
    assert broker.ollama.when("start", "other") >= broker.ollama.when("end", names[-1])


# ---------------------------------------------------------------------------
# A lease
# ---------------------------------------------------------------------------


def _lease(broker: LiveBroker, model: str = "a:1b") -> dict:
    task = _ended(broker, _task(broker, "preload", model, num_requests=5))
    assert task["status"]["state"] == "completed", task
    return task["artifacts"][0]["parts"][0]["data"]


def test_a_lease_given_back_frees_the_card(start: Any) -> None:
    broker = start(models=DECLARED)
    lease = _lease(broker)
    status, answer = broker.post("/broker/unload", {"model": "a:1b"})
    assert status == 409, "a leased model stays"

    assert broker.ask("DELETE", f"/a2a/leases/{lease['lease_id']}")[0] == 200
    status, answer = broker.post("/broker/unload", {"model": "a:1b"})
    assert (status, answer["status"]) == (200, "unloaded")


def test_a_lease_nobody_uses_frees_the_card(start: Any) -> None:
    broker = start(models=DECLARED)
    lease_id = _lease(broker)["lease_id"]
    handler = server_mod._a2a_handler
    assert handler is not None
    lease: ModelLease = handler._leases[lease_id]

    # A request for the model is a sign of life, as a heartbeat is.
    lease.last_activity -= 50
    assert broker.post("/api/generate", broker.generate("a:1b", "in use"))[0] == 200
    lease.last_activity -= 50
    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 409

    lease.last_activity -= 50
    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 200


def test_a_request_does_not_bring_a_lease_back_that_is_over(start: Any) -> None:
    """The sweep comes every 30 s. A request that comes before it finds the lease ended."""
    broker = start(models=DECLARED)
    lease = _lease(broker)
    handler = server_mod._a2a_handler
    assert handler is not None
    handler._leases[lease["lease_id"]].last_activity -= 61
    heartbeat = (f"/a2a/leases/{lease['lease_id']}/heartbeat", {
        "fencing_token": lease["fencing_token"],
    })

    request = broker.later("/api/generate", broker.generate("A:1b", "a stranger's", take_s=1.0))
    wait_until(lambda: "a stranger's" in broker.ollama.names("start"))
    assert broker.post(*heartbeat)[0] == 409, "while it runs"
    assert request.result()[0] == 200

    assert broker.post(*heartbeat)[0] == 409, "and after it"
    assert broker.status()["active_leases"] == []
    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 200


@pytest.mark.parametrize("sweep_seconds", [30.0, 0.05], ids=["", "swept meanwhile"])
@pytest.mark.parametrize("wait", ["for the answer", "in the queue"])
def test_a_lease_outlasts_a_request_longer_than_its_idle_limit(
    start: Any, monkeypatch: pytest.MonkeyPatch, wait: str, sweep_seconds: float,
) -> None:
    """A model that is at work, or about to be, is not idle."""
    monkeypatch.setattr(a2a_mod, "_SWEEP_SECONDS", sweep_seconds)
    broker = start(models=DECLARED)
    lease_id = _lease(broker)["lease_id"]
    handler = server_mod._a2a_handler
    assert handler is not None
    handler._leases[lease_id].idle_timeout = 1.0
    take_s = 2.0
    if wait == "in the queue":  # the scheduler waits for the first answer of a new model
        first = broker.later("/api/generate", broker.generate("b:1b", "first", take_s=2.0))
        wait_until(lambda: "first" in broker.ollama.names("start"))
        take_s = 0.0
    assert broker.post("/api/generate", broker.generate("a:1b", "long", take_s=take_s))[0] == 200

    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 409
    if wait == "in the queue":
        assert first.took >= 1.9, "nothing was waited for"

    time.sleep(1.2)
    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 200


def test_a_swept_lease_takes_its_reservation_along(
    start: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(a2a_mod, "_SWEEP_SECONDS", 0.1)
    broker = start(models=DECLARED)
    lease_id = _lease(broker)["lease_id"]
    handler = server_mod._a2a_handler
    assert handler is not None
    assert handler.has_active_reservation("a:1b")

    handler._leases[lease_id].last_activity -= 61
    wait_until(lambda: not handler._leases, 3, "the sweep")

    assert not handler.has_active_reservation("a:1b")
    assert broker.post("/broker/unload", {"model": "a:1b"})[0] == 200


# ---------------------------------------------------------------------------
# Which models an agent may preload
# ---------------------------------------------------------------------------


def test_an_agent_can_preload_any_installed_model(start: Any) -> None:
    """The shipped config declares none, and the other two ways in don't ask for it."""
    broker = start()
    assert broker.config.models == {}
    assert _lease(broker, "b:1b")["model"] == "b:1b"
    assert "b:1b" in broker.ollama.resident


def test_a_name_that_is_not_installed_costs_no_model_its_place(start: Any) -> None:
    broker = start(gpu={"total_vram_gb": 24, "headroom_gb": 0, "hardware_margin_gb": 0})
    broker.ollama.vram_gb = 20.0
    assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    task = _ended(broker, _task(broker, "preload", "typo:7b", num_requests=1))
    assert task["status"]["state"] == "failed"
    assert "Unknown model: typo:7b" in task["status"]["message"]
    assert list(broker.ollama.resident) == ["a:1b"]
