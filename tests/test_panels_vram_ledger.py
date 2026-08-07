"""VRAMLedgerPanel: Measured + Δ rows and margin-excluded Usage bar (2026-06).

Mirrors the mounted-harness style of test_panels_gpu.py. The panel gains a
``measured_used_mb`` parameter (nvidia-smi physical VRAM) and renders a
``Measured`` row plus a ``Δ overhead`` row (= measured − allocated − reserved).
When the caller passes nothing, the panel falls back to ``app.vram_history``.
The Usage bar now excludes the safety margin from "used".
"""
from __future__ import annotations

import pytest
from textual.app import App, ComposeResult

from bastion.dashboard.panels_gpu import VRAMLedgerPanel
from bastion.dashboard.widgets import BastionPanel

GB = 1024 * 1024 * 1024


class _Harness(App[None]):
    def __init__(self, panel: BastionPanel) -> None:
        super().__init__()
        self.panel = panel

    def compose(self) -> ComposeResult:
        yield self.panel


class _HarnessWithHistory(_Harness):
    def __init__(self, panel: BastionPanel, history: list[float]) -> None:
        super().__init__(panel)
        self.vram_history = history


def _ledger() -> dict:
    return {
        "total_bytes": 32 * GB,
        "safety_margin_bytes": int(3.2 * GB),
        "allocated_bytes": 10 * GB,
        "reserved_bytes": 2 * GB,
        "available_bytes": int(16.8 * GB),
        "active_reservations": 0,
        "reservations": [],
    }


def _all_text(tbl) -> str:
    parts: list[str] = []
    for col in tbl.columns:
        parts.extend(str(c) for c in col._cells)  # type: ignore[attr-defined]
    return " ".join(parts)


@pytest.mark.asyncio
async def test_measured_and_delta_rows_present() -> None:
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        # measured 18 GB; tracked = 10 + 2 = 12 GB; Δ = +6.0 GB
        tbl = app.panel.render_data(_ledger(), measured_used_mb=18 * 1024)
        text = _all_text(tbl)
        assert "Measured" in text
        assert "18.0GB" in text
        assert "Δ overhead" in text
        assert "+6.0GB" in text


@pytest.mark.asyncio
async def test_positive_delta_is_labelled_unledgered() -> None:
    """More resident than booked: compositor, CUDA context, KV-cache growth."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        # measured 18 GB vs tracked 12 GB
        tbl = app.panel.render_data(_ledger(), measured_used_mb=18 * 1024)
        text = _all_text(tbl)
        assert "+6.0GB" in text
        assert "unledgered" in text
        assert "over-booked" not in text


@pytest.mark.asyncio
async def test_negative_delta_is_labelled_over_booked() -> None:
    """Fewer bytes resident than booked — the ledger over-estimated.

    'unledgered' is the wrong word in this direction: nothing is unaccounted
    for, the reservations were simply too large (typically an undeclared model
    taking gpu.default_vram_estimate_gb).
    """
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        # measured 8 GB vs tracked 12 GB -> Δ = -4.0 GB
        tbl = app.panel.render_data(_ledger(), measured_used_mb=8 * 1024)
        text = _all_text(tbl)
        assert "-4.0GB" in text
        assert "over-booked" in text
        assert "unledgered" not in text


@pytest.mark.asyncio
async def test_rows_absent_without_measured() -> None:
    panel = VRAMLedgerPanel()
    app = _Harness(panel)  # no vram_history on this app
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_ledger(), measured_used_mb=None)
        text = _all_text(tbl)
        assert "Measured" not in text
        assert "Δ overhead" not in text


@pytest.mark.asyncio
async def test_usage_excludes_safety_margin() -> None:
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_ledger(), measured_used_mb=None)
        text = _all_text(tbl)
        # used = allocated + reserved = 12/32 = 38% (NOT 47% with the margin)
        assert "38%" in text
        assert "47%" not in text


@pytest.mark.asyncio
async def test_falls_back_to_app_vram_history() -> None:
    panel = VRAMLedgerPanel()
    app = _HarnessWithHistory(panel, history=[18 * 1024])  # 18 GB in MB
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_ledger())  # measured_used_mb omitted
        text = _all_text(tbl)
        assert "Measured" in text
        assert "18.0GB" in text
        assert "+6.0GB" in text


@pytest.mark.asyncio
async def test_negative_delta_renders_signed() -> None:
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        # measured 10 GB < tracked 12 GB → Δ = -2.0 GB (estimates running high)
        tbl = app.panel.render_data(_ledger(), measured_used_mb=10 * 1024)
        text = _all_text(tbl)
        assert "-2.0GB" in text


@pytest.mark.asyncio
async def test_safety_margin_renders_in_gb() -> None:
    """Safety was the only MB row in a panel of GB rows.

    "3277MB" among "32.0GB"/"10.0GB" reads as a different quantity rather than
    the same quantity in a different unit.
    """
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_ledger(), measured_used_mb=None)
        text = _all_text(tbl)
        assert "3.2GB" in text
        assert "3277MB" not in text


@pytest.mark.asyncio
async def test_bar_is_labelled_booked_not_usage() -> None:
    """The bar is the ledger's bookings, not the GPU's utilization.

    Labelling it "Usage" invited it to be read against the GPU panel's
    measured-vs-total figure, which it will routinely contradict.
    """
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(_ledger(), measured_used_mb=None)
        text = _all_text(tbl)
        assert "Booked" in text
        assert "Usage" not in text


@pytest.mark.asyncio
async def test_unledgered_residency_is_shaded_on_the_bar() -> None:
    """A resident-but-unbooked model must not leave the bar reading empty.

    The failure this guards: nothing booked, a model physically resident, and a
    bar showing 0% — indistinguishable from an idle GPU.
    """
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    ledger = _ledger()
    ledger["allocated_bytes"] = 0
    ledger["reserved_bytes"] = 0
    async with app.run_test() as pilot:
        await pilot.pause()
        # Nothing booked, 8 GB physically resident on a 32 GB card.
        tbl = app.panel.render_data(ledger, measured_used_mb=8 * 1024)
        text = _all_text(tbl)
        assert "0% of 32.0GB" in text  # the booked figure is still honest
        assert "▒" in text  # ...but the bar is not empty
        assert "+8.0GB" in text
        assert "unledgered" in text


@pytest.mark.asyncio
async def test_no_shading_when_ledger_over_books() -> None:
    """Over-booked is the other direction — there is no unledgered remainder."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        # measured 8 GB < booked 12 GB
        tbl = app.panel.render_data(_ledger(), measured_used_mb=8 * 1024)
        text = _all_text(tbl)
        assert "▒" not in text
        assert "over-booked" in text


