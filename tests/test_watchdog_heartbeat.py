"""Tests for the dedicated systemd watchdog heartbeat task (root-cause fix).

Root cause (confirmed from the systemd journal): the old code sent the
WATCHDOG=1 heartbeat once per scheduler loop iteration, AFTER
``_process_tick()``. A model cold-load blocks ``_process_tick()`` for ~30s,
so the heartbeat gap reached ``WatchdogSec=30`` and systemd SIGABRTed the
process. The fix runs the heartbeat on its own asyncio task
(``Scheduler._watchdog_heartbeat_loop``) so a slow tick never starves it.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, patch

import pytest

from bastion.models import (
    BrokerConfig,
    GPUConfig,
    ModelInfo,
    SchedulerConfig,
    SwapBrakeConfig,
)
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMTracker
from bastion.watchdog import watchdog_interval_seconds

_NEUTRAL_BRAKE = SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=1_000_000.0)


class TestWatchdogIntervalSeconds:
    """watchdog_interval_seconds() derives the heartbeat cadence from WATCHDOG_USEC."""

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("WATCHDOG_USEC", raising=False)
        assert watchdog_interval_seconds() == 10.0

    def test_default_when_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("WATCHDOG_USEC", "")
        assert watchdog_interval_seconds() == 10.0

    def test_default_when_malformed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("WATCHDOG_USEC", "not-a-number")
        assert watchdog_interval_seconds() == 10.0

    def test_default_when_zero_or_negative(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("WATCHDOG_USEC", "0")
        assert watchdog_interval_seconds() == 10.0
        monkeypatch.setenv("WATCHDOG_USEC", "-5000000")
        assert watchdog_interval_seconds() == 10.0

    def test_scales_to_a_third_of_watchdog_period(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # WatchdogSec=90 -> WATCHDOG_USEC=90_000_000 -> heartbeat every 30s
        monkeypatch.setenv("WATCHDOG_USEC", "90000000")
        assert watchdog_interval_seconds() == pytest.approx(30.0)

    def test_scales_for_default_unit_watchdogsec(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # WatchdogSec=30 -> WATCHDOG_USEC=30_000_000 -> heartbeat every 10s
        monkeypatch.setenv("WATCHDOG_USEC", "30000000")
        assert watchdog_interval_seconds() == pytest.approx(10.0)


@pytest.fixture
def sched_config() -> BrokerConfig:
    """Minimal config for constructing a Scheduler in isolation."""
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0, max_temperature_c=82),
        scheduler=SchedulerConfig(
            cooldown_seconds=0.05,
            model_affinity_bonus=10.0,
            aging_rate=2.0,
            max_queue_size=32,
            swap_brake=_NEUTRAL_BRAKE,
        ),
        models={
            "qwen3:14b": ModelInfo(vram_gb=9.3),
        },
    )


@pytest.fixture
def dispatch_log():
    log: list = []

    async def dispatch_fn(request, needs_swap=True):
        log.append(request)

    return log, dispatch_fn


class TestHeartbeatLoopIndependence:
    """The heartbeat task must fire on its own schedule, independent of ticks."""

    @pytest.mark.asyncio
    async def test_heartbeat_fires_repeatedly_without_process_tick(
        self, sched_config: BrokerConfig, dispatch_log
    ) -> None:
        _log, dispatch_fn = dispatch_log
        queue = AffinityQueue(sched_config.scheduler)
        tracker = VRAMTracker(sched_config)

        with patch.object(tracker, "get_loaded_models", new_callable=AsyncMock, return_value=[]):
            sched = Scheduler(sched_config, queue, tracker, dispatch_fn)

            heartbeat_calls = 0

            def _fake_notify_watchdog() -> None:
                nonlocal heartbeat_calls
                heartbeat_calls += 1

            tick_calls = 0

            async def _fake_process_tick() -> bool:
                # Must never be invoked by the heartbeat loop — it is only
                # driven by the (separate, never-started here) main _loop.
                nonlocal tick_calls
                tick_calls += 1
                return False

            with (
                patch("bastion.scheduler.notify_watchdog", _fake_notify_watchdog),
                patch("bastion.scheduler.watchdog_interval_seconds", return_value=0.01),
                patch.object(sched, "_process_tick", _fake_process_tick),
            ):
                sched._running = True
                heartbeat_task = asyncio.create_task(sched._watchdog_heartbeat_loop())
                try:
                    # Give the loop several intervals' worth of wall time to
                    # heartbeat multiple times on its own schedule.
                    await asyncio.sleep(0.1)
                finally:
                    sched._running = False
                    heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat_task

        assert heartbeat_calls > 1, "heartbeat must fire multiple times on its own cadence"
        assert tick_calls == 0, "heartbeat loop must never call _process_tick directly"

    @pytest.mark.asyncio
    async def test_stop_cancels_heartbeat_task(
        self, sched_config: BrokerConfig, dispatch_log
    ) -> None:
        _log, dispatch_fn = dispatch_log
        queue = AffinityQueue(sched_config.scheduler)
        tracker = VRAMTracker(sched_config)

        with patch.object(tracker, "get_loaded_models", new_callable=AsyncMock, return_value=[]):
            sched = Scheduler(sched_config, queue, tracker, dispatch_fn)
            await sched.start()
            assert sched._heartbeat_task is not None
            assert not sched._heartbeat_task.done()

            await sched.stop()
            assert sched._heartbeat_task is None

    @pytest.mark.asyncio
    async def test_heartbeat_fires_while_tick_is_blocked(
        self, sched_config: BrokerConfig, dispatch_log
    ) -> None:
        """The exact bug scenario: the heartbeat must keep firing while
        ``_process_tick`` is blocked awaiting a slow (~30s) model cold-load.

        This starts the real scheduler (both ``_loop`` and the heartbeat task)
        with ``_process_tick`` patched to block on an event, then asserts the
        heartbeat count keeps climbing while the tick is stuck — directly
        pinning the starvation-immunity property, not just structural
        independence.
        """
        _log, dispatch_fn = dispatch_log
        queue = AffinityQueue(sched_config.scheduler)
        tracker = VRAMTracker(sched_config)

        heartbeat_calls = 0

        def _fake_notify_watchdog() -> None:
            nonlocal heartbeat_calls
            heartbeat_calls += 1

        tick_entered = asyncio.Event()
        release = asyncio.Event()

        async def _slow_process_tick() -> bool:
            # Block the tick once, like a ~30s cold-load, until released.
            if not tick_entered.is_set():
                tick_entered.set()
                await release.wait()
            return False

        with (
            patch.object(tracker, "get_loaded_models", new_callable=AsyncMock, return_value=[]),
            patch("bastion.scheduler.notify_watchdog", _fake_notify_watchdog),
            patch("bastion.scheduler.watchdog_interval_seconds", return_value=0.01),
        ):
            sched = Scheduler(sched_config, queue, tracker, dispatch_fn)
            with patch.object(sched, "_process_tick", _slow_process_tick):
                await sched.start()
                try:
                    await asyncio.wait_for(tick_entered.wait(), timeout=1.0)
                    calls_at_block = heartbeat_calls
                    # Tick is now stuck; heartbeats must keep coming regardless.
                    await asyncio.sleep(0.1)
                    assert heartbeat_calls > calls_at_block + 1, (
                        "heartbeat starved while _process_tick was blocked"
                    )
                finally:
                    release.set()
                    await sched.stop()
