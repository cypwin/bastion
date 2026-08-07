"""Column assignment of dashboard panels, and what each layout mode reveals.

The dashboard has three columns gated by layout mode: ``compact`` shows only
``#left-col``, ``standard`` adds ``#right-col``, ``full`` adds ``#third-col``.
Which column a panel lives in therefore decides the smallest layout at which an
operator can see it — placement is a visibility decision, not just cosmetics.

These tests pin the 2026-08 rearrangement:

  - ``TemperaturePanel`` leads ``#left-col``, so temperatures survive compact
    mode (GPUPanel no longer prints a temperature at all);
  - ``ThrashingPanel`` moved to ``#right-col`` beside the alerts, and is
    therefore NOT a member of the ``[t]`` non-secondary toggle set — that set is
    third-col-only, and listing an out-of-column panel would blank it whenever
    the secondary grid is toggled.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.panels_broker import ThrashingPanel
from bastion.dashboard.panels_system import TemperaturePanel


def _stub_app() -> BastionDashboard:
    app = BastionDashboard(url="http://test", interval=3600.0)
    # Suppress the periodic refresh so it does not hit the network during mount.
    app.refresh_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return app


def _column_of(app: BastionDashboard, panel_id: str) -> str:
    """Id of the scrollable column that owns ``panel_id``."""
    node = app.query_one(f"#{panel_id}").parent
    while node is not None and getattr(node, "id", None) not in {
        "left-col", "right-col", "third-col",
    }:
        node = node.parent
    assert node is not None, f"#{panel_id} is not inside a known column"
    return str(node.id)


@pytest.mark.asyncio
async def test_temperatures_lives_in_the_compact_column() -> None:
    """Compact renders only left-col; temperatures must be reachable there.

    GPUPanel dropped its numeric Temp row to stop showing the GPU reading
    twice. Had TemperaturePanel stayed in right-col, that removal would have
    left compact mode with no thermal readout whatsoever.
    """
    app = _stub_app()
    async with app.run_test():
        assert _column_of(app, "temperatures") == "left-col"


@pytest.mark.asyncio
async def test_temperatures_visible_in_compact_mode() -> None:
    app = _stub_app()
    async with app.run_test():
        app._layout_mode = "compact"
        app._apply_layout()
        assert app.query_one("#left-col").display is True
        assert app.query_one("#right-col").display is False
        assert app.query_one("#third-col").display is False
        # The panel itself is never individually hidden, so column visibility
        # is what decides reachability here.
        assert app.query_one("#temperatures", TemperaturePanel) is not None


@pytest.mark.asyncio
async def test_thrashing_sits_beside_the_alerts() -> None:
    app = _stub_app()
    async with app.run_test():
        assert _column_of(app, "thrashing") == "right-col"
        assert _column_of(app, "alerts") == "right-col"


@pytest.mark.asyncio
async def test_thrashing_survives_the_secondary_toggle() -> None:
    """The regression this rearrangement could easily have introduced.

    ``non_secondary_ids`` is applied only to third-col members, because the
    secondary grid it swaps against lives there. Leaving ``thrashing`` in that
    set after moving the panel to right-col would blank a middle-column panel
    every time ``[t]`` was pressed, with nothing on screen explaining why.
    """
    app = _stub_app()
    async with app.run_test():
        app._layout_mode = "full"

        app._show_secondary = True
        app._apply_layout()
        assert app.query_one("#thrashing", ThrashingPanel).display is True
        assert app.query_one("#alerts").display is True
        # ...while genuine third-col non-secondaries do yield to the grid.
        assert app.query_one("#scheduler").display is False
        assert app.query_one("#trace").display is False

        app._show_secondary = False
        app._apply_layout()
        assert app.query_one("#thrashing").display is True
        assert app.query_one("#scheduler").display is True


@pytest.mark.asyncio
async def test_third_column_keeps_the_broker_health_panels() -> None:
    """Scheduler/Watchdog/CircuitBreaker/Trace read as a unit; keep them together."""
    app = _stub_app()
    async with app.run_test():
        for panel_id in ("scheduler", "watchdog", "circuit-breaker", "trace"):
            assert _column_of(app, panel_id) == "third-col"
