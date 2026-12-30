"""Textual panel tests for ``bastion.dashboard.panels_gpu``.

Covers GPUPanel, ModelsPanel, and VRAMLedgerPanel. Each panel is mounted
inside a minimal Pilot harness, fed deterministic fixture payloads, and the
returned Rich ``Table`` is inspected for expected structure. The tests pin
behavior around:

* empty / partial / typical payloads (no crashes)
* cold vs hot vs unavailable GPU rendering branches
* models with ``:`` and ``.`` in their names (the same gotcha that previously
  broke the ModelSelectModal — Models panel must not embed names in widget
  ids)
* VRAM ledger empty, near-budget, full reservation list rendering
"""

from __future__ import annotations

from typing import Any

import pytest
from rich.table import Table
from textual.app import App, ComposeResult

from bastion.dashboard.panels_gpu import (
    GPUPanel,
    ModelsPanel,
    VRAMLedgerPanel,
    declared_cell,
)
from bastion.dashboard.widgets import BastionPanel

GB = 1024**3

# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class _Harness(App[None]):
    """Minimal Textual app that mounts exactly one BastionPanel.

    Tests can read ``app.panel`` after ``run_test`` enters the event loop.
    """

    def __init__(self, panel: BastionPanel) -> None:
        super().__init__()
        self.panel = panel

    def compose(self) -> ComposeResult:
        yield self.panel


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _gpu_safe_payload() -> dict[str, Any]:
    """Cold GPU well below thermal ceiling."""
    return {
        "gpu": {
            "temperature_c": 55,
            "vram_used_mb": 8000,
            "vram_free_mb": 24000,
            "vram_total_mb": 32000,
            "power_draw_watts": 180.0,
        },
        "gpu_is_safe": True,
        "gpu_state": "ok",
        "max_temperature_c": 85,
    }


def _gpu_hot_payload() -> dict[str, Any]:
    """Hot GPU at the ceiling — exercises red bold styling."""
    return {
        "gpu": {
            "temperature_c": 90,
            "vram_used_mb": 28000,
            "vram_free_mb": 4000,
            "vram_total_mb": 32000,
            "power_draw_watts": 500.0,
        },
        "gpu_is_safe": False,
        "gpu_state": "ok",
        "max_temperature_c": 82,
    }


def _gpu_unavailable_payload() -> dict[str, Any]:
    """nvidia-smi unavailable — every field None."""
    return {"gpu": {}}


def _ledger_full() -> dict[str, Any]:
    """A near-budget ledger with both committed and pending reservations."""
    gb = 1024 * 1024 * 1024
    return {
        "total_bytes": 24 * gb,
        "safety_margin_bytes": 2 * gb,
        "allocated_bytes": 8 * gb,
        "reserved_bytes": 4 * gb,
        "available_bytes": 10 * gb,
        "active_reservations": 2,
        "reservations": [
            {"model": "qwen3:14b", "vram_bytes": 9 * gb, "age_seconds": 12.5,
             "committed": True},
            {"model": "granite4.1:8b", "vram_bytes": 4 * gb, "age_seconds": 2.0,
             "committed": False},
        ],
    }


# ---------------------------------------------------------------------------
# GPUPanel tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gpu_panel_empty_data_does_not_raise() -> None:
    """GPUPanel.render_data({}) must not raise on missing keys."""
    panel = GPUPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data({})
        assert isinstance(tbl, Table)
        # Even with no data the VRAM/Power/Safety rows must be present (some
        # show "n/a"). Temp is deliberately absent — TemperaturePanel owns the
        # GPU reading, and printing it here too showed it twice on one screen.
        assert tbl.row_count >= 3


@pytest.mark.asyncio
async def test_gpu_panel_cold_renders_green_branch() -> None:
    """Cold GPU (<60C) exercises the green ``temp_color`` branch."""
    panel = GPUPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(
            {**_gpu_safe_payload(), "max_power_watts": 450.0},
            power_history=[100.0, 120.0, 180.0],
        )
        assert isinstance(tbl, Table)
        # VRAM + Power + Safety + Power-sparkline row
        assert tbl.row_count == 4
        assert "180W of 450W" in [str(c) for c in tbl.columns[1]._cells]


