"""Edges of the GPU gate that a review found open (ADR-014, 2026-12-22).

The review ran the gate against a card that is lost, comes back and is lost
again, and against an nvidia-smi that hangs. Each test here is one hole it found.
"""
# The fixtures are imported by name, and pytest hands them in as arguments.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import math
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

import bastion.health as health
import bastion.server as server
from bastion.gpu import nvidia, set_backend
from bastion.gpu.nvidia import NvidiaBackend
from bastion.models import GPUReading, GPUStatus
from bastion.watchdog import ProcessMonitor
from tests.conftest import make_request
from tests.test_gpu_unreadable import (  # noqa: F401
    FINE,
    GOOD,
    HOT,
    LOST,
    UNKNOWN,
    _ask,
    _config,
    _loaded,
    _lose_the_card,
    _proc,
    _scheduler,
    _spawn,
    broker,
    clock,
    no_wait,
    readings,
)

MISMATCH = b"Failed to initialize NVML: Driver/library version mismatch\n"


# ── 1. How long a resume lasts ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_good_reading_ends_the_resume_without_waiting_for_the_watchdog(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    """The watchdog looks every 10 s; the card can come back and go in between."""
    config, monitor = broker["config"], broker["monitor"]
    await _lose_the_card(clock, readings)
    await _ask(server.create_app, config, "POST", "/broker/resume")
    assert health.gpu_block_reason(config.gpu) is None, "the resume must open the gate"

    readings[:] = [FINE]
    await health.query_gpu_status()
    assert monitor.gpu_override_active is False
    await _lose_the_card(clock, readings)
    assert health.gpu_block_reason(config.gpu) is not None, "the second loss ran blind"


