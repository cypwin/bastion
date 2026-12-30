"""A graphics card that can't be read is "unknown", never "safe" (ADR-014).

nvidia-smi used to fail into an all-empty status, which exceeds no limit, so
every check answered "safe" and the scheduler kept sending work to a card that
had dropped off the bus. The rule since: two failed readings in a
row, about a second apart, pause all new work; a host with no GPU tooling keeps
its old behaviour; an operator resume overrides the pause.

The main case is the text the September 2026 log holds. It does not record the
exit code or the stream, so the tests cover both.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import bastion.health as health
import bastion.server as server
from bastion.gpu import nvidia, set_backend
from bastion.gpu.nvidia import NvidiaBackend, ProbeOutcome
from bastion.gpu.stub import StubBackend
from bastion.models import (
    AuthConfig,
    BrokerConfig,
    GPUConfig,
    GPUReading,
    GPUStatus,
    LoadedModel,
    ModelInfo,
    SchedulerConfig,
    SwapBrakeConfig,
)
from bastion.proxy import OllamaProxy
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMManager, VRAMTracker
from bastion.watchdog import GPUState, ProcessMonitor
from tests.conftest import make_request

GB = 1024 ** 3
LOST = b"Unable to determine the device handle for GPU0: 0000:01:00.0: Unknown Error\n"
GOOD = b"55, 8192, 24576, 32768, 185.50, 87, 45, 2520, 2505, 10501, 72, 98, 4, 4, 16, 16\n"


def _proc(stdout: bytes = b"", stderr: bytes = b"", rc: int = 0) -> AsyncMock:
    proc = AsyncMock()
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = rc
    proc.kill = MagicMock()
    return proc


def _hung() -> AsyncMock:
    proc = _proc()
    proc.communicate = AsyncMock(side_effect=TimeoutError())
    proc.wait = AsyncMock()
    return proc


def _spawn(*procs: Any) -> Any:
    return patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=list(procs)))


UNKNOWN = GPUStatus(reading=GPUReading.UNKNOWN, reading_error="Unknown Error")
FINE = GPUStatus(
    reading=GPUReading.OK, temperature_c=50, power_draw_watts=100.0,
    vram_used_mb=2000, vram_free_mb=30000, vram_total_mb=32000,
)
HOT = FINE.model_copy(update={"temperature_c": 95})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(health, "_monotonic", lambda: now[0])
    return now


@pytest.fixture
def readings(monkeypatch: pytest.MonkeyPatch) -> list[GPUStatus]:
    """What the backend answers next; the last entry repeats."""
    queue: list[GPUStatus] = [FINE]
    backend = StubBackend()

    async def query_status(timeout_seconds: int = 5) -> GPUStatus:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    backend.query_status = query_status  # type: ignore[method-assign]
    import bastion.gpu as gpu

    monkeypatch.setattr(gpu, "_backend", backend)
    return queue


# ── 1. Telling a failed reading from an empty one ───────────────────────

_UNREADABLE = {
    "lost, error code": lambda: _proc(b"", LOST, 15),
    "lost, on stdout with an error code": lambda: _proc(LOST, b"", 15),
    "lost, on stdout with exit code 0": lambda: _proc(LOST, b"", 0),
    "error text in every field": lambda: _proc(b", ".join([b"[Unknown Error]"] * 16) + b"\n"),
    "error text in one safety field": lambda: _proc(GOOD.replace(b"55,", b"[GPU is lost],", 1)),
    "ERR! for the temperature": lambda: _proc(GOOD.replace(b"55,", b"ERR!,", 1)),
    "not a number": lambda: _proc(GOOD.replace(b"55,", b"nan,", 1)),
    "no output": lambda: _proc(b"\n", b"", 0),
    "no output, error code": lambda: _proc(b"", b"", 9),
    "driver mismatch": lambda: _proc(
        b"", b"Failed to initialize NVML: Driver/library version mismatch\n", 18),
    "hang": _hung,
    "vanished": lambda: FileNotFoundError("nvidia-smi"),
    "cannot start": lambda: PermissionError("nvidia-smi"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_UNREADABLE))
async def test_a_failed_query_reads_as_unknown_with_a_cause(name: str) -> None:
    with _spawn(_UNREADABLE[name]()):
        status = await NvidiaBackend().query_status(1)
    assert status.reading is GPUReading.UNKNOWN
    assert status.reading_error
    assert status.is_safe(GPUConfig()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_UNREADABLE))
async def test_the_watchdog_probe_judges_the_same_output_the_same_way(name: str) -> None:
    with _spawn(_UNREADABLE[name]()):
        probe = await NvidiaBackend().check_gpu_responsive(1)
    assert probe.outcome is not ProbeOutcome.RESPONSIVE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "line",
    [
        GOOD,
        GOOD.replace(b"185.50", b"[N/A]"),
        GOOD.replace(b"185.50", b"[Not Supported]"),
        GOOD.replace(b"72, 98", b"[Unknown Error], [N/A]"),  # fan and memory temp only
    ],
)
async def test_control_a_usable_answer_is_ok(line: bytes) -> None:
    with _spawn(_proc(line)):
        status = await NvidiaBackend().query_status(1)
    assert status.reading is GPUReading.OK
    assert status.reading_error is None
    assert status.temperature_c == 55
    assert status.is_safe(GPUConfig()) is True


@pytest.mark.asyncio
async def test_a_card_that_reports_none_of_the_safety_fields_is_unmonitored() -> None:
    with _spawn(_proc(b", ".join([b"[N/A]"] * 16) + b"\n")):
        status = await NvidiaBackend().query_status(1)
    assert status.reading is GPUReading.UNMONITORED


@pytest.mark.asyncio
async def test_no_tooling_is_unmonitored_and_reads_as_before() -> None:
    status = await StubBackend().query_status()
    assert status.reading is GPUReading.UNMONITORED
    assert status.is_safe(GPUConfig()) is True


@pytest.mark.asyncio
async def test_an_old_driver_that_rejects_a_field_is_asked_for_the_safety_fields_only() -> None:
    rejected = _proc(b'Field "pcie.link.gen.max" is not a valid field to query.\n', b"", 2)
    core = b"55, 8192, 24576, 32768, 185.50\n"
    backend = NvidiaBackend()
    with _spawn(rejected, _proc(core), _proc(core)) as spawn:
        first = await backend.query_status(1)
        second = await backend.query_status(1)
    assert first.reading is second.reading is GPUReading.OK
    assert first.temperature_c == 55
    assert spawn.await_count == 3, "the rejected form must not be tried again every time"
    assert "pcie" not in str(spawn.await_args_list[-1])


class _Driver:
    """An nvidia-smi that answers for the columns it is asked for, in that order."""

    CARD: ClassVar[dict[str, bytes]] = {
        "temperature.gpu": b"55", "memory.used": b"8192", "memory.free": b"24576",
        "memory.total": b"32768", "power.draw": b"185.50", "utilization.gpu": b"87",
        "utilization.memory": b"45", "clocks.sm": b"2520", "clocks.gr": b"2505",
        "clocks.mem": b"10501", "fan.speed": b"72", "temperature.memory": b"98",
        "pcie.link.gen.current": b"4", "pcie.link.gen.max": b"5",
        "pcie.link.width.current": b"8", "pcie.link.width.max": b"16", "power.limit": b"575.00",
    }

    def __init__(self, *unknown: str) -> None:
        self.unknown = unknown
        self.asked: list[tuple[str, ...]] = []

    async def __call__(self, *args: Any, **_kwargs: Any) -> AsyncMock:
        columns = tuple(str(args[1]).removeprefix("--query-gpu=").split(","))
        self.asked.append(columns)
        for column in columns:
            if column in self.unknown:
                text = f'Field "{column}" is not a valid field to query.\n'
                return _proc(text.encode(), b"", 2)
        return _proc(b", ".join(self.CARD[column] for column in columns) + b"\n")


@pytest.mark.asyncio
async def test_every_column_lands_in_its_own_field() -> None:
    driver = _Driver()
    with patch("bastion.gpu.nvidia.asyncio.create_subprocess_exec", driver):
        status = await NvidiaBackend().query_status(1)
    assert (
        status.temperature_c, status.vram_used_mb, status.vram_free_mb, status.vram_total_mb,
        status.power_draw_watts, status.compute_utilization_pct,
        status.memory_bandwidth_utilization_pct, status.sm_clock_mhz, status.gr_clock_mhz,
        status.mem_clock_mhz, status.fan_speed_pct, status.memory_junction_temp_c,
        status.pcie_link_gen_current, status.pcie_link_gen_max,
        status.pcie_link_width_current, status.pcie_link_width_max, status.power_limit_watts,
    ) == (55, 8192, 24576, 32768, 185.5, 87, 45, 2520, 2505, 10501, 72, 98, 4, 5, 8, 16, 575.0)
    assert len(driver.asked) == 1


@pytest.mark.asyncio
async def test_an_old_driver_still_says_what_the_card_may_draw() -> None:
    """The broker may have started blind and be waiting for that figure."""
    driver = _Driver("pcie.link.gen.max")
    backend = NvidiaBackend()
    with patch("bastion.gpu.nvidia.asyncio.create_subprocess_exec", driver):
        first = await backend.query_status(1)
        second = await backend.query_status(1)
    assert first == second
    assert first.reading is GPUReading.OK
    assert (first.temperature_c, first.vram_total_mb, first.power_limit_watts) == (55, 32768, 575.0)
    assert first.compute_utilization_pct is None
    assert len(driver.asked) == 3, "the rejected question is asked once"


@pytest.mark.asyncio
async def test_a_driver_that_does_not_know_the_limit_still_gives_the_safety_fields() -> None:
    driver = _Driver("power.limit")
    backend = NvidiaBackend()
    with patch("bastion.gpu.nvidia.asyncio.create_subprocess_exec", driver):
        first = await backend.query_status(1)
        second = await backend.query_status(1)
    assert first == second
    assert first.reading is GPUReading.OK
    assert (first.vram_total_mb, first.power_draw_watts, first.power_limit_watts) == (
        32768, 185.5, None,
    )
    assert driver.asked[-1] == driver.asked[-2] == (
        "temperature.gpu", "memory.used", "memory.free", "memory.total", "power.draw",
    )


@pytest.mark.asyncio
async def test_two_readings_at_once_both_get_past_a_rejected_column() -> None:
    driver = _Driver("pcie.link.gen.max")
    backend = NvidiaBackend()
    with patch("bastion.gpu.nvidia.asyncio.create_subprocess_exec", driver):
        both = await asyncio.gather(backend.query_status(1), backend.query_status(1))
    assert [s.reading for s in both] == [GPUReading.OK] * 2
    assert [s.power_limit_watts for s in both] == [575.0] * 2


@pytest.mark.asyncio
async def test_a_driver_that_rejects_every_question_is_a_failed_reading() -> None:
    driver = _Driver("temperature.gpu")
    with patch("bastion.gpu.nvidia.asyncio.create_subprocess_exec", driver):
        status = await NvidiaBackend().query_status(1)
    assert status.reading is GPUReading.UNKNOWN
    assert len(driver.asked) == 3


@pytest.mark.asyncio
async def test_a_hang_that_cannot_be_killed_still_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never() -> int:
        await asyncio.Event().wait()
        return -9

    monkeypatch.setattr(nvidia, "_KILL_WAIT_SECONDS", 0.05)
    backend = NvidiaBackend()
    calls = [
        backend.query_status, backend.query_processes, backend.query_process_utilization,
        backend.query_throttle_reasons, backend.query_pcie_throughput, backend.query_xid_errors,
    ]
    for call in calls:
        proc = _hung()
        proc.wait = never
        with _spawn(proc):
            await asyncio.wait_for(call(1), 1.0)


# ── 2. The one gate: two failures, a second apart ───────────────────────


@pytest.mark.asyncio
async def test_one_failed_reading_is_forgiven_and_two_a_second_apart_pause(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    cfg = GPUConfig()
    readings[:] = [UNKNOWN]
    safe, reason, status = await health.check_gpu_safe_status(cfg)
    assert safe is True
    assert "can't be read" in reason
    assert status.reading is GPUReading.UNKNOWN
    assert health.gpu_block_reason(cfg) is None

    for _ in range(5):  # a fast loop inside the second does not count as a second failure
        clock[0] += 0.1
        assert (await health.check_gpu_safe_status(cfg))[0] is True

    clock[0] += 0.6
    safe, reason, _ = await health.check_gpu_safe_status(cfg)
    assert safe is False
    assert "Unknown Error" in reason
    assert "Unknown Error" in (health.gpu_block_reason(cfg) or "")


@pytest.mark.asyncio
async def test_a_good_reading_in_between_starts_the_count_again(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    cfg = GPUConfig()
    readings[:] = [UNKNOWN, FINE, UNKNOWN]
    for expected in (True, True, True):
        assert (await health.check_gpu_safe_status(cfg))[0] is expected
        clock[0] += 5
    assert (await health.check_gpu_safe_status(cfg))[0] is False


@pytest.mark.asyncio
async def test_the_pause_ends_with_the_first_good_reading(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    cfg = GPUConfig()
    readings[:] = [UNKNOWN]
    await health.check_gpu_safe_status(cfg)
    clock[0] += 2
    assert (await health.check_gpu_safe_status(cfg))[0] is False
    readings[:] = [FINE]
    assert await health.check_gpu_safe(cfg) == (True, "OK")
    assert health.gpu_block_reason(cfg) is None


@pytest.mark.asyncio
async def test_a_model_load_is_refused_on_the_first_failed_reading(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    readings[:] = [UNKNOWN]
    safe, reason, _ = await health.check_gpu_safe_status(GPUConfig(), for_load=True)
    assert safe is False
    assert reason.startswith(health.GPU_UNREADABLE_PREFIX)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["operator", "open"])
async def test_an_override_runs_blind_but_still_says_so(
    how: str, clock: list[float], readings: list[GPUStatus],
) -> None:
    cfg = GPUConfig(hardware_gate_fail_mode="open" if how == "open" else "closed_on_swap")
    if how == "operator":
        health.set_blind_override(lambda: True)
    readings[:] = [UNKNOWN]
    await health.check_gpu_safe_status(cfg)
    clock[0] += 5
    for for_load in (False, True):
        safe, reason, status = await health.check_gpu_safe_status(cfg, for_load=for_load)
        assert safe is True
        assert reason != "OK"
        assert status.is_safe(cfg) is None
    assert health.gpu_block_reason(cfg) is None


@pytest.mark.asyncio
async def test_an_override_does_not_let_a_hot_card_through(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    health.set_blind_override(lambda: True)
    readings[:] = [HOT]
    assert (await health.check_gpu_safe_status(GPUConfig()))[0] is False


@pytest.mark.asyncio
async def test_no_tooling_never_pauses(clock: list[float], readings: list[GPUStatus]) -> None:
    readings[:] = [GPUStatus()]
    for _ in range(3):
        assert await health.check_gpu_safe(GPUConfig()) == (True, "OK")
        clock[0] += 10
    assert health.gpu_block_reason(GPUConfig()) is None


@pytest.mark.asyncio
async def test_the_gauges_go_blank_instead_of_stale(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    readings[:] = [UNKNOWN]
    with (
        patch("bastion.health.update_gpu_temperature") as temperature,
        patch("bastion.health.update_gpu_power_watts") as power,
    ):
        await health.check_gpu_safe_status(GPUConfig())
    assert math.isnan(temperature.call_args.args[0])
    assert math.isnan(power.call_args.args[0])


@pytest.mark.asyncio
async def test_the_configured_time_limit_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tick and the watchdog must wait equally long, or they can disagree for good."""
    query = AsyncMock(return_value=FINE)
    monkeypatch.setattr(health, "query_gpu_status", query)
    await health.check_gpu_safe_status(GPUConfig(nvidia_smi_timeout_seconds=15))
    assert query.await_args.args == (15,)


