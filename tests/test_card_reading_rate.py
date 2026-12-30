"""How often the card is read while requests wait: about once a second.

The scheduler looks at its queue ten times a second, and each look used to start
nvidia-smi: once when a request waited for its own model, four times when a model
waited for a busy one to make room. Now one reading serves for up to a second.

That must not weaken the gate. A model load still takes its own reading, a first
failed reading still lets one more request through, and a second one a second later
still pauses all work.
"""
# The fixtures are imported by name, and pytest hands them in as arguments.
# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

import bastion.gpu as gpu
import bastion.health as health
from bastion.models import GPUReading, GPUStatus
from bastion.scheduler import Scheduler
from tests.conftest import make_request
from tests.test_gpu_unreadable import (  # noqa: F401
    FINE,
    HOT,
    UNKNOWN,
    _config,
    _loaded,
    _scheduler,
    clock,
    no_wait,
    readings,
)
from tests.test_swap_room import Card, _broker, _nvidia_smi_says


@pytest.fixture
def taken(readings: list[GPUStatus], clock: list[float]) -> list[float]:
    """When the card was read, by whoever asked."""
    times: list[float] = []
    backend = gpu._backend
    assert backend is not None
    answer = backend.query_status

    async def query_status(timeout_seconds: float = 5) -> GPUStatus:
        times.append(clock[0])
        return await answer(timeout_seconds)

    backend.query_status = query_status  # type: ignore[method-assign]
    return times


async def _ticks(
    sched: Scheduler, clock: list[float], count: int, before: Callable[[], None] | None = None,
) -> None:
    for _ in range(count):
        if before is not None:
            before()
        await sched._process_tick()
        clock[0] += 0.1


def _busy(sched: Scheduler, *models: str) -> None:
    sched._has_inflight_fn = lambda model: model in models
    sched._inflight_count_fn = lambda: len(models)


# ── 1. How often ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_request_that_waits_for_its_model_has_the_card_read_once_a_second(
    clock: list[float], taken: list[float],
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    _busy(sched, "resident:7b")
    sched.queue.enqueue(make_request(model="resident:7b"))
    await _ticks(sched, clock, 100)
    assert sent == []
    assert 9 <= len(taken) <= 11, f"{len(taken)} readings in ten seconds"


