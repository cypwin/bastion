"""Status bar widgets -- the verdict on top, the figures, the limits and the keys."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from rich.text import Text
from textual.widgets import Static

from bastion.dashboard.helpers import figure, over, temp_color
from bastion.dashboard.panels_gpu import models_gb, over_budget_gb
from bastion.dashboard.verdict import Verdict


class SafetyLimitsBar(Static):
    """Always-visible line with the broker's own limits, then the key hints.

    The limits come from ``/broker/status``. Until the first answer the line says
    they are unknown: a built-in figure would be wrong on most machines.
    """

    def __init__(
        self,
        max_vram_gb: float | None = None,
        max_temp_c: float | None = None,
        max_power_w: float | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._max_vram_gb: float | None = max_vram_gb
        self._max_temp_c: float | None = max_temp_c
        self._max_power_w: float | None = max_power_w

    def update_limits(
        self,
        max_vram_gb: float | None,
        max_temp_c: float | None,
        max_power_w: float | None = None,
    ) -> None:
        """Update threshold values.  ``None`` or zero leaves unchanged."""
        before = (self._max_vram_gb, self._max_temp_c, self._max_power_w)
        vram, temp, power = figure(max_vram_gb), figure(max_temp_c), figure(max_power_w)
        if vram is not None and vram > 0:
            self._max_vram_gb = vram
        if temp is not None and temp > 0:
            self._max_temp_c = temp
        if power is not None and power > 0:
            self._max_power_w = power
        if (self._max_vram_gb, self._max_temp_c, self._max_power_w) != before and self.is_attached:
            self.refresh(layout=True)  # the new text may need another line

    def render(self) -> Text:  # type: ignore[override]
        """Return the limits and the key binding reminder."""
        vram = "unknown" if self._max_vram_gb is None else f"{self._max_vram_gb:.1f}GB for models"
        gpu = [
            *([] if self._max_temp_c is None else [f"{self._max_temp_c:.0f}\u00b0C"]),
            *([] if self._max_power_w is None else [f"{self._max_power_w:.0f}W"]),
        ]
        rest = f"{' and '.join(gpu)}, above it work is held" if gpu else "unknown"
        line = Text(f"Limits: VRAM {vram} | GPU {rest}\n", style="dim")
        line.append(
            "[h]elp [q]uit [r]efresh [c]pu-programs [1]compact [2]standard [3]full"
            " [t] more panels [p]reload [u]nload [f]an [d]rain [s]vc-restart [g]pu-kill",
            style="dim italic",
        )
        return line


class StatusBar(Static):
    """The top line: whether work flows, and why not. Below it the figures of the moment."""

    def render_status(
        self,
        verdict: Verdict,
        data: dict[str, Any] | None = None,
        stale: bool = False,
        last_ok_time: str | None = None,
        layout_mode: str = "standard",
    ) -> Text:
        """The *verdict*, then what *data* says, or nothing below it before the first answer."""
        line = Text()
        line.append(" BASTION ", style="bold white on dark_blue")
        line.append(" ")
        line.append(f" {verdict.shape} {verdict.word} ", style=verdict.style)
        line.append(f" {verdict.reason}")
        now = datetime.now().strftime("%H:%M:%S")
        if data is None:
            line.append(f"  {now}", style="dim")
            return line

        line = self._three_lines_of(line)
        line.append("\n")
        if stale:
            line.append(" STALE ", style="bold white on red")
            line.append(f" from {last_ok_time or 'an unknown time'} | ")
        gpu = data.get("gpu", {})
        heat, watts = figure(gpu.get("temperature_c")), figure(gpu.get("power_draw_watts"))
        if heat is None:
            line.append("GPU: no reading", style="dim")
        else:
            color = temp_color(heat, data.get("max_temperature_c"))
            line.append(f"GPU: {heat:.0f}\u00b0C", style=color)
        if watts is not None:
            hot = over(watts, data.get("max_power_watts"))
            line.append(f" {watts:.0f}W", style="red bold" if hot else "")
        budget = figure(data.get("max_vram_gb"))
        held = models_gb(data)
        shown = "unknown" if held is None else f"{held:.1f}GB"
        of_budget = "" if budget is None else f" of {budget:.1f}GB"
        color = "red bold" if over_budget_gb(data) else ""
        line.append(" | ")
        line.append(f"Models: {shown}{of_budget}", style=color)
        line.append(f" | Queue: {data.get('queue_depth', 0)}")
        if not stale:  # the time of the figures counts then, and the line is long enough
            line.append(f" | [{layout_mode}]", style="dim italic")
            line.append(f" {now}", style="dim")
        return line

    def _three_lines_of(self, line: Text) -> Text:
        """*line*, cut where the bar's fourth and last line would begin: the figures need it."""
        width = self.size.width
        if not width:  # not on the screen yet
            return line
        lines = line.wrap(self.app.console, width)
        if len(lines) <= 3:
            return line
        lines[2].truncate(width - 1)
        lines[2].rstrip()
        lines[2].append("…")
        return Text("\n").join(lines[:3])
