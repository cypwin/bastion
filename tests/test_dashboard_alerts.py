"""Tests for ``BastionDashboard._evaluate_alerts``.

The VRAM alert deliberately measures **nvidia-smi usage (all GPU processes)**
against the **configured budget** (``max_vram_gb``), not against the hardware
total. That is a safety property: the broker refuses loads at the budget, so an
alert keyed to the hardware total would only fire well after the broker had
already started refusing work. It had no test, so a denominator regression
would have been silent.

``_evaluate_alerts`` is a plain synchronous method over a status dict, so these
exercise it directly rather than mounting the app.
"""

from __future__ import annotations

from typing import Any

from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.panels_broker import AlertPanel

# 27.7 GB resident on a 32 GB card with a 28.5 GB budget:
#   against the budget         -> 97% -> CRITICAL
#   against the hardware total -> 87% -> merely WARN
# The two verdicts differ, which is what makes this a real test.
_USED_MB = 27.7 * 1024
_HW_TOTAL_MB = 32.0 * 1024
_BUDGET_GB = 28.5


def _app() -> BastionDashboard:
    app = BastionDashboard(url="http://test", interval=3600.0)
    app._connected = True
    return app


def _status(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "gpu": {
            "vram_used_mb": _USED_MB,
            "vram_total_mb": _HW_TOTAL_MB,
            "temperature_c": 54,
        },
        "queue_depth": 0,
        "max_vram_gb": _BUDGET_GB,
    }
    data.update(over)
    return data


def _vram_alerts(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [a for a in alerts if "VRAM" in a["message"]]


def test_vram_alert_uses_configured_budget_not_hardware_total() -> None:
    """97% of budget is CRITICAL even though it is only 87% of the card."""
    found = _vram_alerts(_app()._evaluate_alerts(_status()))

    assert len(found) == 1
    assert found[0]["severity"] == AlertPanel.SEVERITY_CRITICAL
    assert "97%" in found[0]["message"]


def test_vram_alert_names_its_denominator() -> None:
    """An unlabelled percentage contradicts the ledger panel, which reports
    the ledger against the hardware total. The message must say which."""
    found = _vram_alerts(_app()._evaluate_alerts(_status()))

    assert "28.5GB budget" in found[0]["message"]


def test_vram_alert_falls_back_to_hardware_total_without_a_budget() -> None:
    """No max_vram_gb (older broker / unset config) -> use the card total."""
    status = _status()
    del status["max_vram_gb"]

    found = _vram_alerts(_app()._evaluate_alerts(status))

    # 27.7 / 32.0 = 87% -> above WARN (85), below CRIT (95).
    assert len(found) == 1
    assert found[0]["severity"] == AlertPanel.SEVERITY_WARN
    assert "87%" in found[0]["message"]


def test_no_vram_alert_when_comfortably_inside_budget() -> None:
    status = _status(gpu={"vram_used_mb": 10.0 * 1024, "vram_total_mb": _HW_TOTAL_MB})

    assert _vram_alerts(_app()._evaluate_alerts(status)) == []


def test_vram_alert_absent_when_gpu_reading_unavailable() -> None:
    """A blind sensor must not synthesise a percentage from nothing."""
    status = _status(gpu={"vram_used_mb": None, "vram_total_mb": None})

    assert _vram_alerts(_app()._evaluate_alerts(status)) == []