# ── 3. The scheduler ────────────────────────────────────────────────────


def _config(**gpu: Any) -> BrokerConfig:
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=4.0, max_temperature_c=82, **gpu),
        scheduler=SchedulerConfig(
            cooldown_seconds=0.0, max_queue_size=32, gpu_unsafe_backoff_seconds=0.0,
            swap_brake=SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=1_000_000.0),
        ),
        models={
            "resident:7b": ModelInfo(vram_gb=8.0),
            "other:7b": ModelInfo(vram_gb=8.0),
            "wanted:7b": ModelInfo(vram_gb=8.0),
            "embed": ModelInfo(vram_gb=1.0, always_allowed=True),
        },
    )


def _loaded(*names: str) -> list[LoadedModel]:
    return [LoadedModel(name=n, size_bytes=8 * GB, vram_gb=8.0, details={}) for n in names]


def _scheduler(
    config: BrokerConfig, loaded: list[LoadedModel], with_ledger: bool = False,
) -> tuple[Scheduler, VRAMTracker, list[Any]]:
    tracker = VRAMTracker(config)
    tracker.get_loaded_models = AsyncMock(return_value=loaded)  # type: ignore[method-assign]
    tracker.unload_model = AsyncMock(return_value=True)  # type: ignore[method-assign]
    sent: list[Any] = []

    async def dispatch(request: Any, needs_swap: bool = True) -> None:
        sent.append(request)

    manager = VRAMManager.for_config(tracker) if with_ledger else None
    if manager is not None:
        manager.wait_for_vram_convergence = AsyncMock()  # type: ignore[method-assign]
    sched = Scheduler(
        config, AffinityQueue(config.scheduler), tracker, dispatch, vram_manager=manager,
    )
    return sched, tracker, sent