@pytest.mark.asyncio
async def test_gpu_panel_hot_renders_red_branch() -> None:
    """Hot GPU (>=82C) exercises the red bold ``temp_color`` branch."""
    panel = GPUPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(
            _gpu_hot_payload(),
            power_history=[500.0, 510.0, 520.0],
        )
        assert isinstance(tbl, Table)
        # Should contain a Safety row marked UNSAFE.
        rendered = tbl.columns[1]._cells  # type: ignore[attr-defined]
        joined = " ".join(str(c) for c in rendered)
        assert "UNSAFE" in joined


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"gpu_is_safe": True, "gpu_state": "ok"}, "OK"),
        ({"gpu_is_safe": False, "gpu_state": "ok"}, "UNSAFE"),
        ({"gpu_is_safe": None, "gpu_state": "unknown", "gpu_state_reason": "Unknown Error"},
         "UNKNOWN: Unknown Error"),
        ({"gpu_is_safe": True, "gpu_state": "unmonitored"}, "not monitored"),
        ({"gpu_is_safe": True}, "OK"),  # an older broker
        ({}, "no data"),
        # The field the panel used to read; the broker never sent it.
        ({"gpu": {"temperature_c": 95, "is_safe": True}, "gpu_is_safe": False}, "UNSAFE"),
    ],
)
@pytest.mark.asyncio
async def test_safety_row_says_what_the_broker_says(data: dict[str, Any], expected: str) -> None:
    app = _Harness(GPUPanel())
    async with app.run_test():
        table = app.panel.render_data({"gpu": {}, **data})
    cells = dict(zip(
        (str(c) for c in table.columns[0]._cells),
        (str(c) for c in table.columns[1]._cells), strict=True,
    ))
    assert cells["Safety"] == expected


@pytest.mark.parametrize(("over", "health", "expected"), [
    ({"gpu": {"power_draw_watts": 460.4}, "max_power_watts": 450.0}, {},
     "UNSAFE: 460 W, limit 450 W"),
    ({"gpu": {"temperature_c": 84}, "max_temperature_c": 83}, {},
     "UNSAFE: 84\u00b0C, limit 83\u00b0C"),
    # The card's memory has a limit that only the broker knows, and so has the power of an
    # older broker, which does not send max_power_watts.
    ({"gpu": {"power_draw_watts": 460.0}},
     {"healthy": False, "reason": "GPU power 460.0W exceeds limit 450.0W"},
     "UNSAFE: GPU power 460.0W exceeds limit 450.0W"),
    # Read a moment later, when the card was fine again: no figure, and no made-up one.
    ({"gpu": {"power_draw_watts": 440.0}, "max_power_watts": 450.0},
     {"healthy": True, "reason": "OK"}, "UNSAFE"),
    ({"gpu": {}}, {"healthy": False, "scheduler_state": "draining", "reason": "draining: x"},
     "UNSAFE"),
])
@pytest.mark.asyncio
async def test_the_safety_row_names_the_figure_and_its_limit(
    over: dict[str, Any], health: dict[str, Any], expected: str,
) -> None:
    app = _Harness(GPUPanel())
    async with app.run_test():
        table = app.panel.render_data({"gpu_is_safe": False, "gpu_state": "ok", **over},
                                      health=health)
    cells = dict(zip(
        (str(c) for c in table.columns[0]._cells),
        (str(c) for c in table.columns[1]._cells), strict=True,
    ))
    assert cells["Safety"] == expected


@pytest.mark.asyncio
async def test_gpu_panel_zero_power_renders() -> None:
    """power_draw_watts == 0 must render as ``0W`` not ``n/a``."""
    panel = GPUPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        payload = _gpu_safe_payload()
        payload["gpu"]["power_draw_watts"] = 0
        tbl = app.panel.render_data(payload)
        cells = tbl.columns[1]._cells  # type: ignore[attr-defined]
        joined = " ".join(str(c) for c in cells)
        assert "0W" in joined


@pytest.mark.asyncio
async def test_gpu_panel_nvidia_smi_unavailable() -> None:
    """All-None GPU status renders gracefully with ``n/a`` placeholders."""
    panel = GPUPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_gpu_unavailable_payload())
        cells = tbl.columns[1]._cells  # type: ignore[attr-defined]
        joined = " ".join(str(c) for c in cells)
        assert "n/a" in joined