# ---------------------------------------------------------------------------
# Splitting the gap: ledger-vs-Ollama and Ollama-vs-hardware are independent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gap_splits_into_booking_and_outside_rows() -> None:
    """With a residency figure, the net Δ is replaced by its two halves."""
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        # booked 12 GB, Ollama holds 8 GB, card reports 10 GB.
        tbl = app.panel.render_data(
            _ledger(), measured_used_mb=10 * 1024, ollama_resident_gb=8.0
        )
        text = _all_text(tbl)
        assert "8.0GB (resident models)" in text
        assert "+4.0GB (over-booked vs Ollama)" in text
        assert "+2.0GB (non-Ollama procs)" in text
        assert "Δ overhead" not in text  # the net figure is gone


@pytest.mark.asyncio
async def test_cancelling_errors_are_no_longer_hidden() -> None:
    """The production case this split exists for.

    A ledger over-booking by 1.7 GB against 1.5 GB of VRAM held outside Ollama
    nets to −0.2 GB. Shown as one number it reads as a rounding artifact; shown
    as two it is visibly two unrelated ~1.6 GB errors.
    """
    ledger = _ledger()
    ledger["allocated_bytes"] = int(7.5 * GB)
    ledger["reserved_bytes"] = 0
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(
            ledger, measured_used_mb=7.3 * 1024, ollama_resident_gb=5.8
        )
        text = _all_text(tbl)
        assert "+1.7GB (over-booked vs Ollama)" in text
        assert "+1.5GB (non-Ollama procs)" in text
        assert "0.2GB" not in text  # the misleading net must not appear


@pytest.mark.asyncio
async def test_zero_delta_reads_as_agreement_not_over_booking() -> None:
    """An idle broker must not permanently accuse itself of over-booking.

    With nothing resident, booked − Ollama is exactly zero. Rendered through a
    two-way sign test that treats ">= 0" as over-booked, the row read
    "+0.0GB (over-booked vs Ollama)" forever — an error the reader cannot see
    in the number, because there isn't one.
    """
    ledger = _ledger()
    ledger["allocated_bytes"] = 0
    ledger["reserved_bytes"] = 0
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Nothing loaded; 1.4 GB of compositor/CUDA context on the card.
        tbl = app.panel.render_data(
            ledger, measured_used_mb=1.4 * 1024, ollama_resident_gb=0.0
        )
        text = _all_text(tbl)
        assert "0.0GB (matches Ollama)" in text
        assert "over-booked" not in text
        # ...while the genuinely non-zero half still reports normally.
        assert "+1.4GB (non-Ollama procs)" in text