@pytest.fixture
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bastion.scheduler._GPU_UNKNOWN_RETRY_SECONDS", 0.0)


@pytest.mark.asyncio
async def test_the_scheduler_stops_sending_work_and_names_the_cause(
    clock: list[float], readings: list[GPUStatus], no_wait: None,
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    for _ in range(4):
        sched.queue.enqueue(make_request(model="resident:7b"))
    readings[:] = [UNKNOWN]
    await sched._process_tick()
    after_one_failure = len(sent)
    clock[0] += 1.5
    for _ in range(3):
        await sched._process_tick()
        clock[0] += 1.0
    assert len(sent) == after_one_failure, "work was sent after the second failed reading"
    assert sched.stall_reason == "gpu_unknown"
    assert "Unknown Error" in sched.stall_detail

    readings[:] = [FINE]
    await sched._process_tick()
    assert len(sent) > after_one_failure
    assert sched.stall_reason == ""


@pytest.mark.asyncio
async def test_a_hot_card_names_its_cause_too(
    clock: list[float], readings: list[GPUStatus],
) -> None:
    sched, _tracker, sent = _scheduler(_config(), _loaded("resident:7b"))
    sched.queue.enqueue(make_request(model="resident:7b"))
    readings[:] = [HOT]
    await sched._process_tick()
    assert sent == []
    assert sched.stall_reason == "gpu_unsafe"
    assert "95" in sched.stall_detail


@pytest.mark.asyncio
@pytest.mark.parametrize("with_ledger", [True, False])
async def test_a_card_lost_during_a_swap_unloads_nothing(
    with_ledger: bool, clock: list[float], readings: list[GPUStatus], no_wait: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tick reads a good card, then every later reading fails.

    Freeing memory cannot cure a missing reading, so the resident models stay.
    """
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    sched, tracker, sent = _scheduler(
        _config(), _loaded("resident:7b", "other:7b"), with_ledger=with_ledger,
    )
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [FINE, UNKNOWN]
    for _ in range(5):  # five fast ticks: more than hardware_gate_miss_degrade_after
        await sched._process_tick()
        clock[0] += 0.1
    assert sent == []
    tracker.unload_model.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_swap_goes_ahead_blind_once_an_operator_resumed(
    clock: list[float], readings: list[GPUStatus], no_wait: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bastion.vram.get_vram_free_gb", health.get_vram_free_gb)
    health.set_blind_override(lambda: True)
    sched, _tracker, sent = _scheduler(_config(), [], with_ledger=True)
    sched.queue.enqueue(make_request(model="wanted:7b"))
    readings[:] = [UNKNOWN]
    await sched._process_tick()
    assert [r.model for r in sent] == ["wanted:7b"], "a resume must win at once"
    assert sched.vram_manager is not None
    assert sched.vram_manager.hardware_gate_blind is True, "and the brake must know it is blind"


# ── 4. Loads outside the scheduler ──────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["wanted:7b", "embed"])
async def test_no_load_is_admitted_on_an_unreadable_card(
    model: str, clock: list[float], readings: list[GPUStatus],
) -> None:
    tracker = VRAMTracker(_config())
    tracker.get_loaded_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    readings[:] = [UNKNOWN]
    can_load, reason = await tracker.can_load_model(model)
    assert can_load is False
    assert reason.startswith(health.GPU_UNREADABLE_PREFIX)
    readings[:] = [FINE]
    assert (await tracker.can_load_model(model))[0] is True


# ── 5. What the broker's own pages say ──────────────────────────────────


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Module state for create_app without running its lifespan."""
    config = _config()
    config.auth = AuthConfig()
    sched, tracker, sent = _scheduler(config, _loaded("resident:7b"), with_ledger=True)
    sched._running = True
    monitor = ProcessMonitor()
    monkeypatch.setattr(server, "_config", config)
    monkeypatch.setattr(server, "_scheduler", sched)
    monkeypatch.setattr(server, "_queue", sched.queue)
    monkeypatch.setattr(server, "_vram_tracker", tracker)
    monkeypatch.setattr(server, "_vram_manager", sched.vram_manager)
    monkeypatch.setattr(server, "_process_monitor", monitor)
    monkeypatch.setattr(server, "_a2a_handler", None)
    monkeypatch.setattr(server, "_thrashing_detector", None)
    proxy = OllamaProxy(config)
    monkeypatch.setattr(server, "_proxy", proxy)
    server.wire_gpu_gate(config)
    yield {"config": config, "scheduler": sched, "monitor": monitor, "proxy": proxy, "sent": sent}


async def _ask(factory: Any, config: BrokerConfig, method: str, path: str, **kw: Any) -> Any:
    transport = httpx.ASGITransport(app=factory(config))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:11434") as client:
        return await client.request(method, path, **kw)


async def _lose_the_card(clock: list[float], readings: list[GPUStatus]) -> None:
    readings[:] = [UNKNOWN]
    await health.query_gpu_status()
    clock[0] += 2.0
    await health.query_gpu_status()


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
async def test_status_health_and_readyz_say_unknown(
    factory: Any, broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    config = broker["config"]
    fine = (await _ask(factory, config, "GET", "/broker/status")).json()
    assert (fine["gpu_is_safe"], fine["gpu_state"], fine["gpu_state_reason"]) == (True, "ok", None)
    assert (await _ask(factory, config, "GET", "/broker/readyz")).status_code == 200

    await _lose_the_card(clock, readings)
    status = (await _ask(factory, config, "GET", "/broker/status")).json()
    assert status["gpu_is_safe"] is None
    assert status["gpu_state"] == "unknown"
    assert "Unknown Error" in status["gpu_state_reason"]

    body = (await _ask(factory, config, "GET", "/broker/health")).json()
    assert body["healthy"] is False
    assert body["gpu_state"] == "unknown"
    assert "Unknown Error" in body["reason"]

    ready = await _ask(factory, config, "GET", "/broker/readyz")
    assert ready.status_code == 503
    assert "Unknown Error" in ready.text


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
async def test_preload_by_hand_is_refused_with_the_cause(
    factory: Any, broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    readings[:] = [UNKNOWN]
    resp = await _ask(
        factory, broker["config"], "POST", "/broker/preload", json={"model": "wanted:7b"},
    )
    assert resp.status_code == 503
    assert resp.json()["reason_code"] == "gpu_unreadable"
    assert "Unknown Error" in resp.json()["error"]


@pytest.mark.asyncio
async def test_a_resume_wins_at_once_and_ends_with_a_good_reading(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus], no_wait: None,
) -> None:
    config, sched = broker["config"], broker["scheduler"]
    await _lose_the_card(clock, readings)
    sched.queue.enqueue(make_request(model="resident:7b"))
    await sched._process_tick()
    assert broker["sent"] == []

    answer = (await _ask(server.create_app, config, "POST", "/broker/resume")).json()
    assert "can't be read" in answer["warning"]
    await sched._process_tick()
    assert len(broker["sent"]) == 1, "the resume answered 'running' but nothing ran"
    status = (await _ask(server.create_app, config, "GET", "/broker/status")).json()
    assert status["gpu_state"] == "unknown", "running blind must still show"
    assert status["gpu_is_safe"] is None

    # A good reading ends the override: the next loss pauses again.
    readings[:] = [FINE]
    await health.query_gpu_status()
    await broker["monitor"]._evaluate_health()
    await _lose_the_card(clock, readings)
    assert health.gpu_block_reason(config.gpu) is not None


@pytest.mark.asyncio
async def test_a_resume_with_a_readable_card_leaves_no_override_behind(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    config = broker["config"]
    await broker["scheduler"].drain("maintenance")
    await health.query_gpu_status()
    await _ask(server.create_app, config, "POST", "/broker/resume")
    await _lose_the_card(clock, readings)
    assert health.gpu_block_reason(config.gpu) is not None


# ── 6. Requests that never meet the scheduler ───────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/responses", "/api/embeddings"])
async def test_unscheduled_inference_is_refused_while_blind(
    path: str, broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    seen: list[str] = []
    broker["proxy"]._http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: seen.append(req.url.path) or httpx.Response(200, json={})),
    )
    await _lose_the_card(clock, readings)
    resp = await _ask(server.create_app, broker["config"], "POST", path, json={"model": "x"})
    assert resp.status_code == 503
    assert "Unknown Error" in resp.text
    assert seen == []

    readings[:] = [FINE]
    await health.query_gpu_status()
    await _ask(server.create_app, broker["config"], "POST", path, json={"model": "x"})
    assert seen == [path]


@pytest.mark.asyncio
async def test_control_read_only_paths_answer_while_blind(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    broker["proxy"]._http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"models": []})),
    )
    await _lose_the_card(clock, readings)
    for path in ("/api/tags", "/api/ps", "/v1/models"):
        resp = await _ask(server.create_app, broker["config"], "GET", path)
        assert resp.status_code == 200, path


