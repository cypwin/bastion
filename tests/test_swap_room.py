"""Making room for a model: unload what helps, and nothing that does not.

A review on 2026-12-22 ran swaps on a card where another program holds memory,
and with an nvidia-smi whose free-memory figure lags an unload. The broker
unloaded idle models that could not make enough room, let the model that never
fits hold up every other load, and unloaded two or three models for one.

A card that gets too hot between two unloads used to lose every idle model: the
"too hot" was taken for "still no room".
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

import bastion.health as health
import bastion.server as server
from bastion.gpu.stub import StubBackend
from bastion.models import (
    BrokerConfig,
    GPUConfig,
    GPUReading,
    GPUStatus,
    LoadedModel,
    ModelInfo,
    SchedulerConfig,
    SwapBrakeConfig,
)
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMManager, VRAMTracker
from tests.conftest import make_request

GB = 1024 ** 3


class Card:
    """A 32 GB card with an Ollama on it and, if asked, another program."""

    def __init__(self, other_gb: float, sizes: dict[str, float], *loaded: str) -> None:
        self.other_gb = other_gb
        self.sizes = sizes
        self.loaded = list(loaded)
        self.unloaded: list[str] = []
        self.sent: list[str] = []
        self.busy: set[str] = set()
        self.lag: list[float] = []  # old figures nvidia-smi still answers with

    def free(self) -> float:
        return 32.0 - self.other_gb - sum(self.sizes[m] for m in self.loaded)

    async def read_free(self) -> float:
        return self.lag.pop(0) if self.lag else self.free()

    async def get_loaded(self) -> list[LoadedModel]:
        return [
            LoadedModel(
                name=m, size_bytes=int(self.sizes[m] * GB), vram_gb=self.sizes[m], details={},
            )
            for m in self.loaded
        ]


def _broker(
    card: Card, monkeypatch: pytest.MonkeyPatch, lag_readings: int = 0,
) -> tuple[Scheduler, Callable[[str], None]]:
    config = BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0),
        scheduler=SchedulerConfig(
            cooldown_seconds=0.0,
            swap_brake=SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=1_000_000.0),
        ),
        models={name: ModelInfo(vram_gb=size) for name, size in card.sizes.items()},
    )
    tracker = VRAMTracker(config)
    tracker.get_loaded_models = card.get_loaded  # type: ignore[method-assign]

    async def unload(model: str) -> bool:
        card.lag = [card.free()] * lag_readings
        card.loaded.remove(model)
        card.unloaded.append(model)
        tracker.residency_cache.invalidate()
        await tracker.log_vram_snapshot("model_unload")  # the real one reads the card here too
        return True

    tracker.unload_model = unload  # type: ignore[method-assign]
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", card.read_free)
    monkeypatch.setattr("bastion.vram.asyncio.sleep", AsyncMock())

    async def dispatch(request: Any, needs_swap: bool = True) -> None:
        card.sent.append(request.model)
        if request.model not in card.loaded:
            card.loaded.append(request.model)
            tracker.residency_cache.invalidate()

    sched = Scheduler(
        config, AffinityQueue(config.scheduler), tracker, dispatch,
        vram_manager=VRAMManager.for_config(tracker),
        has_inflight_fn=lambda m: m in card.busy,
        inflight_count_fn=lambda: len(card.busy),
    )
    return sched, lambda model: sched.queue.enqueue(make_request(model=model))


def _nvidia_smi_says(
    monkeypatch: pytest.MonkeyPatch, figures: Callable[[], dict[str, Any]],
) -> None:
    """Whoever reads the card gets these figures; cool and quiet where none is given."""
    backend = StubBackend()

    async def query_status(timeout_seconds: float = 5) -> GPUStatus:
        cool: dict[str, Any] = {"temperature_c": 60, "power_draw_watts": 300.0}
        return GPUStatus(reading=GPUReading.OK, **{**cool, **figures()})

    backend.query_status = query_status  # type: ignore[method-assign]
    monkeypatch.setattr("bastion.gpu._backend", backend)


HOT = {"temperature_c": 83}


def _set_limits(sched: Scheduler) -> None:
    sched.config.gpu.max_temperature_c = 82
    sched.config.gpu.max_power_watts = 450.0


def _says_it_is_too_hot(sched: Scheduler) -> bool:
    words = "GPU temperature 83\u00b0C exceeds limit 82\u00b0C"
    return (sched.stall_reason, sched.stall_detail) == ("gpu_unsafe", words)


@pytest.mark.asyncio
async def test_a_model_the_card_has_no_room_for_unloads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another program holds 24 GB; both idle models together free 6 GB."""
    card = Card(24.0, {"a:1": 3.0, "b:1": 3.0, "x:1": 9.0}, "a:1", "b:1")
    sched, ask = _broker(card, monkeypatch)
    ask("x:1")
    for _ in range(3):
        await sched._process_tick()
    assert card.unloaded == []
    assert card.sent == []
    assert sched.stall_reason == "card_full"
    assert "x:1" in sched.stall_detail
    assert "2.0 GB free" in sched.stall_detail


