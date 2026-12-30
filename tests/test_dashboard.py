"""Tests for BASTION TUI dashboard (S5: Dashboard Evolution)."""

from __future__ import annotations

import time
from typing import Any

import pytest
from rich.text import Text

from bastion.dashboard import helpers
from bastion.dashboard.helpers import (
    format_uptime,
    over,
    sparkline,
    state_color,
    temp_color,
    usage_color,
    vram_bar,
)
from bastion.dashboard.panels_broker import AlertPanel
from bastion.dashboard.statusbar import SafetyLimitsBar

# ---------------------------------------------------------------------------
# sparkline tests
# ---------------------------------------------------------------------------


BLOCKS = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"


def test_sparkline_empty() -> None:
    assert sparkline([], 100.0) == ""


def test_a_small_climb_far_below_the_limit_looks_small() -> None:
    """An idle card that goes from 31 to 45 W of 600 W used to climb to a full block."""
    trend = sparkline([31.0, 38.0, 45.0], 600.0)
    assert trend == BLOCKS[1] * 3


def test_a_steady_value_is_not_blank() -> None:
    assert sparkline([300.0] * 3, 600.0) == BLOCKS[4] * 3


def test_the_full_block_means_at_the_limit_or_above_it() -> None:
    assert sparkline([599.0, 600.0, 900.0], 600.0) == BLOCKS[7] + BLOCKS[8] * 2


def test_sparkline_ascending() -> None:
    result = sparkline([1.0, 2.0, 3.0, 4.0, 5.0], 5.0)
    assert list(result) == sorted(result) and len(set(result)) == 5


def test_at_the_bottom_of_the_scale_or_below_it_is_blank() -> None:
    assert sparkline([-3.0, 0.0], 5.0) == "  "
    assert sparkline([20.0, 21.0], 83.0, bottom=20.0) == " " + BLOCKS[1]


def test_without_a_limit_there_is_no_scale_and_no_trend() -> None:
    assert sparkline([5.0], None) == sparkline([5.0], 0.0) == ""


def test_the_width_keys_change_the_trends(monkeypatch: pytest.MonkeyPatch) -> None:
    """[+] and [-] said a new width, and every panel kept the one it was imported with."""
    history = [float(n) for n in range(30)]
    assert len(sparkline(history, 30.0, width=10)) == 10
    monkeypatch.setattr(helpers, "SPARKLINE_WIDTH", 25)
    assert len(sparkline(history, 30.0)) == 25


# ---------------------------------------------------------------------------
# Colours: limits come from the broker
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("temp", "limit", "color"), [
    (63, 83, "green"),  # was orange on the top line and green in the box below it
    (74, 83, "green"), (75, 83, "yellow"), (83, 83, "yellow"), (84, 83, "red bold"),
    (63, 60, "red bold"),  # a broker with a lower limit
    (95, None, ""),  # an older broker names no limit, so nobody can judge
    (None, 83, "dim"),
])
def test_a_temperature_is_judged_by_the_brokers_limit(
    temp: int | None, limit: int | None, color: str,
) -> None:
    assert temp_color(temp, limit) == color


@pytest.mark.parametrize(("pct", "color"), [
    (30.0, "green"), (60.0, "green"), (80.0, "yellow"), (95.0, "red bold"), (None, "dim"),
])
def test_usage_color(pct: float | None, color: str) -> None:
    assert usage_color(pct) == color


@pytest.mark.parametrize(("value", "limit", "expected"), [
    (84, 83, True), (83, 83, False), (None, 83, False), (84, None, False), ("84", 83, False),
    (True, 0, False),
])
def test_over_follows_the_brokers_rule(value: Any, limit: Any, expected: bool) -> None:
    assert over(value, limit) is expected


# ---------------------------------------------------------------------------
# format_uptime tests
# ---------------------------------------------------------------------------


def test_format_uptime_seconds() -> None:
    """format_uptime(45) returns '0m 45s'."""
    assert format_uptime(45) == "0m 45s"


def test_format_uptime_minutes() -> None:
    """format_uptime(125) returns '2m 5s'."""
    assert format_uptime(125) == "2m 5s"