@pytest.mark.asyncio
async def test_a_queue_timeout_names_the_card(
    broker: dict[str, Any], clock: list[float], readings: list[GPUStatus],
) -> None:
    await _lose_the_card(clock, readings)
    proxy = broker["proxy"]
    proxy._queue_timeout = 0.01
    proxy._enqueue_fn = AsyncMock(return_value=(asyncio.Event(), lambda: None, lambda: None))
    resp = await _ask(
        server.create_app, broker["config"], "POST", "/api/generate",
        json={"model": "resident:7b", "prompt": "x"},
    )
    assert resp.status_code == 504
    assert "Unknown Error" in resp.json()["error"]


# ── 7. The watchdog agrees ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_nvidia_smi_vanishing_counts_as_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    set_backend(NvidiaBackend())
    try:
        monitor = ProcessMonitor(failure_threshold=2)
        with _spawn(FileNotFoundError("nvidia-smi"), FileNotFoundError("nvidia-smi")):
            await monitor._check_gpu()
            await monitor._check_gpu()
        await monitor._evaluate_health()
        assert monitor.status.gpu_state is GPUState.FAILED
        assert monitor.is_healthy is False
        assert "nvidia-smi" in (monitor.status.unhealthy_reason or "")
    finally:
        set_backend(None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_early_resume_is_not_undone_by_the_watchdogs_third_failure() -> None:
    """Resuming before the watchdog trips must not be answered by a drain 20 s later."""
    drains = AsyncMock()
    monitor = ProcessMonitor(failure_threshold=3, on_unhealthy=drains)
    set_backend(NvidiaBackend())
    try:
        with _spawn(*[_proc(b"", LOST, 15) for _ in range(6)]):
            await monitor._check_gpu()
            await monitor._evaluate_health()
            monitor.acknowledge_operator_resume(gpu_unreadable="Unknown Error")
            assert monitor.gpu_override_active is True
            for _ in range(5):
                await monitor._check_gpu()
                await monitor._evaluate_health()
        drains.assert_not_awaited()
        assert monitor.gpu_override_active is True
        with _spawn(_proc(GOOD)):
            await monitor._check_gpu()
        await monitor._evaluate_health()
        assert monitor.gpu_override_active is False
    finally:
        set_backend(None)  # type: ignore[arg-type]