@pytest.mark.asyncio
async def test_under_booking_is_flagged_loudly() -> None:
    """Booking less than Ollama holds is the over-commit direction."""
    ledger = _ledger()
    ledger["allocated_bytes"] = 5 * GB
    ledger["reserved_bytes"] = 0
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(
            ledger, measured_used_mb=10 * 1024, ollama_resident_gb=9.0
        )
        text = _all_text(tbl)
        assert "-4.0GB (UNDER-booked vs Ollama)" in text


@pytest.mark.asyncio
async def test_falls_back_to_net_delta_without_a_residency_figure() -> None:
    """During an /api/ps outage we cannot split — and must not invent a zero.

    Treating "unknown" as 0 GB resident would render the whole measured figure
    as non-Ollama VRAM, which is a confident lie rather than a missing number.
    """
    panel = VRAMLedgerPanel()
    app = _Harness(panel)
    async with app.run_test() as pilot:
        await pilot.pause()
        tbl = app.panel.render_data(
            _ledger(), measured_used_mb=10 * 1024, ollama_resident_gb=None
        )
        text = _all_text(tbl)
        assert "Δ overhead" in text
        assert "-2.0GB" in text
        assert "non-Ollama procs" not in text


# ---------------------------------------------------------------------------
# Δ booking tolerance — derived from the ledger's true-up policy
# ---------------------------------------------------------------------------


class TestBookingTrueUpTolerance:
    """reconcile() leaves any per-model booking within VRAM_TRUE_UP_MIN_BYTES
    of Ollama's measured size uncorrected. With N models resident the ledger
    total can legitimately sit up to N x that from Ollama's total, so the panel
    must not report that band as an error it is the ledger's policy to allow.
    """

    @staticmethod
    def _ledger(models: dict[str, float], allocated_gb: float) -> dict:
        GIB = 1024 ** 3
        return {
            "total_bytes": int(32 * GIB),
            "safety_margin_bytes": int(3.2 * GIB),
            "allocated_bytes": int(allocated_gb * GIB),
            "reserved_bytes": 0,
            "available_bytes": int(17.5 * GIB),
            "active_reservations": 0,
            "model_allocations": {
                name: int(gb * GIB) for name, gb in models.items()
            },
        }

    def _booking_row(self, ledger: dict, ollama_gb: float, measured_mb: float) -> str:
        """Rendered panel text. The Δ booking captions are unique to that row,
        so matching against the whole table cannot collide with another."""
        panel = VRAMLedgerPanel()
        table = panel.render_data(
            ledger, measured_used_mb=measured_mb, ollama_resident_gb=ollama_gb
        )
        return _all_text(table)

    def test_sub_tolerance_gap_across_three_models_is_not_flagged(self) -> None:
        """The demo capture: 2.2 + 2.8 + 4.8 booked against 9.9 resident.

        0.1 GB under three models' 64 MB each — inside policy, so it must not
        render as a red UNDER-booking.
        """
        ledger = self._ledger(
            {"granite4.1:3b": 2.2, "nuextract:latest": 2.8, "llama3.1:8b": 4.8},
            allocated_gb=9.8,
        )
        row = self._booking_row(ledger, ollama_gb=9.9, measured_mb=13.6 * 1024)
        assert "UNDER-booked" not in row
        # The real figure is still shown — rounding it away would be its own
        # dishonesty; only the styling and the caption change.
        assert "-0.1GB (within true-up tolerance)" in row

    def test_gap_beyond_the_derived_tolerance_is_still_flagged(self) -> None:
        """One model, 0.5 GB under — well past 64 MB. Still an error."""
        ledger = self._ledger({"llama3.1:8b": 4.8}, allocated_gb=4.8)
        row = self._booking_row(ledger, ollama_gb=5.3, measured_mb=7.0 * 1024)
        assert "UNDER-booked" in row

    def test_tolerance_scales_with_resident_model_count(self) -> None:
        """A gap tolerated at four models is an error at one.

        Guards the derivation itself: a flat floor would treat both the same.
        """
        gap_gb = 0.2  # > 1x64MB, < 4x64MB

        one = self._ledger({"a": 4.0}, allocated_gb=4.0)
        assert "UNDER-booked" in self._booking_row(
            one, ollama_gb=4.0 + gap_gb, measured_mb=6.0 * 1024
        )

        four = self._ledger(
            {"a": 4.0, "b": 4.0, "c": 4.0, "d": 4.0}, allocated_gb=16.0
        )
        assert "UNDER-booked" not in self._booking_row(
            four, ollama_gb=16.0 + gap_gb, measured_mb=18.0 * 1024
        )

    def test_exact_agreement_still_reads_as_a_match(self) -> None:
        ledger = self._ledger({"a": 4.0, "b": 4.0}, allocated_gb=8.0)
        row = self._booking_row(ledger, ollama_gb=8.0, measured_mb=9.5 * 1024)
        assert "matches Ollama" in row