def test_format_uptime_hours() -> None:
    """format_uptime(3725) returns '1h 2m 5s'."""
    assert format_uptime(3725) == "1h 2m 5s"


def test_format_uptime_days() -> None:
    """format_uptime(90061) returns '1d 1h 1m' (seconds omitted when days > 0)."""
    assert format_uptime(90061) == "1d 1h 1m"


# ---------------------------------------------------------------------------
# vram_bar tests
# ---------------------------------------------------------------------------


def test_vram_bar_no_data() -> None:
    """vram_bar(None, None) returns Text with 'no data'."""
    result = vram_bar(None, None)
    assert isinstance(result, Text)
    assert "no data" in result.plain


def test_vram_bar_zero_total() -> None:
    """vram_bar(1000, 0) returns Text with 'no data'."""
    result = vram_bar(1000, 0)
    assert isinstance(result, Text)
    assert "no data" in result.plain


# ---------------------------------------------------------------------------
# state_color tests
# ---------------------------------------------------------------------------


def test_state_color() -> None:
    """state_color returns correct colors for each state."""
    assert state_color("running") == "green"
    assert state_color("draining") == "yellow"
    assert state_color("unknown") == "red"


# ---------------------------------------------------------------------------
# AlertPanel
# ---------------------------------------------------------------------------


def test_alert_panel_render_alerts() -> None:
    """AlertPanel.render_data with an alert renders correctly."""
    panel = AlertPanel.__new__(AlertPanel)
    alerts = [{"severity": "warn", "message": "test warning"}]
    table = panel.render_data(alerts)
    assert table.row_count == 1


# ---------------------------------------------------------------------------
# SafetyLimitsBar tests
# ---------------------------------------------------------------------------


def test_safety_bar_has_no_limits_of_its_own() -> None:
    """The limits are the broker's; until it answers there is nothing to show."""
    bar = SafetyLimitsBar()
    assert bar._max_vram_gb is None
    assert bar._max_temp_c is None


def test_safety_bar_render_returns_text() -> None:
    """SafetyLimitsBar.render() returns a Text object with threshold info."""
    result = SafetyLimitsBar(max_vram_gb=26.0, max_temp_c=82).render()
    assert isinstance(result, Text)
    assert "26.0GB" in result.plain
    assert "82\u00b0C" in result.plain


def test_safety_bar_custom_thresholds() -> None:
    """SafetyLimitsBar accepts custom VRAM and temp thresholds."""
    bar = SafetyLimitsBar(max_vram_gb=20.0, max_temp_c=75)
    result = bar.render()
    assert "20.0GB" in result.plain
    assert "75\u00b0C" in result.plain


def test_safety_bar_update_limits() -> None:
    """update_limits() changes the displayed thresholds."""
    bar = SafetyLimitsBar()
    bar.update_limits(max_vram_gb=24.0, max_temp_c=80)
    assert bar._max_vram_gb == 24.0
    assert bar._max_temp_c == 80
    result = bar.render()
    assert "24.0GB" in result.plain


# ---------------------------------------------------------------------------
# record_recent_request test
# ---------------------------------------------------------------------------


def test_record_recent_request() -> None:
    """record_recent_request appends to the ring buffer correctly."""
    from bastion.server import _recent_requests, record_recent_request

    # Clear any existing entries
    _recent_requests.clear()

    record_recent_request(
        model="qwen3:8b",
        endpoint="/api/generate",
        tier="interactive",
        queue_wait_s=0.5,
        duration_s=1.234,
        status_code=200,
    )

    assert len(_recent_requests) == 1
    entry = _recent_requests[0]
    assert entry["model"] == "qwen3:8b"
    assert entry["endpoint"] == "/api/generate"
    assert entry["tier"] == "interactive"
    assert entry["queue_wait_s"] == 0.5
    assert entry["duration_s"] == 1.234
    assert entry["status_code"] == 200
    assert "timestamp" in entry
    # Timestamp should be recent (within last 5 seconds)
    assert abs(entry["timestamp"] - time.time()) < 5.0

    # Clean up
    _recent_requests.clear()