@pytest.mark.asyncio
async def test_a_moment_of_high_power_between_two_unloads_costs_no_other_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After each unload the swap asks again whether there is room. A "no" for the power
    of that moment would unload the next idle model, and the next, for nothing."""
    idle = {f"idle{n}:1": 4.0 for n in range(5)}
    card = Card(0.0, {**idle, "x:1": 13.0}, *idle)  # 26 GB budget: two of the five must go
    sched, ask = _broker(card, monkeypatch)
    sched.config.gpu.max_power_watts = 450.0
    over = GPUStatus(reading=GPUReading.OK, temperature_c=60, power_draw_watts=451.0)
    monkeypatch.setattr("bastion.vram.query_gpu_status", AsyncMock(return_value=over))
    ask("x:1")
    await sched._process_tick()
    assert len(card.unloaded) == 2
    assert card.sent == ["x:1"]


@pytest.mark.asyncio
async def test_a_moment_of_high_power_does_not_make_the_swap_start_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every reader of the card sees it this time, and the load itself comes after it."""
    idle = {f"idle{n}:1": 4.0 for n in range(5)}
    card = Card(0.0, {**idle, "x:1": 13.0}, *idle)  # two of the five must go
    sched, ask = _broker(card, monkeypatch)
    _set_limits(sched)
    over = {"power_draw_watts": 451.0}
    _nvidia_smi_says(monkeypatch, lambda: over if len(card.unloaded) == 1 else {})
    ask("x:1")
    await sched._process_tick()
    assert len(card.unloaded) == 2
    assert card.sent == ["x:1"]