@pytest.mark.asyncio
async def test_a_stream_of_short_requests_has_the_card_read_once_a_second(
    clock: list[float], taken: list[float],
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    ask = lambda: sched.queue.enqueue(make_request(model="resident:7b"))  # noqa: E731
    await _ticks(sched, clock, 100, before=ask)
    assert len(sent) == 100
    assert 9 <= len(taken) <= 11, f"{len(taken)} readings in ten seconds"


@pytest.mark.asyncio
async def test_a_reading_another_loop_took_counts_too(
    clock: list[float], taken: list[float],
) -> None:
    sched, _tracker, _sent = _scheduler(_config(), _loaded("resident:7b"))
    _busy(sched, "resident:7b")
    sched.queue.enqueue(make_request(model="resident:7b"))
    for _ in range(10):  # the snapshot loop reads the card at the start of each half second
        await health.query_gpu_status()
        await _ticks(sched, clock, 5)
    assert len(taken) == 10


@pytest.mark.asyncio
async def test_work_that_may_run_blind_does_not_ask_a_lost_card_at_every_turn(
    clock: list[float], readings: list[GPUStatus], taken: list[float],
) -> None:
    config = _config(hardware_gate_fail_mode="open")
    sched, _tracker, sent = _scheduler(config, _loaded("resident:7b"))
    readings[:] = [UNKNOWN]
    ask = lambda: sched.queue.enqueue(make_request(model="resident:7b"))  # noqa: E731
    await _ticks(sched, clock, 100, before=ask)
    assert len(sent) == 100
    assert 9 <= len(taken) <= 11, f"{len(taken)} readings in ten seconds"


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", [True, False], ids=["with the ledger", "without it"])
@pytest.mark.parametrize(
    ("other_gb", "limit"), [(0.0, "budget_full"), (8.0, "card_full")],
)
async def test_a_model_that_waits_for_room_has_the_card_read_once_a_second(
    other_gb: float, limit: str, ledger: bool, clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """a:1 may go and is not enough; b:1 is busy, and x:1 fits once it is done."""
    card = Card(other_gb, {"a:1": 2.0, "b:1": 16.0, "x:1": 14.0}, "a:1", "b:1")
    card.busy = {"b:1"}
    sched, ask = _broker(card, monkeypatch)
    if not ledger:
        sched.vram_manager = None
    taken: list[float] = []

    def figures() -> dict[str, Any]:
        taken.append(clock[0])
        return {"vram_free_mb": int(card.free() * 1024)}

    _nvidia_smi_says(monkeypatch, figures)
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    ask("x:1")
    await _ticks(sched, clock, 100)
    assert (card.unloaded, card.sent) == ([], [])
    assert sched.stall_reason == limit
    first_try = 4  # the tick, the journal, the booking and the look for room
    assert len(taken) <= 11 + first_try, f"{len(taken)} readings in ten seconds"

    card.busy = set()
    before = len(taken)
    await _ticks(sched, clock, 1)
    assert card.sent == ["x:1"], "it goes at once when the busy model is done"
    assert len(taken) > before + 1, "on readings of its own"


# ── 2. What it must not weaken ──────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", [True, False], ids=["with the ledger", "without it"])
@pytest.mark.parametrize(("now", "stall"), [(HOT, "gpu_unsafe"), (UNKNOWN, "gpu_unknown")])
async def test_a_load_does_not_rely_on_the_reading_at_hand(
    now: GPUStatus, stall: str, ledger: bool, clock: list[float], readings: list[GPUStatus],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fine a tenth of a second ago, and not any more."""
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    sched, tracker, sent = _scheduler(_config(), _loaded("resident:7b"), with_ledger=ledger)
    await health.query_gpu_status()
    clock[0] += 0.1
    readings[:] = [now]
    sched.queue.enqueue(make_request(model="wanted:7b"))
    await sched._process_tick()
    assert sent == []
    assert sched.stall_reason == stall
    tracker.unload_model.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", [True, False], ids=["with the ledger", "without it"])
@pytest.mark.parametrize(("now", "stall"), [(HOT, "gpu_unsafe"), (UNKNOWN, "gpu_unknown")])
async def test_the_last_reading_before_a_load_is_taken_after_the_look_for_room(
    now: GPUStatus, stall: str, ledger: bool, clock: list[float], readings: list[GPUStatus],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The look for room has just read the card. The load must not go by that one either."""
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    sched, tracker, sent = _scheduler(_config(), _loaded("resident:7b"), with_ledger=ledger)
    owner: Any = sched.vram_manager if ledger else tracker
    name = "reserve" if ledger else "can_load_model"
    look_for_room = getattr(owner, name)

    async def and_then_the_card_changes(*args: Any, **kwargs: Any) -> Any:
        found = await look_for_room(*args, **kwargs)
        readings[:] = [now]
        return found

    monkeypatch.setattr(owner, name, and_then_the_card_changes)
    sched.queue.enqueue(make_request(model="wanted:7b"))
    await sched._process_tick()
    assert readings == [now], "the look for room took place"
    assert sent == []
    assert sched.stall_reason == stall


@pytest.mark.asyncio
async def test_a_lost_card_gets_one_request_after_the_first_failed_reading_and_then_none(
    clock: list[float], readings: list[GPUStatus], taken: list[float], no_wait: None,
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    ask = lambda: sched.queue.enqueue(make_request(model="resident:7b"))  # noqa: E731
    await _ticks(sched, clock, 1, before=ask)
    lost_at = clock[0]
    readings[:] = [UNKNOWN]
    seen_at: list[float] = []

    async def dispatch(request: Any, needs_swap: bool = True) -> None:
        seen_at.append(clock[0])

    sched._dispatch = dispatch
    for _ in range(40):
        ask()
        await _ticks(sched, clock, 1)
    first_failure = next(t for t in taken if t >= lost_at)
    assert first_failure - lost_at <= 1.0, "the loss must be noticed within a second"
    assert len([t for t in seen_at if t >= first_failure]) == 1
    assert health.gpu_block_reason(sched.config.gpu) is not None


@pytest.mark.asyncio
async def test_a_failure_another_loop_noted_lets_one_request_through(
    clock: list[float], readings: list[GPUStatus], taken: list[float], no_wait: None,
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b", "other:7b"))
    for model in ("resident:7b", "other:7b", "resident:7b"):
        sched.queue.enqueue(make_request(model=model))
    readings[:] = [UNKNOWN]
    await health.query_gpu_status()
    clock[0] += 0.3
    await sched._process_tick()
    assert len(sent) == 1
    assert len(taken) == 1, "the scheduler has its answer already"
    await _ticks(sched, clock, 20)
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_a_single_failed_reading_holds_the_others_only_until_the_card_answers(
    clock: list[float], readings: list[GPUStatus], no_wait: None,
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b", "other:7b"))
    for model in ("resident:7b", "other:7b", "resident:7b"):
        sched.queue.enqueue(make_request(model=model))
    readings[:] = [UNKNOWN]
    await _ticks(sched, clock, 1)
    assert len(sent) == 1
    readings[:] = [FINE]
    await _ticks(sched, clock, 1)
    assert len(sent) == 3, "the failed reading is a tenth of a second old, and no reason to wait"


@pytest.mark.asyncio
async def test_a_failure_noted_in_between_does_not_put_the_pause_off(
    clock: list[float], readings: list[GPUStatus], taken: list[float],
) -> None:
    """Two loops fail 0.8 s apart. The second reading that counts is due a second after
    the first of them, and not a second after the latest."""
    sched, _tracker, _sent = _scheduler(_config(), _loaded("resident:7b"))
    _busy(sched, "resident:7b")
    sched.queue.enqueue(make_request(model="resident:7b"))
    readings[:] = [UNKNOWN]
    await health.query_gpu_status()
    clock[0] += 0.8
    await health.query_gpu_status()
    clock[0] += 0.3
    assert health.gpu_block_reason(sched.config.gpu) is None
    await sched._process_tick()
    assert health.gpu_block_reason(sched.config.gpu) is not None


@pytest.mark.asyncio
async def test_a_card_that_gets_too_hot_is_noticed_within_a_second(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    ask = lambda: sched.queue.enqueue(make_request(model="resident:7b"))  # noqa: E731
    await _ticks(sched, clock, 1, before=ask)
    readings[:] = [HOT]
    await _ticks(sched, clock, 10, before=ask)
    held_from = len(sent)
    await _ticks(sched, clock, 10, before=ask)
    assert len(sent) == held_from
    assert sched.stall_reason == "gpu_unsafe"


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [HOT, UNKNOWN], ids=["too hot", "unreadable"])
async def test_the_card_is_asked_again_before_work_is_held_back(
    before: GPUStatus, clock: list[float], readings: list[GPUStatus],
) -> None:
    """Another loop's reading is half a second old, and the card has recovered since."""
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    readings[:] = [UNKNOWN] if before is UNKNOWN else [HOT]
    await health.query_gpu_status()
    clock[0] += 2.0
    await health.query_gpu_status()
    clock[0] += 0.5
    readings[:] = [FINE]
    sched.queue.enqueue(make_request(model="resident:7b"))
    await sched._process_tick()
    assert len(sent) == 1
    assert sched.stall_reason == ""


@pytest.mark.asyncio
async def test_a_host_without_a_card_tool_is_never_held(clock: list[float]) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    assert (await health.query_gpu_status()).reading is GPUReading.UNMONITORED
    ask = lambda: sched.queue.enqueue(make_request(model="resident:7b"))  # noqa: E731
    await _ticks(sched, clock, 20, before=ask)
    assert len(sent) == 20


# ── 3. A wait for room ends when there is room, whoever made it ─────────


@pytest.mark.asyncio
async def test_a_wait_for_room_ends_when_another_program_leaves_the_card(
    clock: list[float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = Card(8.0, {"b:1": 16.0, "x:1": 9.0}, "b:1")
    card.busy = {"b:1"}
    sched, ask = _broker(card, monkeypatch)
    _nvidia_smi_says(monkeypatch, lambda: {"vram_free_mb": int(card.free() * 1024)})
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    ask("x:1")
    await _ticks(sched, clock, 5)
    assert (sched.stall_reason, card.sent) == ("card_full", [])
    card.other_gb = 0.0
    await _ticks(sched, clock, 11)
    assert card.sent == ["x:1"], "b:1 is still busy, and there is room beside it"


async def _waits_for_a_busy_model_beside_another_program(
    ledger: bool, clock: list[float], monkeypatch: pytest.MonkeyPatch,
) -> tuple[Card, Scheduler, Callable[[str], None]]:
    """x:1 finds no room on the card until b:1 is done. The last reading is 0.4 s old."""
    card = Card(8.0, {"b:1": 16.0, "x:1": 9.0, "s:1": 1.0}, "b:1")
    card.busy = {"b:1"}
    sched, ask = _broker(card, monkeypatch)
    if not ledger:
        sched.vram_manager = None
    _nvidia_smi_says(monkeypatch, lambda: {"vram_free_mb": int(card.free() * 1024)})
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    ask("x:1")
    await _ticks(sched, clock, 5)
    assert (sched.stall_reason, card.sent) == ("card_full", [])
    return card, sched, ask


def _b_ends_and_ollama_drops_it(card: Card) -> None:
    card.busy = set()
    card.loaded.remove("b:1")


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", [True, False], ids=["with the ledger", "without it"])
async def test_a_wait_for_room_ends_at_once_when_ollama_drops_the_busy_model(
    ledger: bool, clock: list[float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dropped model is off Ollama's list, and the reading at hand is from before. By
    those two there never will be room, so x:1 would be passed over for five seconds."""
    card, sched, _ask = await _waits_for_a_busy_model_beside_another_program(
        ledger, clock, monkeypatch,
    )
    _b_ends_and_ollama_drops_it(card)
    await _ticks(sched, clock, 1)
    assert card.sent == ["x:1"], sched.stall_detail


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", [True, False], ids=["with the ledger", "without it"])
async def test_a_model_that_waited_for_room_is_passed_over_once_none_is_coming(
    ledger: bool, clock: list[float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other program takes what b:1 leaves. Then x:1 must not hold up a small model."""
    card, sched, ask = await _waits_for_a_busy_model_beside_another_program(
        ledger, clock, monkeypatch,
    )
    ask("s:1")
    await _ticks(sched, clock, 1)
    assert card.sent == [], "room is coming, so x:1 keeps its place"
    _b_ends_and_ollama_drops_it(card)
    card.other_gb = 24.0
    await _ticks(sched, clock, 2)  # one tick tries one model
    assert card.sent == ["s:1"]
    assert sched.queue.model_queue_size("x:1") == 1


@pytest.mark.asyncio
async def test_a_wait_for_room_still_notices_a_model_that_was_pinned_meanwhile(
    clock: list[float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client told Ollama to keep b:1 for good. No wait helps then, and x:1 is refused."""
    card = Card(0.0, {"b:1": 16.0, "x:1": 14.0}, "b:1")
    card.busy = {"b:1"}
    sched, ask = _broker(card, monkeypatch)
    _nvidia_smi_says(monkeypatch, lambda: {"vram_free_mb": int(card.free() * 1024)})
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    ask("x:1")
    await _ticks(sched, clock, 5)
    assert sched.stall_reason == "budget_full"
    assert not sched._brake.is_latched("x:1")
    sched.vram._pinned = {"b:1"}
    await _ticks(sched, clock, 1)
    assert sched._brake.is_latched("x:1")


@pytest.mark.asyncio
async def test_a_model_the_booking_has_room_for_does_not_wait(
    clock: list[float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The booking overlooks a few dozen MB between a model's booked and measured size.
    A load goes by the booking, so the look for room must not be the stricter one."""
    card = Card(0.0, {"b:1": 16.0, "c:1": 5.0, "x:1": 10.0}, "b:1", "c:1")
    card.busy = {"b:1", "c:1"}
    sched, ask = _broker(card, monkeypatch)
    _nvidia_smi_says(monkeypatch, lambda: {"vram_free_mb": int(card.free() * 1024)})
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    ask("x:1")
    await _ticks(sched, clock, 5)
    assert (sched.stall_reason, card.sent) == ("card_full", [])
    card.sizes["b:1"] = 16.05
    card.loaded.remove("c:1")  # Ollama let it go by itself; b:1 is still busy
    card.busy = {"b:1"}
    sched.vram.residency_cache.invalidate()
    await _ticks(sched, clock, 11)  # the free memory shows at the next reading
    assert card.sent == ["x:1"]