@pytest.mark.asyncio
async def test_gpu_panel_with_app_history_sparklines() -> None:
    """When the running App exposes vram_history and temp_history, the panel
    adds two sparkline rows.
    """

    class _HistApp(App[None]):
        def __init__(self, panel: BastionPanel) -> None:
            super().__init__()
            self.panel = panel
            self.vram_history = [4000.0, 6000.0, 8000.0, 12000.0]
            self.temp_history = [40, 45, 55, 60]

        def compose(self) -> ComposeResult:
            yield self.panel

    panel = GPUPanel()
    app = _HistApp(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(
            _gpu_safe_payload(),
        )
        # VRAM + Power + Safety, and a trend each for VRAM and heat.
        assert tbl.row_count == 5


@pytest.mark.asyncio
async def test_gpu_panel_omits_numeric_temp_row() -> None:
    """The GPU temperature must appear exactly once on screen.

    TemperaturePanel sits directly above this panel and reports GPU temp in its
    component table. GPUPanel printing it again put the same reading twice on
    one screen. The *sparkline* stays — trend is not duplicated anywhere.
    """
    panel = GPUPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_gpu_safe_payload())
        labels = [str(c) for c in tbl.columns[0]._cells]  # type: ignore[attr-defined]
        assert "Temp" not in labels          # no bare numeric row...
        assert "VRAM" in labels              # ...while its neighbours survive
        assert "Power" in labels
        assert "Safety" in labels
        # 55°C belongs to the other panel. Only a card over its limit names it in Safety.
        cells = [str(c) for col in tbl.columns for c in col._cells]  # type: ignore[attr-defined]
        assert not any("55" in c for c in cells)


# ---------------------------------------------------------------------------
# ModelsPanel tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_models_panel_empty_list_shows_none_row() -> None:
    """Empty loaded list must render a single ``(none)`` placeholder row."""
    panel = ModelsPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data({"loaded_models": [], "current_model": None})
        # one row: "(none)"
        assert tbl.row_count == 1


@pytest.mark.asyncio
async def test_models_panel_typical_payload() -> None:
    """Happy path: three loaded models, one is current — marked with ``*``."""
    panel = ModelsPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        data = {
            "loaded_models": [
                {"name": "qwen3:14b", "vram_gb": 9.3},
                {"name": "llama3.1:8b", "vram_gb": 4.4},
                {"name": "nomic-embed-text:latest", "vram_gb": 0.4},
            ],
            "current_model": "qwen3:14b",
        }
        tbl = app.panel.render_data(data)
        # 3 model rows + spacer + Active row
        assert tbl.row_count == 5
        cells = tbl.columns[0]._cells  # type: ignore[attr-defined]
        joined = " ".join(str(c) for c in cells)
        assert "Active" in joined
        assert "qwen3:14b" in joined


@pytest.mark.asyncio
async def test_models_panel_handles_colon_and_dot_names() -> None:
    """granite4.1:8b style names must render without raising — the panel
    must NOT embed names in widget ids (the same bug class fixed in the
    ModelSelect modal).
    """
    panel = ModelsPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        data = {
            "loaded_models": [
                {"name": "granite4.1:8b", "vram_gb": 5.6},
                {"name": "qwen2.5-coder:32b", "vram_gb": 21.0},
            ],
            "current_model": "granite4.1:8b",
        }
        tbl = app.panel.render_data(data)
        cells = tbl.columns[0]._cells  # type: ignore[attr-defined]
        joined = " ".join(str(c) for c in cells)
        assert "granite4.1:8b" in joined
        assert "qwen2.5-coder:32b" in joined


@pytest.mark.asyncio
async def test_models_panel_missing_optional_fields() -> None:
    """Missing ``vram_gb`` / ``current_model`` must not raise."""
    panel = ModelsPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        data = {"loaded_models": [{"name": "x:y"}]}
        tbl = app.panel.render_data(data)
        # 1 row only (no current_model means no Active line)
        assert tbl.row_count == 1


# ---------------------------------------------------------------------------
# ModelsPanel — declared (broker.yaml) vs measured (/api/ps) drift
# ---------------------------------------------------------------------------


def test_declared_cell_flags_over_declaration() -> None:
    """Measured below declared: the ledger books budget nothing will use."""
    cell = declared_cell(7.5, 5.8)
    assert "7.5GB" in str(cell)
    assert "-1.7" in str(cell)
    assert cell.style == "magenta"


def test_declared_cell_flags_under_declaration_louder() -> None:
    """Measured above declared is the dangerous direction — admission

    is working from a smaller number than the card actually gives up.
    """
    cell = declared_cell(5.0, 6.4)
    assert "+1.4" in str(cell)
    assert cell.style == "red"


def test_declared_cell_stays_quiet_within_rounding() -> None:
    """A hair of difference is float noise, not drift worth colouring."""
    cell = declared_cell(5.8, 5.83)
    assert str(cell) == "5.8GB"
    assert cell.style == "dim"


