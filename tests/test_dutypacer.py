"""Tests for the duty-cycle pacer (ADR-011).

The pacer rests the card between sequential inferences on a resident model —
the sustained-duty stress the swap-rate limiter does not cover. These tests
drive the pure logic with an explicit monotonic clock (no real sleeping).
"""

from __future__ import annotations

from bastion.models import SchedulerConfig
from bastion.scheduler import DutyPacer

GAP = 0.3  # seconds of enforced idle between inferences


class TestDutyPacerDisabled:
    def test_zero_gap_never_paces(self):
        pacer = DutyPacer()
        # Simulate a completed inference (busy -> idle edge).
        pacer.observe(inflight=1, now=0.0)
        pacer.observe(inflight=0, now=1.0)
        # With the gap disabled, dispatch is never held even right after idle.
        assert pacer.should_pace(0.0, inflight=0, now=1.0) is False

    def test_negative_gap_never_paces(self):
        pacer = DutyPacer()
        pacer.observe(inflight=1, now=0.0)
        pacer.observe(inflight=0, now=1.0)
        assert pacer.should_pace(-5.0, inflight=0, now=1.0) is False


class TestDutyPacerColdStart:
    def test_no_pacing_before_any_inference(self):
        # Nothing has ever been in-flight: idle_since is unset, so no pacing.
        pacer = DutyPacer()
        pacer.observe(inflight=0, now=0.0)
        assert pacer.should_pace(GAP, inflight=0, now=0.0) is False
        pacer.observe(inflight=0, now=10.0)
        assert pacer.should_pace(GAP, inflight=0, now=10.0) is False


class TestDutyPacerGating:
    def test_paces_until_gap_elapses_then_releases(self):
        pacer = DutyPacer()
        pacer.observe(inflight=1, now=0.0)   # busy
        pacer.observe(inflight=0, now=1.0)   # completion edge -> idle_since = 1.0
        # Within the gap: hold.
        assert pacer.should_pace(GAP, inflight=0, now=1.0) is True
        assert pacer.should_pace(GAP, inflight=0, now=1.0 + GAP / 2) is True
        # Exactly at the gap boundary and beyond: release.
        assert pacer.should_pace(GAP, inflight=0, now=1.0 + GAP) is False
        assert pacer.should_pace(GAP, inflight=0, now=1.0 + GAP + 5.0) is False

    def test_never_paces_while_inflight(self):
        pacer = DutyPacer()
        pacer.observe(inflight=1, now=0.0)
        pacer.observe(inflight=0, now=1.0)  # idle_since = 1.0
        # An in-flight inference is never interrupted, even inside the gap.
        assert pacer.should_pace(GAP, inflight=1, now=1.0) is False

    def test_edge_restamps_each_completion(self):
        pacer = DutyPacer()
        # First cycle.
        pacer.observe(inflight=1, now=0.0)
        pacer.observe(inflight=0, now=1.0)   # idle_since = 1.0
        assert pacer.should_pace(GAP, inflight=0, now=1.2) is True   # 0.2 < 0.3
        # Gap elapses, a second inference runs and completes later.
        pacer.observe(inflight=1, now=2.0)   # busy again
        pacer.observe(inflight=0, now=5.0)   # idle_since re-stamped to 5.0
        # Gap is measured from the NEW completion, not the old one.
        assert pacer.should_pace(GAP, inflight=0, now=5.1) is True   # 0.1 < 0.3
        assert pacer.should_pace(GAP, inflight=0, now=5.4) is False  # 0.4 >= 0.3

    def test_busy_span_holds_idle_since_until_edge(self):
        pacer = DutyPacer()
        pacer.observe(inflight=1, now=0.0)
        pacer.observe(inflight=1, now=0.5)  # still busy — no edge yet
        pacer.observe(inflight=1, now=0.9)  # still busy
        pacer.observe(inflight=0, now=1.0)  # edge here -> idle_since = 1.0
        assert pacer.should_pace(GAP, inflight=0, now=1.1) is True

    def test_sub_tick_inference_is_not_paced(self):
        # If a tick never observes inflight>0 (start+finish between ticks), there
        # is no busy->idle edge, so the pacer stays a no-op. Documented limitation.
        pacer = DutyPacer()
        pacer.observe(inflight=0, now=0.0)
        pacer.observe(inflight=0, now=1.0)
        assert pacer.should_pace(GAP, inflight=0, now=1.0) is False


class TestSchedulerConfigDefault:
    def test_min_inference_gap_defaults_off(self):
        # Ships off by default: healthy hardware pays nothing.
        assert SchedulerConfig().min_inference_gap_seconds == 0.0

    def test_min_inference_gap_configurable(self):
        cfg = SchedulerConfig(min_inference_gap_seconds=0.4)
        assert cfg.min_inference_gap_seconds == 0.4