@pytest.mark.asyncio
async def test_a_card_that_gets_too_hot_between_two_unloads_costs_no_further_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idle = {f"idle{n}:1": 4.0 for n in range(5)}
    card = Card(0.0, {**idle, "x:1": 13.0, "s:1": 1.0}, *idle)  # two of the five must go
    sched, ask = _broker(card, monkeypatch)
    _set_limits(sched)
    hot = [True]
    _nvidia_smi_says(monkeypatch, lambda: HOT if card.unloaded and hot[0] else {})
    ask("x:1")
    ask("s:1")
    await sched._process_tick()
    assert len(card.unloaded) == 1
    assert card.sent == []
    assert _says_it_is_too_hot(sched), sched.stall_detail

    await sched._process_tick()
    assert len(card.unloaded) == 1, "nothing goes while the card has to rest"
    assert sched.queue.model_queue_size("x:1") == 1

    hot[0] = False
    await sched._process_tick()
    assert len(card.unloaded) == 2
    assert card.sent == ["x:1"], "it kept its place in line"


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", [True, False], ids=["with the ledger", "without it"])
async def test_a_card_that_gets_too_hot_before_the_first_unload_costs_no_model(
    ledger: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fine at the start of the tick, too hot when the swap looks again."""
    card = Card(0.0, {"a:1": 10.0, "b:1": 10.0, "x:1": 13.0}, "a:1", "b:1")
    sched, ask = _broker(card, monkeypatch)
    _set_limits(sched)
    if not ledger:
        sched.vram_manager = None
    readings: list[dict[str, Any]] = [{}]
    _nvidia_smi_says(monkeypatch, lambda: readings.pop() if readings else HOT)
    ask("x:1")
    await sched._process_tick()
    assert card.unloaded == []
    assert _says_it_is_too_hot(sched), sched.stall_detail


@pytest.mark.asyncio
async def test_after_a_failed_unload_on_a_hot_card_no_other_model_is_tried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = Card(0.0, {"a:1": 10.0, "b:1": 10.0, "x:1": 13.0}, "a:1", "b:1")
    sched, ask = _broker(card, monkeypatch)
    _set_limits(sched)
    tried: list[str] = []
    _nvidia_smi_says(monkeypatch, lambda: HOT if tried else {})

    async def unload(model: str) -> bool:
        tried.append(model)
        await health.query_gpu_status()  # another loop reads the card meanwhile
        return False

    sched.vram.unload_model = unload  # type: ignore[method-assign]
    ask("x:1")
    await sched._process_tick()
    assert tried == ["a:1"]
    assert _says_it_is_too_hot(sched), sched.stall_detail


@pytest.mark.asyncio
async def test_a_hot_card_after_the_last_unload_is_the_reason_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is room now, so the check before the load is the one that says no."""
    card = Card(0.0, {"a:1": 20.0, "x:1": 13.0}, "a:1")
    sched, ask = _broker(card, monkeypatch)
    _set_limits(sched)
    _nvidia_smi_says(monkeypatch, lambda: HOT if card.unloaded else {})
    ask("x:1")
    await sched._process_tick()
    assert card.unloaded == ["a:1"]
    assert card.sent == []
    assert _says_it_is_too_hot(sched), sched.stall_detail


@pytest.mark.asyncio
async def test_unloading_down_to_the_allowed_number_stops_on_a_hot_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is room for x:1, but only two models may be loaded: three of the five must go."""
    idle = {f"idle{n}:1": 1.0 for n in range(5)}
    card = Card(0.0, {**idle, "x:1": 2.0}, *idle)
    sched, ask = _broker(card, monkeypatch)
    _set_limits(sched)
    sched.config.scheduler.ollama_max_loaded_models = 2
    hot = [True]
    _nvidia_smi_says(monkeypatch, lambda: HOT if card.unloaded and hot[0] else {})
    ask("x:1")
    await sched._process_tick()
    assert len(card.unloaded) == 1
    assert card.sent == []
    assert _says_it_is_too_hot(sched), sched.stall_detail
    assert sched.vram_manager is not None
    assert sched.vram_manager.reserved_bytes == 0, "the booking is given back"

    hot[0] = False
    await sched._process_tick()
    assert len(card.unloaded) == 3
    assert card.sent == ["x:1"]


async def _one_swap(
    card: Card, monkeypatch: pytest.MonkeyPatch, *, allowed: int, hot_from: int,
    hot_until: float = math.inf,
) -> tuple[Scheduler, int, list[str]]:
    """One tick for x:1 on a card that is too hot from one reading on, for good or up to another.

    The free memory comes from the same card as the temperature, so asking for one
    tells the other. Returns the number of readings taken, and the models whose unload
    began after a hot one.
    """
    health.reset_gpu_readings()
    sched, ask = _broker(card, monkeypatch)
    _set_limits(sched)
    sched.config.scheduler.ollama_max_loaded_models = allowed
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    taken = 0

    def figures() -> dict[str, Any]:
        nonlocal taken
        taken += 1
        free = {"vram_free_mb": int(card.free() * 1024)}
        return {**free, **HOT} if hot_from <= taken <= hot_until else free

    _nvidia_smi_says(monkeypatch, figures)
    begun_while_hot: list[str] = []
    really_unload = sched.vram.unload_model

    async def unload(model: str) -> bool:
        if hot_from <= taken <= hot_until:
            begun_while_hot.append(model)
        return await really_unload(model)

    sched.vram.unload_model = unload  # type: ignore[method-assign]
    ask("x:1")
    await sched._process_tick()
    return sched, taken, begun_while_hot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("idle_count", "idle_gb", "wanted_gb", "allowed", "must_go"),
    [(5, 4.0, 13.0, 10, 2), (1, 20.0, 13.0, 10, 1), (5, 1.0, 2.0, 2, 3)],
    ids=["for the room", "for the room, and it is the only one", "for the number of models"],
)
async def test_no_unload_begins_once_a_reading_says_too_hot(
    idle_count: int, idle_gb: float, wanted_gb: float, allowed: int, must_go: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The card gets too hot at the first reading of a swap, then at the second, and so on."""
    idle = {f"idle{n}:1": idle_gb for n in range(idle_count)}
    gone_when_put_off: set[int] = set()
    for hot_from in itertools.count(1):
        card = Card(0.0, {**idle, "x:1": wanted_gb}, *idle)
        sched, taken, begun_while_hot = await _one_swap(
            card, monkeypatch, allowed=allowed, hot_from=hot_from,
        )
        assert begun_while_hot == [], f"too hot since reading {hot_from}"
        if taken < hot_from:
            break  # the swap was over before the card got hot: every reading had its turn
        if not card.sent:
            gone_when_put_off.add(len(card.unloaded))
            assert _says_it_is_too_hot(sched), sched.stall_detail
    assert card.sent == ["x:1"]
    assert len(card.unloaded) == must_go
    assert gone_when_put_off == set(range(must_go + 1)), "it got hot between any two of them"


@pytest.mark.asyncio
async def test_a_moment_of_heat_does_not_let_one_model_too_many_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One hot reading and cool again: the unload it stops must not simply be left out."""
    idle = {f"idle{n}:1": 1.0 for n in range(5)}
    gone_when_put_off: set[int] = set()
    for hot_at in itertools.count(1):
        card = Card(0.0, {**idle, "x:1": 2.0}, *idle)  # two may stay, so three must go
        sched, taken, _ = await _one_swap(
            card, monkeypatch, allowed=2, hot_from=hot_at, hot_until=hot_at,
        )
        if card.sent:
            assert len(card.unloaded) == 3, f"too hot at reading {hot_at} alone"
        else:
            gone_when_put_off.add(len(card.unloaded))
            assert _says_it_is_too_hot(sched), sched.stall_detail
        if taken < hot_at:
            break  # the swap was over before the card got hot: every reading had its turn
    assert card.sent == ["x:1"]
    assert gone_when_put_off >= {1, 2}, "the hot reading fell between any two unloads"


@pytest.mark.asyncio
async def test_a_model_that_never_fits_does_not_hold_up_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = Card(24.0, {"a:1": 3.0, "x:1": 9.0, "s:1": 1.0}, "a:1")
    sched, ask = _broker(card, monkeypatch)
    ask("x:1")  # the oldest request wins every pick
    ask("s:1")
    for _ in range(3):
        await sched._process_tick()
    assert card.sent == ["s:1"]
    assert card.unloaded == []
    assert sched.queue.model_queue_size("x:1") == 1, "it waits: the other program may leave"

    card.other_gb = 0.0
    sched._no_room["x:1"] = sched._no_room["x:1"]._replace(passed_over_until=0.0)
    await sched._process_tick()
    assert card.sent == ["s:1", "x:1"]


@pytest.mark.asyncio
async def test_a_busy_model_that_will_leave_keeps_the_place_in_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Room is coming once b:1 is done, so nothing may slip in and take it."""
    card = Card(0.0, {"a:1": 3.0, "b:1": 22.0, "x:1": 10.0, "s:1": 1.0}, "a:1", "b:1")
    card.busy = {"b:1"}
    sched, ask = _broker(card, monkeypatch)
    sched.config.gpu.headroom_gb = 0.0
    ask("x:1")
    ask("s:1")
    for _ in range(3):  # one tick tries one model, so a second needs a second tick
        await sched._process_tick()
    assert card.unloaded == []
    assert card.sent == []


@pytest.mark.asyncio
async def test_a_model_that_waits_for_a_leased_one_does_not_hold_up_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent keeps b:1. Work for s:1, which fits beside it, waited for x:1 to time out."""
    card = Card(0.0, {"b:1": 18.0, "x:1": 14.0, "s:1": 1.0}, "b:1")
    sched, ask = _broker(card, monkeypatch)
    leased = {"b:1"}
    sched._reservation_check_fn = leased.__contains__
    ask("x:1")
    ask("s:1")
    for _ in range(3):
        await sched._process_tick()
    assert card.sent == ["s:1"]
    assert card.unloaded == []

    leased.clear()
    sched._no_room["x:1"] = sched._no_room["x:1"]._replace(passed_over_until=0.0)
    await sched._process_tick()
    assert "x:1" in card.sent


@pytest.mark.asyncio
async def test_a_lease_in_the_way_is_not_blamed_on_always_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader would take a flag out of the config, and the lease would still be there."""
    card = Card(0.0, {"b:1": 12.0, "embed:1": 5.0, "x:1": 12.0}, "b:1", "embed:1")
    sched, ask = _broker(card, monkeypatch)
    sched.config.models["embed:1"].always_allowed = True
    sched._reservation_check_fn = {"b:1"}.__contains__
    ask("x:1")
    await sched._process_tick()
    detail = sched.no_room_detail("x:1")
    assert detail is not None
    assert "always_allowed" not in detail


@pytest.mark.asyncio
async def test_a_budget_with_no_room_unloads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The card has 11 GB free; the 26 GB budget has 5 GB, and a:1 would add 3 GB."""
    card = Card(0.0, {"a:1": 3.0, "b:1": 18.0, "x:1": 9.0, "s:1": 1.0}, "a:1", "b:1")
    card.busy = {"b:1"}
    sched, ask = _broker(card, monkeypatch)
    ask("x:1")
    ask("s:1")
    for _ in range(3):
        await sched._process_tick()
    assert card.unloaded == []
    assert card.sent == [], "room is coming, so x:1 keeps its place"
    assert sched.stall_reason == "budget_full"
    assert "5.0 GB left" in sched.stall_detail

    card.busy = set()
    for _ in range(3):
        await sched._process_tick()
    assert card.unloaded == ["a:1", "b:1"]
    assert card.sent[0] == "x:1"


@pytest.mark.asyncio
async def test_a_model_the_budget_never_fits_does_not_hold_up_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The embedder always stays, so x:1 is 0.5 GB too big for what is left."""
    card = Card(0.0, {"embed:1": 1.0, "x:1": 25.5, "s:1": 1.0}, "embed:1")
    sched, ask = _broker(card, monkeypatch)
    sched.config.models["embed:1"].always_allowed = True
    ask("x:1")
    ask("s:1")
    for _ in range(3):
        await sched._process_tick()
    assert card.sent == ["s:1"]
    assert card.unloaded == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("other_gb", "size_gb", "pinned", "named"),
    [(10.0, 18.0, False, True), (10.0, 18.0, True, False), (24.0, 9.0, False, False)],
    ids=["it is in the way", "a client's keep_alive holds it too", "it would not be enough"],
)
async def test_always_allowed_is_named_only_when_going_without_it_makes_room(
    other_gb: float, size_gb: float, pinned: bool, named: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = Card(other_gb, {"embed:1": 5.0, "x:1": size_gb}, "embed:1")
    sched, ask = _broker(card, monkeypatch)
    sched.config.models["embed:1"].always_allowed = True
    sched.vram._pinned = {"embed:1"} if pinned else set()
    ask("x:1")
    await sched._process_tick()
    detail = sched.no_room_detail("x:1")
    assert detail is not None
    assert ("always_allowed keeps embed:1 loaded" in detail) is named


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("busy_gb", "size_gb", "named"), [(10.0, 14.0, False), (3.0, 22.0, True)],
    ids=["it only has to wait for the busy one", "the busy one leaves, and still no room"],
)
async def test_a_busy_model_does_not_hide_or_replace_what_is_in_the_way(
    busy_gb: float, size_gb: float, named: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = Card(0.0, {"a:1": busy_gb, "embed:1": 5.0, "x:1": size_gb}, "a:1", "embed:1")
    card.busy = {"a:1"}
    sched, ask = _broker(card, monkeypatch)
    sched.config.models["embed:1"].always_allowed = True
    ask("x:1")
    await sched._process_tick()
    detail = sched.no_room_detail("x:1")
    assert detail is not None
    assert ("always_allowed keeps embed:1 loaded" in detail) is named


@pytest.mark.asyncio
async def test_the_note_about_a_full_card_ends_with_the_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr("bastion.scheduler._note_clock", lambda: now[0])
    card = Card(24.0, {"x:1": 9.0})
    sched, ask = _broker(card, monkeypatch)
    ask("x:1")
    await sched._process_tick()
    assert sched.stall_reason == "card_full"

    card.other_gb = 0.0  # the other program left, but the swap brake holds x:1 back
    sched._brake.note_infeasible("x:1")
    now[0] += 11.0
    for _ in range(2):
        await sched._process_tick()
    assert card.sent == []
    assert sched.no_room_detail("x:1") is None
    assert sched.stall_reason != "card_full"


@pytest.mark.asyncio
async def test_a_booking_ends_the_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """The memory is booked, then the card is too hot to load on: that is the reason."""
    card = Card(24.0, {"x:1": 9.0})
    sched, ask = _broker(card, monkeypatch)
    ask("x:1")
    await sched._process_tick()
    assert sched.no_room_detail("x:1") is not None
    card.other_gb = 0.0
    sched._no_room["x:1"] = sched._no_room["x:1"]._replace(passed_over_until=0.0)
    sched._card_takes_a_load = AsyncMock(return_value=False)  # type: ignore[method-assign]
    await sched._process_tick()
    assert sched.no_room_detail("x:1") is None


@pytest.mark.asyncio
async def test_control_idle_models_are_unloaded_when_that_makes_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = Card(14.0, {"a:1": 6.0, "b:1": 7.0, "x:1": 8.0}, "a:1", "b:1")
    sched, ask = _broker(card, monkeypatch)
    ask("x:1")
    for _ in range(2):
        await sched._process_tick()
    assert card.unloaded == ["a:1"]
    assert card.sent == ["x:1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lag_readings", [0, 2, 6])
async def test_a_late_figure_does_not_cost_a_second_model(
    lag_readings: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """nvidia-smi shows the old figure for a while after the model has gone."""
    card = Card(0.0, {"a:1": 6.0, "b:1": 7.0, "c:1": 12.0, "x:1": 6.0}, "a:1", "b:1", "c:1")
    sched, ask = _broker(card, monkeypatch, lag_readings=lag_readings)
    ask("x:1")
    for _ in range(2):
        await sched._process_tick()
    assert card.unloaded == ["a:1"]
    assert card.sent == ["x:1"]


def test_a_missing_tag_does_not_hide_the_sibling_a_size_is_taken_from() -> None:
    """The queue holds 'qwen3.8:latest' for a client that asked for 'qwen3.8'."""
    config = BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0, estimate_from_disk_size=False),
        models={"qwen3.8:27b": ModelInfo(vram_gb=18.0)},
    )
    tracker = VRAMTracker(config)
    assert tracker.estimate_vram_gb("qwen3.8:latest") == 18.0
    assert tracker.estimate_vram_gb("qwen3.8") == 18.0
    assert tracker.estimate_vram_gb("other:latest") == config.gpu.default_vram_estimate_gb
    assert tracker.estimate_vram_gb("qwen3:latest") == config.gpu.default_vram_estimate_gb, (
        "qwen3 is another model, not a short name for qwen3.8"
    )