@pytest.mark.asyncio
async def test_the_watchdog_drains_again_when_the_card_came_back_and_went(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    monitor = broker["monitor"]
    drains = AsyncMock()
    monitor._on_unhealthy = drains
    monitor._status.consecutive_gpu_failures = 3
    await monitor._evaluate_health()
    assert drains.await_count == 1
    monitor.acknowledge_operator_resume()
    await health.query_gpu_status()  # a good reading the watchdog did not take
    monitor._status.consecutive_gpu_failures = 4
    await monitor._evaluate_health()
    assert drains.await_count == 2
    assert monitor.status.operator_override is False


@pytest.mark.asyncio
async def test_a_resume_covers_each_fault_only_while_that_fault_lasts() -> None:
    """Ollama and the card fail together; the card recovers first."""
    monitor = ProcessMonitor(failure_threshold=3)
    monitor._status.consecutive_ollama_failures = 3
    monitor._status.consecutive_gpu_failures = 3
    await monitor._evaluate_health()
    monitor.acknowledge_operator_resume()
    assert monitor.gpu_override_active is True

    monitor._status.consecutive_gpu_failures = 0
    await monitor._evaluate_health()
    assert monitor.gpu_override_active is False
    assert monitor.status.operator_override is True, "the Ollama part still stands"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "cause"),
    [(LOST, "Unknown Error"), (MISMATCH, "Driver/library version mismatch")],
)
async def test_an_early_resume_holds_for_either_kind_of_gpu_fault(text: bytes, cause: str) -> None:
    drains = AsyncMock()
    monitor = ProcessMonitor(failure_threshold=3, on_unhealthy=drains)
    set_backend(NvidiaBackend())
    try:
        with _spawn(*[_proc(b"", text, 18) for _ in range(5)]):
            await monitor._check_gpu()
            await monitor._evaluate_health()
            monitor.acknowledge_operator_resume(gpu_unreadable=cause)
            for _ in range(4):
                await monitor._check_gpu()
                await monitor._evaluate_health()
        drains.assert_not_awaited()
        assert monitor.gpu_override_active is True
    finally:
        set_backend(None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_resume_covers_the_fault_the_card_shows_now() -> None:
    """The last verdict said "gone"; the card now says "driver mismatch"."""
    drains = AsyncMock()
    monitor = ProcessMonitor(failure_threshold=1, on_unhealthy=drains)
    set_backend(NvidiaBackend())
    try:
        with _spawn(_proc(b"", LOST, 15), _proc(b"", MISMATCH, 18)):
            await monitor._check_gpu()
            await monitor._evaluate_health()
            assert drains.await_count == 1
            monitor.acknowledge_operator_resume(gpu_unreadable="Driver/library version mismatch")
            await monitor._check_gpu()
            await monitor._evaluate_health()
        assert drains.await_count == 1, "the watchdog undid the resume"
        assert monitor.gpu_override_active is True
    finally:
        set_backend(None)  # type: ignore[arg-type]


# ── 2. One request, not many, between the first and second failure ──────


@pytest.mark.asyncio
async def test_one_request_goes_through_between_two_failed_readings(
    clock: list[float], readings: list[GPUStatus], no_wait: None,
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b", "other:7b"))
    for model in ("resident:7b", "other:7b", "resident:7b"):
        sched.queue.enqueue(make_request(model=model))
    readings[:] = [UNKNOWN]
    for _ in range(9):  # nine ticks inside the first second
        await sched._process_tick()
        clock[0] += 0.1
    assert len(sent) == 1
    assert sched.stall_reason == "gpu_unknown"

    readings[:] = [FINE]
    await sched._process_tick()
    assert len(sent) == 3, "a good reading must let the rest go"
    sched.queue.enqueue(make_request(model="resident:7b"))
    readings[:] = [UNKNOWN]
    await sched._process_tick()
    assert len(sent) == 4, "a new run of failures gets its own one request"


@pytest.mark.asyncio
async def test_a_failure_noted_part_way_through_a_tick_stops_that_tick(
    clock: list[float], readings: list[GPUStatus], no_wait: None,
) -> None:
    """The snapshot loop can read the card between two requests of one tick."""
    models = ("resident:7b", "other:7b", "embed:latest")
    sched, _tracker, sent = _scheduler(_config(), _loaded(*models))
    for model in models:
        sched.queue.enqueue(make_request(model=model))
    send = sched._dispatch

    async def send_and_lose_the_card(request: Any, needs_swap: bool = True) -> None:
        await send(request, needs_swap)
        readings[:] = [UNKNOWN]
        await health.query_gpu_status()

    sched._dispatch = send_and_lose_the_card  # type: ignore[assignment]
    await sched._process_tick()
    assert len(sent) == 1
    for _ in range(3):
        await sched._process_tick()
        clock[0] += 0.1
    assert len(sent) == 2, "one before the failure, one forgiven after it"


@pytest.mark.asyncio
async def test_open_mode_is_not_held_to_one_request(
    clock: list[float], readings: list[GPUStatus], no_wait: None,
) -> None:
    sched, _tracker, sent = _scheduler(
        _config(hardware_gate_fail_mode="open"), _loaded("resident:7b"),
    )
    for _ in range(3):
        sched.queue.enqueue(make_request(model="resident:7b"))
    readings[:] = [UNKNOWN]
    for _ in range(3):
        await sched._process_tick()
    assert len(sent) == 3


# ── 3. A swap meets the lost card late ──────────────────────────────────


@pytest.mark.asyncio
async def test_a_card_lost_just_before_the_load_stops_it(
    clock: list[float], readings: list[GPUStatus], no_wait: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", AsyncMock(return_value=30.0))
    sched, _tracker, sent = _scheduler(_config(), [], with_ledger=True)
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [FINE, UNKNOWN]
    await sched._process_tick()
    assert sent == []
    assert sched.stall_reason == "gpu_unknown", "the last word must name the card"
    assert "Unknown Error" in sched.stall_detail
    assert sched.vram_manager is not None
    assert sched.vram_manager._reserved == 0


@pytest.mark.asyncio
async def test_a_swap_that_waited_behind_a_load_reads_the_card_again(
    clock: list[float], readings: list[GPUStatus], no_wait: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", AsyncMock(return_value=30.0))
    sched, _tracker, sent = _scheduler(_config(), [], with_ledger=True)
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [FINE]
    async with sched._load_serializer:  # a preload holds the card
        tick = asyncio.create_task(sched._process_tick())
        for _ in range(20):
            await asyncio.sleep(0)
        readings[:] = [UNKNOWN]
    await tick
    assert sent == []
    assert sched.stall_reason == "gpu_unknown"
    assert sched.vram_manager is not None
    assert sched.vram_manager._reserved == 0


@pytest.mark.asyncio
async def test_a_card_lost_while_a_model_is_unloaded_gets_no_load(
    clock: list[float], readings: list[GPUStatus], no_wait: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More models are loaded than allowed, so one goes first; the card goes with it."""
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", AsyncMock(return_value=30.0))
    config = _config()
    config.scheduler.ollama_max_loaded_models = 1
    loaded = _loaded("a:1", "b:1", "c:1")
    for model in loaded:
        model.vram_gb, model.size_bytes = 1.0, 1024 ** 3
    sched, tracker, sent = _scheduler(config, loaded, with_ledger=True)
    swaps = sched._total_swaps

    async def unload(_model: str) -> bool:
        readings[:] = [UNKNOWN]
        await health.query_gpu_status()  # as the wait for the freed memory does
        return True

    tracker.unload_model = AsyncMock(side_effect=unload)  # type: ignore[method-assign]
    sched._brake.abort_probe = MagicMock()  # type: ignore[method-assign]
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [FINE]
    await sched._process_tick()
    assert tracker.unload_model.await_count == 1
    assert sent == []
    assert sched.stall_reason == "gpu_unknown"
    assert sched.vram_manager is not None
    assert sched.vram_manager._reserved == 0
    assert sched._total_swaps == swaps, "a swap that did not happen must not count"
    sched._brake.abort_probe.assert_called_once()


@pytest.mark.asyncio
async def test_the_reading_taken_just_before_an_unload_can_stop_it(
    clock: list[float], readings: list[GPUStatus], no_wait: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    sched, tracker, _sent = _scheduler(_config(), _loaded("resident:7b"), with_ledger=True)
    readings[:] = [UNKNOWN]
    assert await sched._unload_model("resident:7b") is False
    tracker.unload_model.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_blink_of_the_card_does_not_let_one_model_too_many_in(
    clock: list[float], readings: list[GPUStatus], no_wait: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another loop notes a failed reading; the card answers again right after it."""
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", AsyncMock(return_value=30.0))
    config = _config()
    config.scheduler.ollama_max_loaded_models = 1
    loaded = _loaded("a:1", "b:1")
    for model in loaded:
        model.vram_gb, model.size_bytes = 1.0, 1024 ** 3
    sched, tracker, sent = _scheduler(config, loaded, with_ledger=True)
    acquire = sched._brake.acquire

    def acquire_while_the_card_blinks(model: str) -> Any:
        health.note_gpu_reading(UNKNOWN)
        return acquire(model)

    sched._brake.acquire = acquire_while_the_card_blinks  # type: ignore[method-assign]
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [FINE]
    await sched._process_tick()
    tracker.unload_model.assert_not_called()  # type: ignore[attr-defined]
    assert sent == [], "loaded beside the models it should have replaced"
    assert sched.vram_manager is not None
    assert sched.vram_manager._reserved == 0

    sched._brake.acquire = acquire  # type: ignore[method-assign]
    await sched._process_tick()
    assert tracker.unload_model.await_count == 1  # type: ignore[attr-defined]
    assert [r.model for r in sent] == ["wanted:7b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["closed_on_swap", "open"])
async def test_a_card_lost_after_the_booking_failed_unloads_nothing(
    mode: str, clock: list[float], readings: list[GPUStatus], no_wait: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    sched, tracker, _sent = _scheduler(
        _config(hardware_gate_fail_mode=mode), _loaded("resident:7b", "other:7b"),
    )
    readings[:] = [UNKNOWN]
    candidate = make_request(model="wanted:7b")
    sched.queue.enqueue(candidate)
    await sched._evict_for_model(candidate)
    if mode == "open":
        assert tracker.unload_model.await_count > 0  # type: ignore[attr-defined]
        return
    tracker.unload_model.assert_not_called()  # type: ignore[attr-defined]
    assert sched.stall_reason == "gpu_unknown"
    assert "Unknown Error" in sched.stall_detail


@pytest.mark.asyncio
async def test_a_card_lost_part_way_stops_the_unloading(
    clock: list[float], readings: list[GPUStatus], no_wait: None,
) -> None:
    sched, tracker, _sent = _scheduler(_config(), _loaded("a:7b", "b:7b", "c:7b"))
    tracker.can_load_model = AsyncMock(  # type: ignore[method-assign]
        return_value=(False, f"{health.GPU_UNREADABLE_PREFIX}: Unknown Error"),
    )
    candidate = make_request(model="wanted:7b")
    sched.queue.enqueue(candidate)
    assert await sched._evict_for_model(candidate) is False
    assert tracker.unload_model.await_count == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_open_mode_still_swaps_on_an_unreadable_card(
    clock: list[float], readings: list[GPUStatus], no_wait: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    sched, _tracker, sent = _scheduler(
        _config(hardware_gate_fail_mode="open"), [], with_ledger=True,
    )
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [UNKNOWN]
    await sched._process_tick()
    assert [r.model for r in sent] == ["wanted:7b"]


@pytest.mark.asyncio
async def test_a_host_without_a_free_memory_figure_unloads_nothing_for_it(
    clock: list[float], readings: list[GPUStatus], no_wait: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first misses hold the swap back. Unloading a model cannot cure a miss."""
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None))
    sched, tracker, sent = _scheduler(_config(), _loaded("resident:7b"), with_ledger=True)
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [GPUStatus()]
    for _ in range(3):
        await sched._process_tick()
    tracker.unload_model.assert_not_called()  # type: ignore[attr-defined]
    assert [r.model for r in sent] == ["wanted:7b"]


@pytest.mark.asyncio
async def test_a_card_stall_ends_with_the_work_it_held_back(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    sched, _tracker, _sent = _scheduler(_config(), _loaded("resident:7b"))
    sched.queue.enqueue(make_request(model="resident:7b"))
    readings[:] = [HOT]
    await sched._process_tick()
    assert sched.stall_reason == "gpu_unsafe"
    assert sched.queue.dequeue_for_model("resident:7b") is not None
    await sched._process_tick()
    assert sched.stall_reason == ""


# ── 4. A hung nvidia-smi ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_process_that_cannot_be_killed_is_not_joined_by_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nvidia, "_KILL_WAIT_SECONDS", 0.01)
    stuck = _proc()
    stuck.returncode = None
    stuck.communicate = AsyncMock(side_effect=TimeoutError())
    stuck.wait = AsyncMock(side_effect=TimeoutError())
    backend = NvidiaBackend()
    spawn = AsyncMock(side_effect=[stuck, _proc(GOOD)])
    with patch("asyncio.create_subprocess_exec", spawn):
        for _ in range(3):
            status = await backend.query_status(1)
            assert status.reading is GPUReading.UNKNOWN
            assert "hung" in (status.reading_error or "")
        assert await backend.query_throttle_reasons() == []
        assert await backend.query_pcie_throughput() == (None, None)
        assert await backend.query_processes() == []
        assert await backend.query_process_utilization() == []
        assert spawn.await_count == 1, "each reading left another stuck process behind"

        stuck.returncode = -9  # the kernel let go of it
        assert (await backend.query_status(1)).reading is GPUReading.OK


@pytest.mark.asyncio
async def test_a_stuck_side_query_does_not_hide_a_card_that_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the process list hangs. The card still tells its temperature."""
    monkeypatch.setattr(nvidia, "_KILL_WAIT_SECONDS", 0.01)
    stuck = _proc()
    stuck.returncode = None
    stuck.communicate = AsyncMock(side_effect=TimeoutError())
    stuck.wait = AsyncMock(side_effect=TimeoutError())
    backend = NvidiaBackend()
    spawn = AsyncMock(side_effect=[stuck, _proc(GOOD), _proc(GOOD)])
    with patch("asyncio.create_subprocess_exec", spawn):
        assert await backend.query_processes() == []
        assert (await backend.query_status(1)).reading is GPUReading.OK
        assert await backend.query_process_utilization() == []
        assert spawn.await_count == 2, "a second side query would hang as well"
        assert (await backend.query_status(1)).reading is GPUReading.OK


@pytest.mark.asyncio
async def test_the_watchdogs_own_failed_check_counts_for_the_gate(clock: list[float]) -> None:
    monitor = ProcessMonitor()
    config = _config()
    set_backend(NvidiaBackend())
    try:
        with _spawn(_proc(b"", LOST, 15), _proc(b"", LOST, 15), _proc(GOOD)):
            await monitor._check_gpu()
            clock[0] += 2.0
            await monitor._check_gpu()
            assert health.gpu_block_reason(config.gpu) is not None
            await monitor._check_gpu()
            assert health.gpu_block_reason(config.gpu) is None
    finally:
        set_backend(None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_snapshot_with_no_reading_skips_the_slow_card_queries(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They would hang one after the other and hold up the second reading."""
    import bastion.gpu as gpu

    backend = gpu.get_backend()
    asked: list[str] = []

    def _note(name: str, answer: Any) -> Any:
        async def call(*_a: Any, **_k: Any) -> Any:
            asked.append(name)
            return answer
        return call

    monkeypatch.setattr(backend, "query_throttle_reasons", _note("throttle", []))
    monkeypatch.setattr(backend, "query_pcie_throughput", _note("pcie", (None, None)))
    monkeypatch.setattr(backend, "query_xid_errors", _note("xid", []))
    processes = AsyncMock(return_value=None)
    monkeypatch.setattr(server, "_collect_process_snapshot", processes)

    readings[:] = [UNKNOWN]
    await server._collect_machine_snapshot(0)
    assert asked == ["xid"], "the kernel log is not the card, and it matters most now"
    processes.assert_awaited_once()
    assert processes.await_args.kwargs["slow_tick"] is False

    readings[:] = [FINE]
    asked.clear()
    await server._collect_machine_snapshot(0)
    assert set(asked) == {"throttle", "pcie", "xid"}


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
@pytest.mark.parametrize("path", ["/broker/status", "/broker/health"])
async def test_the_status_pages_do_not_wait_for_a_hung_card(
    path: str, factory: Any, broker: dict[str, Any], clock: list[float],
    readings: list[GPUStatus], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dashboard gives up after 5 s, which a hung nvidia-smi needs in full."""
    import bastion.gpu as gpu

    await _lose_the_card(clock, readings)
    asked = AsyncMock(return_value=FINE)
    monkeypatch.setattr(gpu.get_backend(), "query_status", asked)
    body = (await _ask(factory, broker["config"], "GET", path)).json()
    assert body["gpu_state"] == "unknown"
    assert "Unknown Error" in str(body)
    asked.assert_not_awaited()

    clock[0] += 60.0  # nobody has read the card for a minute: ask it
    body = (await _ask(factory, broker["config"], "GET", path)).json()
    assert body["gpu_state"] == "ok"


# ── 5. What the snapshot and the health page report ─────────────────────


@pytest.mark.asyncio
async def test_an_idle_broker_blanks_the_gauges_of_a_lost_card(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shown: list[float] = []
    monkeypatch.setattr(health, "update_gpu_temperature", shown.append)
    readings[:] = [UNKNOWN]
    await server._collect_machine_snapshot(1)
    assert len(shown) == 1 and math.isnan(shown[0])


@pytest.mark.asyncio
async def test_a_crashed_query_is_not_a_host_without_a_card(
    broker: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "query_gpu_status", AsyncMock(side_effect=RuntimeError("boom")))
    snapshot = await server._collect_machine_snapshot(1)
    assert snapshot.gpu is not None
    assert snapshot.gpu.reading is GPUReading.UNKNOWN


@pytest.mark.asyncio
async def test_health_names_the_cause_while_running_blind(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    config = broker["config"]
    await _lose_the_card(clock, readings)
    await _ask(server.create_app, config, "POST", "/broker/resume")
    body = (await _ask(server.create_app, config, "GET", "/broker/health")).json()
    assert "Unknown Error" in body["reason"]
    assert "operator" in body["reason"]


@pytest.mark.asyncio
async def test_every_reading_shares_the_configured_time_limit(
    broker: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bastion.gpu as gpu

    config = _config(nvidia_smi_timeout_seconds=15)
    server.wire_gpu_gate(config)
    asked = AsyncMock(return_value=FINE)
    monkeypatch.setattr(gpu.get_backend(), "query_status", asked)
    await health.get_vram_free_gb()
    asked.assert_awaited_once_with(15)


@pytest.mark.asyncio
async def test_a_preload_that_loses_the_card_at_the_reservation_names_it(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    tracker = broker["scheduler"].vram

    async def fits(_model: str) -> tuple[bool, str]:
        readings[:] = [UNKNOWN]
        return True, "OK"

    monkeypatch.setattr(tracker, "can_load_model", fits)
    resp = await _ask(
        server.create_app, broker["config"], "POST", "/broker/preload",
        json={"model": "wanted:7b"},
    )
    assert resp.status_code == 503
    assert resp.json()["reason_code"] == "gpu_unreadable"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/responses"])
async def test_a_v1_refusal_has_the_openai_error_shape(
    path: str, broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    await _lose_the_card(clock, readings)
    resp = await _ask(server.create_app, broker["config"], "POST", path, json={"model": "x"})
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "gpu_unreadable"


# ── 6. The real start-up connects the gate ──────────────────────────────


def test_a_broker_started_for_real_has_its_gate_connected(
    clock: list[float], readings: list[GPUStatus], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path))
    config = _config()
    app = server.create_app(config)
    with TestClient(app, base_url="http://127.0.0.1:11434") as client:
        health.note_gpu_reading(UNKNOWN)
        clock[0] += 2.0
        health.note_gpu_reading(UNKNOWN)
        readings[:] = [UNKNOWN]
        refused = client.post("/v1/messages", json={"model": "x"})
        assert refused.status_code == 503
        assert "Unknown Error" in refused.text
        assert client.post("/broker/resume").status_code == 200
        assert health.blind_override_active() is True


# ── 7. What the queue page says ─────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
async def test_the_queue_page_has_the_words_and_the_real_pause(
    factory: Any, broker: dict[str, Any],
) -> None:
    sched = broker["scheduler"]
    sched._set_stall("gpu_unknown", "The GPU can't be read: Unknown Error")
    sched._get_swap_cooldown = lambda: 30.0
    sched._last_swap_time = time.monotonic()
    body = (await _ask(factory, broker["config"], "GET", "/broker/queue")).json()
    assert body["stall_reason"] == "gpu_unknown"
    assert "Unknown Error" in body["stall_detail"]
    assert body["cooldown_remaining"] > 25
