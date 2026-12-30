"""Tests for ``BastionDashboard._evaluate_alerts``.

The VRAM alert compares the models' memory with the models' budget. It used to divide
everything on the card by that budget. The desktop's share is taken off the budget
already, so it counted twice, and two models inside their budget gave a red alarm.

Limits come from the broker's answer. ``_evaluate_alerts`` is a plain synchronous method
over a status dict, so these exercise it directly rather than mounting the app.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.panels_broker import AlertPanel
from bastion.vram import VRAM_TRUE_UP_MIN_BYTES

GB = 1024**3


def _app() -> BastionDashboard:
    app = BastionDashboard(url="http://test", interval=3600.0)
    app._connected = True
    return app


def _status(*models_gb: float, **over: Any) -> dict[str, Any]:
    """A 31.8 GB card with 25 GB for models and a desktop that holds 3.5 GB."""
    return {
        "gpu": {
            "vram_used_mb": (sum(models_gb) + 3.5) * 1024, "vram_total_mb": 31.8 * 1024,
            "temperature_c": 54,
        },
        "loaded_models": [
            {"name": f"m{n}", "size_vram": int(size * GB)} for n, size in enumerate(models_gb)
        ],
        "queue_depth": 0, "max_vram_gb": 25.0, "max_temperature_c": 83, **over,
    }


def _about(alerts: list[dict[str, Any]], subject: str) -> list[tuple[str, str]]:
    return [(a["severity"], a["message"]) for a in alerts if a["about"] == subject]


def test_two_models_inside_their_budget_raise_no_alarm() -> None:
    """24.9 of 25 GB is a normal day. The whole card holds 28.4 GB, which gave "114%"."""
    status = _status(19.5, 5.4)
    assert status["gpu"]["vram_used_mb"] > status["max_vram_gb"] * 1024
    assert _app()._evaluate_alerts(status) == []


def test_a_gap_the_ledger_leaves_open_raises_none_either() -> None:
    """The ledger does not correct a booking that is off by less than its true-up limit."""
    spare = VRAM_TRUE_UP_MIN_BYTES / GB
    assert _app()._evaluate_alerts(_status(19.6 + spare / 2, 5.4 + spare)) == []


@pytest.mark.parametrize(("held", "severity"), [
    (26.0, AlertPanel.SEVERITY_WARN), (28.0, AlertPanel.SEVERITY_CRITICAL),
])
def test_models_over_their_budget_raise_one_with_both_figures(held: float, severity: str) -> None:
    ((got, message),) = _about(_app()._evaluate_alerts(_status(held)), "models")
    assert got == severity
    assert f"{held:.1f}GB" in message and "25.0GB" in message


@pytest.mark.parametrize("over", [
    {"max_vram_gb": None},  # an older broker
    {"vram_state": "unknown"},  # Ollama gave no answer: the list is a placeholder
    {"loaded_models": [{"name": "a", "size_vram": None}]},  # Ollama gave no figure
])
def test_without_both_figures_nothing_is_made_up(over: dict[str, Any]) -> None:
    assert _about(_app()._evaluate_alerts(_status(40.0, **over)), "models") == []


@pytest.mark.parametrize(("temp", "limit", "severity"), [
    (74, 83, None), (75, 83, "warn"), (83, 83, "warn"), (84, 83, "critical"),
    (80, 95, None),  # used to be a warning, by a figure of the dashboard's own
    (70, 65, "critical"),
    (99, None, None),
])
def test_heat_is_judged_by_the_brokers_limit(
    temp: int, limit: int | None, severity: str | None,
) -> None:
    status = _status(gpu={"temperature_c": temp}, max_temperature_c=limit)
    found = _about(_app()._evaluate_alerts(status), "heat")
    assert [one for one, _ in found] == ([severity] if severity else [])
    for _, message in found:
        assert f"{temp}\u00b0C" in message and f"{limit}\u00b0C" in message


def test_an_alert_says_since_when_it_stands() -> None:
    """It showed the time of the last look, so every alert was always new."""
    app = _app()
    with patch("bastion.dashboard.app.time.time", side_effect=[100.0, 200.0, 300.0, 400.0]):
        first = app._evaluate_alerts(_status(queue_depth=12))
        second = app._evaluate_alerts(_status(queue_depth=60))
        app._evaluate_alerts(_status())
        again = app._evaluate_alerts(_status(queue_depth=12))
    assert [one["time"] for one in (*first, *second, *again)] == [100.0, 100.0, 400.0]


def test_without_a_broker_old_figures_raise_no_alert() -> None:
    app = _app()
    app._connected = False
    alerts = app._evaluate_alerts(_status(40.0, queue_depth=60))
    assert [one["about"] for one in alerts] == ["broker"]


def test_an_unreadable_card_raises_a_critical_alert_with_the_cause() -> None:
    status = _status(gpu={}, gpu_state="unknown", gpu_state_reason="Unknown Error")
    found = [a for a in _app()._evaluate_alerts(status) if "can't be read" in a["message"]]
    assert len(found) == 1
    assert found[0]["severity"] == AlertPanel.SEVERITY_CRITICAL
    assert "Unknown Error" in found[0]["message"]


def test_no_unreadable_alert_for_a_readable_or_unmonitored_card() -> None:
    for state in ("ok", "unmonitored", None):
        alerts = _app()._evaluate_alerts(_status(gpu_state=state))
        assert not [a for a in alerts if "can't be read" in a["message"]]
