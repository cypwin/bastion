"""The fan modal's auto-trigger detail line must wrap, not clip.

With auto-trigger ON the label reads

    Auto-trigger: ON (CPU 60→30 70→50 80→90 85+→100, GPU-safe floor; now auto)

which is 74 cells. ``#fan-dialog`` is ``width: 60`` with a thick border (1 each
side) and ``padding: 1 2`` (2 each side), leaving 54 cells of content. Textual's
``Label`` defaults to ``width: auto``, so the widget sized itself to the text
and the overflow was clipped by the dialog rather than wrapped — the line ended
mid-word at "GPU-s", hiding both the safety floor and the currently applied
speed. The screen documenting the thresholds was the one screen that would not
show them.

Asserted structurally (displayable cells >= text cells) rather than against a
fixed height, so the test still holds if the wording or the dialog width
changes.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from textual.app import App
from textual.widgets import Label

from bastion.dashboard.modals import FanControlModal


class _AutoFanHarness(App[Any]):
    """Harness with auto-trigger ON — the state that produces the long line."""

    def __init__(self) -> None:
        super().__init__()
        self._auto_fan_enabled = True
        self._auto_fan_speed = None
        self.result: Any = None

    def on_mount(self) -> None:
        self.push_screen(FanControlModal(), callback=lambda v: setattr(self, "result", v))


def _auto_detail_label(modal: FanControlModal) -> Label:
    for label in modal.query(Label):
        if str(label.content).startswith("Auto-trigger:"):
            return label
    raise AssertionError("auto-trigger detail label not found")


@pytest.mark.asyncio
async def test_auto_trigger_detail_wraps_instead_of_clipping() -> None:
    with patch("bastion.dashboard.modals.fan_control_available", return_value=True):
        app = _AutoFanHarness()
        async with app.run_test() as pilot:
            await pilot.pause()
            modal = next(
                s for s in app.screen_stack if isinstance(s, FanControlModal)
            )
            label = _auto_detail_label(modal)
            text = str(label.content)
            dialog_width = modal.query_one("#fan-dialog").content_size.width

            # The line is genuinely too long for one row of the dialog — if
            # this stops being true the regression this guards cannot occur.
            assert len(text) > dialog_width

            # A width: auto Label sizes itself to the text and lets the dialog
            # clip the overflow, so the giveaway is the label claiming to be
            # wider than the box it sits in.
            assert label.size.width <= dialog_width, (
                f"label overflows its dialog: {label.size.width} cells wide "
                f"inside {dialog_width} cells — the tail is clipped, not wrapped"
            )

            displayable = label.size.width * label.size.height
            assert displayable >= len(text), (
                f"label clipped: {len(text)} cells of text in "
                f"{label.size.width}x{label.size.height} = {displayable} cells"
            )


@pytest.mark.asyncio
async def test_auto_trigger_detail_keeps_its_tail() -> None:
    """The applied speed and the GPU-safe floor are the operative details."""
    with patch("bastion.dashboard.modals.fan_control_available", return_value=True):
        app = _AutoFanHarness()
        async with app.run_test() as pilot:
            await pilot.pause()
            modal = next(
                s for s in app.screen_stack if isinstance(s, FanControlModal)
            )
            text = str(_auto_detail_label(modal).content)

    assert "GPU-safe floor" in text
    assert text.rstrip().endswith(")")


@pytest.mark.asyncio
async def test_auto_trigger_detail_says_when_a_hand_pick_is_the_floor() -> None:
    """A hand-picked speed is the curve's minimum; the dialog must say so."""
    with patch("bastion.dashboard.modals.fan_control_available", return_value=True):
        app = _AutoFanHarness()
        app._manual_fan_speed = "90"
        async with app.run_test() as pilot:
            await pilot.pause()
            modal = next(
                s for s in app.screen_stack if isinstance(s, FanControlModal)
            )
            text = str(_auto_detail_label(modal).content)

    assert "90% minimum" in text
