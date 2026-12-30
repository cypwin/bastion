"""System-level dashboard panels: Temperature, Memory, CPU, Network."""
from __future__ import annotations

from typing import Any

from rich.table import Table
from rich.text import Text

from bastion.dashboard.helpers import (
    core_char,
    get_rate,
    sparkline,
    temp_color,
    usage_color,
)
from bastion.dashboard.widgets import BastionPanel
from bastion.programs import REST, Program, cells

# Drawn like the GPU panel, without a "Metric / Value" heading and an inner frame. That
# is four rows per panel, and the alerts share this column.
_PLAIN: dict[str, Any] = {"show_header": False, "show_edge": False, "pad_edge": False}

# Where the scale of the network trends ends: a gigabit line.
_NETWORK_TOP_BYTES_S = 125e6


class TemperaturePanel(BastionPanel):
    """Displays CPU, NVMe, and GPU temperatures with status indicators."""

    def render_data(
        self,
        cpu_temp: int | None = None,
        nvme_temps: list[int] | None = None,
        gpu_temp: int | None = None,
        gpu_ceiling_c: float | None = None,
    ) -> Table:
        """*gpu_ceiling_c* is the broker's heat limit. Without it the GPU gets no verdict."""
        table = Table(title="Temperatures", expand=True, **_PLAIN)
        table.add_column("Component", style="cyan")
        table.add_column("Temp", justify="right")
        table.add_column("Status", width=3)

        has_any = False

        if cpu_temp is not None:
            has_any = True
            if cpu_temp >= 90:
                style, status = "red bold", "!"
            elif cpu_temp >= 75:
                style, status = "yellow", "?"
            else:
                style, status = "green", "ok"
            table.add_row("CPU", f"[{style}]{cpu_temp}\u00b0C[/]", f"[{style}]{status}[/]")

        if nvme_temps:
            has_any = True
            for i, t in enumerate(nvme_temps):
                if t >= 75:
                    style, status = "red bold", "!"
                elif t >= 60:
                    style, status = "yellow", "?"
                else:
                    style, status = "green", "ok"
                label = f"NVMe{i}" if len(nvme_temps) > 1 else "NVMe"
                table.add_row(label, f"[{style}]{t}\u00b0C[/]", f"[{style}]{status}[/]")

        if gpu_temp is not None:
            has_any = True
            style = temp_color(gpu_temp, gpu_ceiling_c) or "white"
            status = {"green": "ok", "yellow": "?", "red bold": "!"}.get(style, "")
            table.add_row("GPU", f"[{style}]{gpu_temp}\u00b0C[/]", f"[{style}]{status}[/]")

        if not has_any:
            table.add_row("[dim](no sensors)[/]", "", "")

        return table


class MemoryPanel(BastionPanel):
    """Displays RAM and swap usage."""

    def render_data(self, mem: dict | None = None) -> Table:
        table = Table(title="Memory", expand=True, **_PLAIN)
        table.add_column("Metric", style="cyan")
        table.add_column("Value", justify="right")

        if mem is None:
            table.add_row("[dim]no data[/]", "")
            return table

        used = mem.get("used_gb", 0.0)
        total = mem.get("total_gb", 0.0)
        available = mem.get("available_gb", 0.0)
        pct = (used / total * 100) if total > 0 else 0.0
        color = usage_color(pct)

        table.add_row("RAM", f"[{color}]{used:.1f} / {total:.1f} GB ({pct:.0f}%)[/]")
        table.add_row("Available", f"[{color}]{available:.1f} GB[/]")

        swap = mem.get("swap_used_gb", 0.0)
        if swap > 0.01:
            swap_total = mem.get("swap_total_gb", 0.0)
            swap_pct = (swap / swap_total * 100) if swap_total > 0 else 0.0
            swap_color = usage_color(swap_pct)
            table.add_row(
                "Swap", f"[{swap_color}]{swap:.1f} / {swap_total:.1f} GB[/]"
            )

        return table


class CPUPanel(BastionPanel):
    """Displays CPU usage, load average, frequency, per-core map, and the top programs."""

    _MOST_PROGRAMS = 5

    def render_data(
        self,
        cpu_data: dict,
        cpu_history: list[float] | None = None,
        programs: list[Program] | None = None,
    ) -> Table:
        table = Table(title=Text("CPU / Programs  [c] for all"), expand=True, **_PLAIN)
        table.add_column("Metric", style="cyan")
        table.add_column("Value", justify="right", ratio=1)

        # Overall CPU %
        overall = cpu_data.get("overall_pct", 0.0)
        color = usage_color(overall)
        trend = f" {sparkline(cpu_history, 100.0, width=self.trend_width)}" if cpu_history else ""
        table.add_row("CPU", f"[{color}]{overall:.1f}%[/]{trend}")

        # Load average
        load = cpu_data.get("load_avg")
        if load and len(load) >= 3:
            table.add_row("Load", f"{load[0]:.2f}  {load[1]:.2f}  {load[2]:.2f}")

        # Frequency
        freq = cpu_data.get("freq_mhz")
        if freq is not None:
            table.add_row("Freq", f"{freq:.0f} MHz")

        # Per-core visualization
        per_core = cpu_data.get("per_core")
        if per_core:
            cores_text = Text()
            for pct in per_core:
                ch, style = core_char(pct)
                cores_text.append(ch, style=style)
            table.add_row("Cores", cores_text)

        # The top programs. Until there are two readings nobody has a rate, and a list in
        # any order would look like one.
        busiest = [one for one in programs or [] if one.cores is not None and one.name != REST]
        longest = 12 if self.is_narrow else 18
        for one in busiest[: self._MOST_PROGRAMS]:
            name, who, cores, ram, _card, _time = cells(one)
            if len(name) > longest:
                name = name[: longest - 1] + "\u2026"
            figures = f"{cores} cores  {ram:>8}  {who:>9}"
            if self.is_narrow:
                figures = f"{cores} cores {ram:>7}"
            table.add_row(Text(f"  {name}"), figures)  # Text: a name may read as markup

        return table


class NetworkPanel(BastionPanel):
    """Displays network throughput and totals."""

    def render_data(
        self,
        net_data: dict,
        recv_history: list[float] | None = None,
        sent_history: list[float] | None = None,
    ) -> Table:
        table = Table(title="Network", expand=True, **_PLAIN)
        table.add_column("Metric", style="cyan")
        table.add_column("Value", justify="right")

        # Download rate
        recv_rate = net_data.get("recv_bytes_sec", 0.0)
        width = self.trend_width
        recv = sparkline(recv_history or [], _NETWORK_TOP_BYTES_S, width=width)
        recv_trend = f" {recv}" if recv else ""
        table.add_row(
            "Down", f"[green]{get_rate(recv_rate)}[/]{recv_trend}"
        )

        # Upload rate
        sent_rate = net_data.get("sent_bytes_sec", 0.0)
        sent = sparkline(sent_history or [], _NETWORK_TOP_BYTES_S, width=width)
        sent_trend = f" {sent}" if sent else ""
        table.add_row(
            "Up", f"[green]{get_rate(sent_rate)}[/]{sent_trend}"
        )

        # Totals
        total_recv = net_data.get("total_recv_bytes", 0.0)
        total_sent = net_data.get("total_sent_bytes", 0.0)
        recv_gb = total_recv / (1024 * 1024 * 1024)
        sent_gb = total_sent / (1024 * 1024 * 1024)
        table.add_row("Total D/U", f"{recv_gb:.2f} / {sent_gb:.2f} GB")

        return table