def test_declared_cell_marks_undeclared_models_as_estimates() -> None:
    """No registry entry means the budget figure was guessed, not declared."""
    cell = declared_cell(None, 12.0)
    assert "est" in str(cell)


@pytest.mark.asyncio
async def test_models_panel_surfaces_declared_vs_measured() -> None:
    """The drift must be a figure on the panel, not a once-per-process log line.

    This is the case that hid in production: a 7.5 GB registry entry for a model
    that actually takes 5.8 GB, over-booking 1.7 GB of budget silently.
    """
    panel = ModelsPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        data = {
            "loaded_models": [
                {
                    "name": "qwen3-embedding:8b", "declared_vram_gb": 7.5,
                    "size_vram": int(5.8 * GB), "size_bytes": int(5.8 * GB),
                },
                {"name": "mystery:70b", "size_vram": 12 * GB, "size_bytes": 12 * GB},
            ],
            "current_model": "qwen3-embedding:8b",
        }
        tbl = app.panel.render_data(data)
        declared = [str(c) for c in tbl.columns[2]._cells]  # type: ignore[attr-defined]
        assert "7.5GB -1.7" in declared[0]
        assert "est" in declared[1]


# ---------------------------------------------------------------------------
# VRAMLedgerPanel tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vram_ledger_panel_empty_renders_no_data() -> None:
    """Empty ledger renders single ``(no data)`` row, no exception."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data({})
        assert tbl.row_count == 1


@pytest.mark.asyncio
async def test_vram_ledger_panel_full_payload() -> None:
    """Full payload with reservations renders Total / Safety / Allocated /
    Reserved / Available / Reserv# / Booked rows plus per-reservation lines."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_ledger_full())
        # 6 metric rows + Booked bar row + 2 reservation rows = 9
        assert tbl.row_count == 9
        cells_left = tbl.columns[0]._cells  # type: ignore[attr-defined]
        joined = " ".join(str(c) for c in cells_left)
        assert "Total" in joined
        assert "Booked" in joined
        assert "granite4.1" in joined or "granite4" in joined


@pytest.mark.asyncio
async def test_vram_ledger_panel_no_reservations() -> None:
    """A ledger with zero reservations still renders the bar."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        gb = 1024 * 1024 * 1024
        ledger = {
            "total_bytes": 24 * gb,
            "safety_margin_bytes": 2 * gb,
            "allocated_bytes": 0,
            "reserved_bytes": 0,
            "available_bytes": 22 * gb,
            "active_reservations": 0,
            "reservations": [],
        }
        tbl = app.panel.render_data(ledger)
        # 6 stat rows + usage bar; no reservation lines
        assert tbl.row_count == 7


@pytest.mark.asyncio
async def test_vram_ledger_panel_near_budget() -> None:
    """Near-budget ledger (>90% used) drives the red-bold bar branch."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        gb = 1024 * 1024 * 1024
        ledger = {
            "total_bytes": 24 * gb,
            "safety_margin_bytes": 2 * gb,
            "allocated_bytes": 18 * gb,
            "reserved_bytes": 4 * gb,
            "available_bytes": 0,
            "active_reservations": 1,
            "reservations": [
                {"model": "qwen3:14b", "vram_bytes": 18 * gb,
                 "age_seconds": 30.0, "committed": True},
            ],
        }
        tbl = app.panel.render_data(ledger)
        # Should render the booked bar; assert "Booked" appears.
        cells = tbl.columns[0]._cells  # type: ignore[attr-defined]
        joined = " ".join(str(c) for c in cells)
        assert "Booked" in joined


@pytest.mark.asyncio
async def test_vram_ledger_truncates_to_five_reservations() -> None:
    """Only the first five reservations are rendered."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        gb = 1024 * 1024 * 1024
        reservations = [
            {"model": f"m{i}:x", "vram_bytes": gb, "age_seconds": i * 1.0,
             "committed": (i % 2 == 0)}
            for i in range(8)
        ]
        ledger = {
            "total_bytes": 24 * gb,
            "safety_margin_bytes": 2 * gb,
            "allocated_bytes": 8 * gb,
            "reserved_bytes": 0,
            "available_bytes": 14 * gb,
            "active_reservations": 8,
            "reservations": reservations,
        }
        tbl = app.panel.render_data(ledger)
        # 6 stat + 1 usage + max 5 reservations = 12.
        assert tbl.row_count == 12
