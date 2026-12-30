"""Tests for the GPU strain governor (ADR-012).

The governor is pure logic driven by an explicit monotonic clock — no real
sleeping, no GPU poll. These tests drive ``observe``/``decide`` directly and
assert the pace → cooldown → shed ladder, power sharpening, idle tolerance,
and the folded-in ADR-011 unconditional gap.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from bastion.health import note_gpu_reading
from bastion.models import (
    BrokerConfig,
    GPUConfig,
    GPUReading,
    GPUStatus,
    ModelInfo,
    QueuedRequest,
    SchedulerConfig,
    StrainGovernorConfig,
    SwapBrakeConfig,
)
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler, StrainDecision, StrainGovernor
from bastion.vram import VRAMTracker


def _cfg(**kw) -> StrainGovernorConfig:
    base = dict(
        enabled=True,
        idle_reset_seconds=2.0,
        pace_after_busy_seconds=10.0,
        pace_period_seconds=5.0,
        pace_rest_seconds=0.5,
        power_aware=True,
        pace_power_fraction=0.9,
        pace_power_seconds=4.0,
        cooldown_after_busy_seconds=0.0,  # off by default
        cooldown_seconds=3.0,
        shed_on_cooldown=True,
        shed_retry_after_seconds=0.0,
    )
    base.update(kw)
    return StrainGovernorConfig(**base)


class TestConfigDefaults:
    def test_ships_on_with_hard_ladder_off(self):
        c = StrainGovernorConfig()
        assert c.enabled is True
        assert c.cooldown_after_busy_seconds == 0.0  # opt-in for marginal hosts

    def test_nested_under_scheduler_config(self):
        assert isinstance(SchedulerConfig().strain_governor, StrainGovernorConfig)


class TestSustainedBusyAccrual:
    def test_busy_run_grows_from_first_busy_tick(self):
        g = StrainGovernor(_cfg())
        g.observe(1, now=0.0)
        g.observe(1, now=8.0)
        assert g._sustained_busy(8.0) == 8.0

    def test_short_idle_gap_keeps_the_run(self):
        g = StrainGovernor(_cfg(idle_reset_seconds=2.0))
        g.observe(1, now=0.0)
        g.observe(0, now=1.0)  # brief idle between back-to-back calls
        g.observe(1, now=1.5)  # 0.5s gap ≤ tolerance → same run
        assert g._sustained_busy(1.5) == 1.5

    def test_long_idle_ends_the_run(self):
        g = StrainGovernor(_cfg(idle_reset_seconds=2.0))
        g.observe(1, now=0.0)
        g.observe(0, now=1.0)
        g.observe(0, now=4.0)  # 3s idle > tolerance → run ends
        assert g._sustained_busy(4.0) == 0.0
        g.observe(1, now=5.0)  # fresh run
        assert g._sustained_busy(5.0) == 0.0


class TestPaceRung:
    def test_no_pace_before_time_floor(self):
        g = StrainGovernor(_cfg(pace_after_busy_seconds=10.0))
        g.observe(1, now=0.0)
        g.observe(1, now=9.0)
        d = g.decide(min_gap_seconds=0.0, now=9.0)
        assert d.hold is False
        assert d.level == StrainGovernor.NORMAL

    def test_first_breath_when_floor_crossed(self):
        g = StrainGovernor(_cfg(pace_after_busy_seconds=10.0, pace_period_seconds=5.0))
        g.observe(1, now=0.0)
        g.observe(1, now=10.0)
        d = g.decide(0.0, now=10.0)
        assert d.hold is True
        assert d.level == StrainGovernor.PACE
        assert d.reason == "strain_pacing"

    def test_breath_is_held_then_released_then_periodic(self):
        g = StrainGovernor(_cfg(pace_after_busy_seconds=10.0, pace_period_seconds=5.0,
                                pace_rest_seconds=0.5))
        g.observe(1, now=0.0)
        g.observe(1, now=10.0)
        assert g.decide(0.0, now=10.0).hold is True   # breath opens (until 10.5)
        assert g.decide(0.0, now=10.3).hold is True    # still resting
        released = g.decide(0.0, now=10.5)             # breath over
        assert released.hold is False
        assert released.level == StrainGovernor.PACE   # still at the pace rung
        # Next breath one period after the last breath ended.
        assert g.decide(0.0, now=15.4).hold is False
        assert g.decide(0.0, now=15.5).hold is True


class TestPowerSharpening:
    def test_sustained_high_power_paces_before_time_floor(self):
        # time floor is 10s; power has been high for 6s (≥ pace_power_seconds=4)
        g = StrainGovernor(_cfg(pace_after_busy_seconds=10.0, pace_power_seconds=4.0,
                                pace_power_fraction=0.9, pace_period_seconds=5.0))
        g.observe(1, now=0.0, power_watts=380.0, power_cap_watts=400.0)  # 380 ≥ 360
        g.observe(1, now=6.0, power_watts=380.0, power_cap_watts=400.0)
        d = g.decide(0.0, now=6.0)
        assert d.hold is True
        assert d.level == StrainGovernor.PACE

    def test_power_sets_a_tighter_breath_cadence_than_time(self):
        """Reviewer MEDIUM: sustained high power must tighten the ongoing breath
        cadence to the power timescale, not just gate entry into the pace rung —
        a cap-pinned model paces faster than a light one at the same duty."""
        g = StrainGovernor(_cfg(pace_after_busy_seconds=100.0, pace_period_seconds=30.0,
                                pace_power_seconds=10.0, pace_power_fraction=0.9,
                                pace_rest_seconds=0.5))
        g.observe(1, now=0.0, power_watts=380.0, power_cap_watts=400.0)  # 380 ≥ 360
        g.observe(1, now=9.0, power_watts=380.0, power_cap_watts=400.0)
        # 9s: neither the 100s time floor nor the 10s power threshold reached.
        assert g.decide(0.0, now=9.0).hold is False
        g.observe(1, now=10.0, power_watts=380.0, power_cap_watts=400.0)
        # 10s high power → pace on the tightened 10s cadence (not the 30s period).
        d = g.decide(0.0, now=10.0)
        assert d.hold is True
        assert d.level == StrainGovernor.PACE

    def test_a_breath_is_not_cut_short_by_the_low_power_it_brings(self):
        g = StrainGovernor(_cfg(pace_after_busy_seconds=100.0, pace_power_seconds=4.0,
                                pace_power_fraction=0.9, pace_period_seconds=30.0,
                                pace_rest_seconds=1.0))
        g.observe(1, now=0.0, power_watts=380.0, power_cap_watts=400.0)
        g.observe(0, now=4.0, power_watts=380.0, power_cap_watts=400.0)
        assert g.decide(0.0, now=4.0).hold
        g.observe(0, now=4.5, power_watts=30.0, power_cap_watts=400.0)
        assert g.decide(0.0, now=4.5).hold
        g.observe(0, now=5.0, power_watts=30.0, power_cap_watts=400.0)
        assert not g.decide(0.0, now=5.0).hold
        # The next breath is one power period after this one, not two.
        g.observe(1, now=5.1, power_watts=380.0, power_cap_watts=400.0)
        g.observe(0, now=9.2, power_watts=380.0, power_cap_watts=400.0)
        assert g.decide(0.0, now=9.2).hold

    def test_none_power_falls_back_to_time_floor(self):
        g = StrainGovernor(_cfg(pace_after_busy_seconds=10.0, pace_power_seconds=4.0))
        g.observe(1, now=0.0, power_watts=None, power_cap_watts=None)
        g.observe(1, now=6.0, power_watts=None, power_cap_watts=None)
        # 6s busy, no power signal, time floor 10s not reached → no pace.
        assert g.decide(0.0, now=6.0).hold is False

    def test_low_power_does_not_sharpen(self):
        g = StrainGovernor(_cfg(pace_power_fraction=0.9, pace_power_seconds=4.0,
                                pace_after_busy_seconds=10.0))
        g.observe(1, now=0.0, power_watts=200.0, power_cap_watts=400.0)  # below 360
        g.observe(1, now=6.0, power_watts=200.0, power_cap_watts=400.0)
        assert g._sustained_power(6.0) == 0.0
        assert g.decide(0.0, now=6.0).hold is False

    def test_power_disabled_ignores_telemetry(self):
        g = StrainGovernor(_cfg(power_aware=False, pace_power_seconds=4.0,
                                pace_after_busy_seconds=10.0))
        g.observe(1, now=0.0, power_watts=395.0, power_cap_watts=400.0)
        g.observe(1, now=6.0, power_watts=395.0, power_cap_watts=400.0)
        assert g._sustained_power(6.0) == 0.0
        assert g.decide(0.0, now=6.0).hold is False


class TestCooldownRung:
    def test_disabled_cooldown_never_trips(self):
        g = StrainGovernor(_cfg(cooldown_after_busy_seconds=0.0))
        g.observe(1, now=0.0)
        g.observe(1, now=1000.0)
        d = g.decide(0.0, now=1000.0)
        assert d.level != StrainGovernor.COOLDOWN

    def test_cooldown_holds_then_resets(self):
        g = StrainGovernor(_cfg(pace_after_busy_seconds=10.0,
                                cooldown_after_busy_seconds=20.0, cooldown_seconds=3.0))
        g.observe(1, now=0.0)
        g.observe(1, now=20.0)
        opened = g.decide(0.0, now=20.0)
        assert opened.hold is True
        assert opened.level == StrainGovernor.COOLDOWN
        assert opened.reason == "strain_cooldown"
        # Held for the whole cooldown window.
        assert g.decide(0.0, now=22.9).hold is True
        # After the window: released and the session is reset to normal.
        after = g.decide(0.0, now=23.0)
        assert after.hold is False
        assert after.level == StrainGovernor.NORMAL

    def test_cooldown_re_fires_on_a_continuously_busy_card(self):
        """Regression (reviewer HIGH): a card that stays busy (inflight>0) THROUGH
        and past a cooldown must keep being governed. The cooldown-expiry reset
        must re-seed, not null, the sustained-busy timer — otherwise the brake
        silently self-disables for the rest of the run (the exact sustained-load
        crash profile ADR-012 exists to stop)."""
        g = StrainGovernor(_cfg(pace_after_busy_seconds=5.0,
                                cooldown_after_busy_seconds=20.0, cooldown_seconds=3.0))

        def tick(now: float) -> StrainDecision:
            g.observe(1, now=now)  # never idle — inflight stays 1 the whole time
            return g.decide(0.0, now=now)

        tick(0.0)
        assert tick(20.0).level == StrainGovernor.COOLDOWN  # first cooldown opens
        assert tick(22.9).hold is True                      # held through the window
        released = tick(23.0)                               # expires while STILL busy
        assert released.hold is False
        assert released.level == StrainGovernor.NORMAL
        # Sustained must re-accrue from the reset, not stay blinded at 0.
        assert g._sustained_busy(30.0) > 0
        assert tick(30.0).level != StrainGovernor.COOLDOWN  # only ~7s since reset
        reopened = tick(43.0)                               # ~20s since reset → cooldown again
        assert reopened.hold is True
        assert reopened.level == StrainGovernor.COOLDOWN


class TestShed:
    def test_sheds_only_while_cooling(self):
        g = StrainGovernor(_cfg(cooldown_after_busy_seconds=20.0, cooldown_seconds=3.0,
                                shed_on_cooldown=True))
        g.observe(1, now=0.0)
        g.observe(1, now=20.0)
        assert g.shed_retry_after(20.0) is None  # decide() hasn't opened cooldown yet
        g.decide(0.0, now=20.0)                   # opens cooldown until 23.0
        assert g.shed_retry_after(21.0) == 2.0    # remaining cooldown
        assert g.shed_retry_after(23.0) is None   # cooldown over → admit

    def test_configured_retry_after_overrides_remaining(self):
        g = StrainGovernor(_cfg(cooldown_after_busy_seconds=20.0, cooldown_seconds=3.0,
                                shed_retry_after_seconds=10.0))
        g.observe(1, now=0.0)
        g.observe(1, now=20.0)
        g.decide(0.0, now=20.0)
        assert g.shed_retry_after(21.0) == 10.0

    def test_shed_disabled_never_sheds(self):
        g = StrainGovernor(_cfg(cooldown_after_busy_seconds=20.0, shed_on_cooldown=False))
        g.observe(1, now=0.0)
        g.observe(1, now=20.0)
        g.decide(0.0, now=20.0)
        assert g.shed_retry_after(21.0) is None


class TestUnconditionalGapSubPolicy:
    def test_min_gap_paces_after_idle_even_at_normal_rung(self):
        # ADR-011 behavior folded in: an idle within min_gap holds the next dispatch.
        g = StrainGovernor(_cfg())
        g.observe(1, now=0.0)
        g.observe(0, now=1.0)  # completion edge
        d = g.decide(min_gap_seconds=0.3, now=1.1)  # 0.1 < 0.3
        assert d.hold is True
        assert d.reason == "duty_pacing"
        assert g.decide(min_gap_seconds=0.3, now=1.4).hold is False  # 0.3 elapsed

    def test_min_gap_zero_is_a_noop_at_normal(self):
        g = StrainGovernor(_cfg())
        g.observe(1, now=0.0)
        g.observe(0, now=1.0)
        assert g.decide(min_gap_seconds=0.0, now=1.0).hold is False


class TestDisabledGovernor:
    def test_disabled_never_paces_on_strain(self):
        g = StrainGovernor(_cfg(enabled=False))
        g.observe(1, now=0.0)
        g.observe(1, now=1000.0)
        assert g.decide(0.0, now=1000.0).hold is False

    def test_disabled_still_honors_unconditional_gap(self):
        g = StrainGovernor(_cfg(enabled=False))
        g.observe(1, now=0.0)
        g.observe(0, now=1.0)
        assert g.decide(min_gap_seconds=0.3, now=1.1).hold is True


class TestSnapshot:
    def test_snapshot_reports_level_and_timers(self):
        g = StrainGovernor(_cfg(pace_after_busy_seconds=10.0))
        g.observe(1, now=0.0)
        g.observe(1, now=12.0)
        g.decide(0.0, now=12.0)
        snap = g.snapshot(12.0)
        assert snap["enabled"] is True
        assert snap["level"] == StrainGovernor.PACE
        assert snap["level_name"] == "pace"
        assert snap["sustained_busy_seconds"] == 12.0


def _broker_config() -> BrokerConfig:
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0),
        scheduler=SchedulerConfig(
            swap_brake=SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=1_000_000.0),
            gpu_unsafe_backoff_seconds=0.0,  # keep the power-feed test from sleeping
        ),
        models={"qwen3:14b": ModelInfo(vram_gb=9.3)},
    )


class TestSchedulerWiring:
    """Prove the scheduler tick consults the governor and honors a hold."""

    @pytest.mark.asyncio
    async def test_tick_holds_and_skips_gpu_probe_when_governor_holds(self):
        cfg = _broker_config()
        queue = AffinityQueue(cfg.scheduler)
        tracker = VRAMTracker(cfg)
        with patch.object(tracker, "get_loaded_models", new_callable=AsyncMock, return_value=[]):
            sched = Scheduler(cfg, queue, tracker, AsyncMock())
        queue.enqueue(QueuedRequest(model="qwen3:14b", endpoint="/api/generate"))

        with (
            patch.object(
                sched._strain_governor,
                "decide",
                return_value=StrainDecision(True, StrainGovernor.COOLDOWN, "strain_cooldown"),
            ),
            patch(
                "bastion.scheduler.check_gpu_safe_status", new_callable=AsyncMock
            ) as gpu_probe,
            patch("bastion.scheduler.update_strain_governor_state") as metric,
        ):
            dispatched = await sched._process_tick()

        assert dispatched is False
        assert sched._last_stall_reason == "strain_cooldown"
        gpu_probe.assert_not_awaited()  # a cooling tick is cheap — no nvidia-smi
        # Gauge is refreshed after observe (idle-honesty) and again after decide;
        # the authoritative last call reflects the acted rung.
        metric.assert_called_with(StrainGovernor.COOLDOWN)

    @pytest.mark.asyncio
    async def test_tick_feeds_the_latest_power_reading_to_the_governor(self):
        """Whoever took it: with an empty queue, the tick itself asks the card nothing."""
        cfg = _broker_config()
        queue = AffinityQueue(cfg.scheduler)
        tracker = VRAMTracker(cfg)
        with patch.object(tracker, "get_loaded_models", new_callable=AsyncMock, return_value=[]):
            sched = Scheduler(cfg, queue, tracker, AsyncMock())
        with patch.object(sched._strain_governor, "observe") as observe:
            note_gpu_reading(GPUStatus(reading=GPUReading.OK, power_draw_watts=412.0))
            await sched._process_tick()
            note_gpu_reading(GPUStatus(reading=GPUReading.UNKNOWN))
            await sched._process_tick()

        fed = [call.args[2:] for call in observe.call_args_list]
        cap = cfg.gpu.max_power_watts
        assert fed == [(412.0, cap), (None, cap)], "a failed reading leaves no old figure"