@pytest.mark.asyncio
async def test_a_queue_that_is_saved_to_disk_loads_models_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With persist_queue on, the scheduler holds a wrapper around the queue."""
    from bastion.persistence import DatabaseManager, PersistentQueue

    card = Card(0.0, {"a:1": 6.0, "x:1": 6.0}, "a:1")
    sched, _ask = _broker(card, monkeypatch)
    db = DatabaseManager(":memory:")
    await db.open()
    try:
        sched.queue = PersistentQueue(sched.queue, db)  # type: ignore[assignment]
        sched.queue.enqueue(make_request(model="x:1"))
        sched.queue.enqueue(make_request(model="a:1"))
        for _ in range(2):
            await sched._process_tick()
        assert sorted(card.sent) == ["a:1", "x:1"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_queue_timeout_says_there_was_no_room(monkeypatch: pytest.MonkeyPatch) -> None:
    card = Card(24.0, {"x:1": 9.0})
    sched, ask = _broker(card, monkeypatch)
    ask("x:1")
    await sched._process_tick()
    monkeypatch.setattr(server, "_scheduler", sched)
    assert "needs 11.0 GB with its margin" in (server._why_a_model_waits("x:1") or "")
    assert server._why_a_model_waits("X:1") == server._why_a_model_waits("x:1")
    assert server._why_a_model_waits("s:1") is None


@pytest.mark.asyncio
async def test_a_client_that_leaves_between_two_unloads_costs_no_further_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody waits for the swap any more, so it ends there and is not counted."""
    idle = {f"idle{n}:1": 4.0 for n in range(5)}
    card = Card(0.0, {**idle, "x:1": 13.0}, *idle)  # two of the five must go
    sched, _ = _broker(card, monkeypatch)
    request = make_request(model="x:1")
    sched.queue.enqueue(request)
    really_unload = sched.vram.unload_model

    async def unload(model: str) -> bool:
        sched.queue.cancel(request.id)  # what the proxy does when a client hangs up
        return await really_unload(model)

    sched.vram.unload_model = unload  # type: ignore[method-assign]
    await sched._process_tick()
    assert len(card.unloaded) == 1
    assert card.sent == []
    assert sched._total_swaps == 0
    assert sched._brake._last_load_t is None, "no load was issued, so none is waited for"
    assert sched.vram_manager is not None
    assert sched.vram_manager.reserved_bytes == 0


@pytest.mark.asyncio
async def test_a_client_that_leaves_after_the_last_unload_gets_no_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = Card(0.0, {"a:1": 20.0, "x:1": 13.0}, "a:1")
    sched, _ = _broker(card, monkeypatch)
    request = make_request(model="x:1")
    sched.queue.enqueue(request)
    before_a_load = sched._card_takes_a_load

    async def leaves(reservation: Any) -> bool:
        sched.queue.cancel(request.id)
        return await before_a_load(reservation)

    monkeypatch.setattr(sched, "_card_takes_a_load", leaves)
    await sched._process_tick()
    assert card.sent == []
    assert sched._total_swaps == 0
    assert sched._brake._last_load_t is None
    assert sched.vram_manager is not None
    assert sched.vram_manager.reserved_bytes == 0, "the booking is given back"
