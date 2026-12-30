"""GPU, models, and VRAM ledger panels."""
from __future__ import annotations

from typing import Any

from rich.table import Table
from rich.text import Text

from bastion.dashboard.helpers import (
    figure,
    format_bytes_gb,
    format_bytes_mb,
    over,
    sparkline,
    temp_color,
    vram_bar,
)
from bastion.dashboard.widgets import BastionPanel
from bastion.machine_warnings import in_ram
from bastion.modelname import model_key
from bastion.vram import VRAM_TRUE_UP_MIN_BYTES


def unsafe_words(data: dict[str, Any], health: dict[str, Any] | None = None) -> str:
    """The figure that is over its limit, and the limit; "" when nobody can name one.

    Heat and power are compared here, in the order the broker compares them, because the
    status sends figure and limit together. For the rest, and for a broker that does not
    send its power limit, ``/broker/health`` gives the reason in words.
    """
    gpu = data.get("gpu") or {}
    heat, watts = gpu.get("temperature_c"), gpu.get("power_draw_watts")
    if over(heat, data.get("max_temperature_c")):
        return f"{heat:.0f}\u00b0C, limit {data['max_temperature_c']:.0f}\u00b0C"
    if over(watts, data.get("max_power_watts")):
        return f"{watts:.0f} W, limit {data['max_power_watts']:.0f} W"
    health = health or {}
    if health.get("healthy") is False and health.get("scheduler_state") != "draining":
        return str(health.get("reason") or "")
    return ""


def _safety_text(data: dict[str, Any], health: dict[str, Any] | None = None) -> Text:
    """The GPU safety verdict from ``/broker/status``, never better than it is.

    ``gpu_is_safe`` is true, false, or null while the card can't be read, and
    ``gpu_state`` says which kind of reading is behind it. With neither field
    there is nothing to vouch for, so the row says so.
    """
    if data.get("gpu_state") == "unknown":
        reason = data.get("gpu_state_reason")
        return Text(f"UNKNOWN: {reason}" if reason else "UNKNOWN", style="yellow bold")
    safe = data.get("gpu_is_safe")
    if safe is None:
        return Text("no data", style="dim")
    if not safe:
        words = unsafe_words(data, health)
        return Text(f"UNSAFE: {words}" if words else "UNSAFE", style="red bold")
    if data.get("gpu_state") == "unmonitored":
        return Text("not monitored", style="dim")
    return Text("OK", style="green bold")


class GPUPanel(BastionPanel):
    """The card's memory and power, and the safety verdict with its cause."""

    def render_data(
        self,
        data: dict[str, Any],
        power_history: list[float] | None = None,
        health: dict[str, Any] | None = None,
    ) -> Table:
        gpu = data.get("gpu", {})
        temp = gpu.get("temperature_c")
        used = gpu.get("vram_used_mb")
        total = gpu.get("vram_total_mb")
        power = gpu.get("power_draw_watts")
        heat_limit = data.get("max_temperature_c")
        power_limit = data.get("max_power_watts")

        # Every figure here is about one card. Say so where there are more.
        others = (figure(gpu.get("cards_found")) or 1) - 1
        title = f"GPU card {figure(gpu.get('gpu_index')) or 0:.0f} ({others:.0f} more, not watched)"
        title = title if others else "GPU"
        table = Table(title=title, expand=True, show_header=False, show_edge=False, pad_edge=False)
        table.add_column("key", style="bold", width=8)
        table.add_column("value")

        # No numeric Temp row: TemperaturePanel sits directly above this one and
        # owns the GPU temperature, so printing it here showed the same reading
        # twice on a single screen. The sparkline below stays \u2014 trend is not
        # duplicated anywhere, and it reads as history for the figure above.
        table.add_row("VRAM", vram_bar(used, total, width=8 if self.is_narrow else 16))
        if power is None:
            table.add_row("Power", "n/a")
        else:
            of_limit = f" of {power_limit:.0f}W" if figure(power_limit) is not None else ""
            table.add_row("Power", Text(
                f"{power:.0f}W{of_limit}", style="red bold" if over(power, power_limit) else "",
            ))
        table.add_row("Safety", _safety_text(data, health))

        # Each trend runs up to its own limit, so a bar that is half full is half way.
        app = self.app
        trends: list[tuple[str, list[float], float | None, float, str]] = [
            ("VRAM", list(getattr(app, "vram_history", ())), figure(total), 0.0, "cyan"),
            ("Temp", list(getattr(app, "temp_history", ())), figure(heat_limit), 20.0,
             temp_color(temp, heat_limit)),
            ("Power", list(power_history or ()), figure(power_limit), 0.0, "cyan"),
        ]
        for label, history, top, bottom, style in trends:
            if line := sparkline(history, top, bottom=bottom):
                table.add_row(f"{label:<5} \u2581\u2582", Text(line, style=style))

        return table


# Below this, a declared/measured gap is rounding rather than drift worth
# drawing the eye to.
DECLARED_DRIFT_MIN_GB = 0.1

# A ledger delta smaller than this renders as "0.0GB" at one decimal place.
# Captioning that as over- or under-booking accuses the ledger of an error the
# reader cannot see in the number — at idle, with nothing resident, every delta
# is exactly zero and the row would permanently read "over-booked".
LEDGER_DELTA_NOISE_BYTES = int(0.05 * (1024 ** 3))


def delta_text(
    delta: int,
    *,
    positive: str,
    positive_style: str,
    negative: str,
    negative_style: str,
    zero: str,
    zero_style: str,
    tolerance: int = 0,
    tolerated: str | None = None,
    tolerated_style: str = "dim",
) -> Text:
    """Render a signed ledger delta with a caption that matches its sign.

    Three-way rather than two-way on sign: a delta of zero is agreement between
    two figures, which is a different statement from a small discrepancy in
    either direction, and the caption has to say so.

    ``tolerance`` adds a fourth state for a gap the ledger has deliberately
    chosen not to close. The real figure is still shown — rounding it away
    would be its own dishonesty — but it is styled as unremarkable rather than
    as an error, because it is the documented behaviour of the component the
    row is reporting on.
    """
    if abs(delta) < LEDGER_DELTA_NOISE_BYTES:
        return Text(f"{format_bytes_gb(0)} ({zero})", style=zero_style)
    if tolerated is not None and abs(delta) < tolerance:
        sign = "+" if delta > 0 else "-"
        return Text(
            f"{sign}{format_bytes_gb(abs(delta))} ({tolerated})",
            style=tolerated_style,
        )
    if delta > 0:
        return Text(f"+{format_bytes_gb(delta)} ({positive})", style=positive_style)
    return Text(f"-{format_bytes_gb(abs(delta))} ({negative})", style=negative_style)


def declared_cell(declared_gb: float | None, measured_gb: float | None) -> Text:
    """Render a model's broker.yaml size beside what Ollama actually measured.

    *measured_gb* is the model's whole size, wherever it sits: what is declared is the
    cost of the whole model, so a part in RAM is no drift. ``None``: no figure to compare.

    An undeclared model shows ``(est)``: its budget figure came from the on-disk
    size or ``default_vram_estimate_gb``, not from a registry entry, so there is
    no declared value to disagree with. A declared model shows its yaml figure,
    annotated with the signed gap once the two diverge enough to matter.

    The sign carries the whole meaning. Measured ABOVE declared is the dangerous
    direction — the ledger books less than the card gives up, so admission can
    approve a load that does not fit. Measured BELOW declared only wastes
    budget, holding back VRAM that other models could have used.
    """
    if declared_gb is None:
        return Text("(est)", style="dim")
    delta = 0.0 if measured_gb is None else measured_gb - declared_gb
    if abs(delta) < DECLARED_DRIFT_MIN_GB:
        return Text(f"{declared_gb:.1f}GB", style="dim")
    sign = "+" if delta > 0 else "-"
    style = "red" if delta > 0 else "magenta"
    return Text(f"{declared_gb:.1f}GB {sign}{abs(delta):.1f}", style=style)


def on_card_gb(models: list[dict[str, Any]]) -> float | None:
    """What these models hold on the card, or ``None`` when Ollama left a figure out.

    Not the sum of ``vram_gb``: for a model that runs from RAM that is what admission
    books for it, which would blame Ollama for memory the card never gave up.
    """
    sizes = [_in_gb(m.get("size_vram")) for m in models]
    if None in sizes:
        return None
    return sum(size for size in sizes if size)


def models_gb(status: dict[str, Any]) -> float | None:
    """What the loaded models hold on the card, ``None`` when Ollama does not say."""
    if status.get("vram_state") == "unknown" or "loaded_models" not in status:
        return None
    return on_card_gb(status["loaded_models"] or [])


def over_budget_gb(status: dict[str, Any]) -> float:
    """How far the models are over the models' budget, 0.0 when they are not.

    The ledger leaves a booking alone that is off by less than its true-up limit, so that
    much for each model is a normal day.
    """
    held, budget = models_gb(status), figure(status.get("max_vram_gb"))
    if held is None or not budget:
        return 0.0
    spare = len(status["loaded_models"] or []) * VRAM_TRUE_UP_MIN_BYTES / 1024**3
    return held - budget if held > budget + spare else 0.0


def _in_gb(size: Any) -> float | None:
    """A size in bytes as GB, or ``None`` when it is no figure."""
    if isinstance(size, bool) or not isinstance(size, (int, float)):
        return None
    return size / 1024**3


class ModelsPanel(BastionPanel):
    """Currently loaded models in Ollama, with declared-vs-measured drift."""

    def render_data(self, data: dict[str, Any]) -> Table:
        loaded = data.get("loaded_models", [])
        current = data.get("current_model")

        table = Table(title="Models Loaded", expand=True, show_edge=False, pad_edge=False)
        table.add_column("Model", ratio=1)
        table.add_column("VRAM", justify="right")
        # What broker.yaml claims this model costs. Without it the panel shows
        # the measured size alone, and a stale registry entry — which skews
        # every admission decision made while the model is resident — is
        # visible only in a log line emitted once per process.
        table.add_column("Declared", justify="right")

        # The exact model. Its family is not enough: qwen3:8b is not qwen3:14b.
        active = model_key(current) if current else None
        if data.get("vram_state") == "unknown":
            # The list is empty then because Ollama gave no answer, not because none is loaded.
            table.add_row(Text("unknown: Ollama is not answering", style="yellow"), "", "")
        elif not loaded:
            table.add_row(Text("(none)", style="dim"), "", "")
        else:
            for m in loaded:
                name = m.get("name", "?")
                on_card = on_card_gb([m])
                whole = _in_gb(m.get("size_bytes"))
                prefix = "* " if active and model_key(name) == active else "  "
                style = "bold cyan" if prefix.startswith("*") else ""
                table.add_row(
                    Text(f"{prefix}{name}", style=style),
                    "?" if on_card is None else f"{on_card:.1f}GB",
                    declared_cell(
                        m.get("declared_vram_gb"), whole or on_card,
                    ),
                )
                if whole is not None and on_card is not None and in_ram(whole, on_card):
                    table.add_row(
                        Text(f"    {whole - on_card:.1f} of {whole:.1f} GB runs from RAM",
                             style="yellow"), "", "",
                    )

        # The scheduler still names its last model after Ollama has unloaded it.
        if active and active in {model_key(str(m.get("name"))) for m in loaded}:
            table.add_row("", "", "")
            table.add_row(Text(f"Active: {current}", style="bold"), "", "")

        return table


class VRAMLedgerPanel(BastionPanel):
    """VRAM budget panel showing VRAMManager's allocated/reserved ledger."""

    def _measured_used_mb_from_app(self) -> float | None:
        """Latest nvidia-smi VRAM (MB) from app state, or None if unavailable.

        Mirrors how :class:`GPUPanel` reads ``app.vram_history``; lets the panel
        show the Measured/Δ rows in production without the refresh loop having to
        thread the value in explicitly. Guarded so unit tests (unmounted panels,
        or a harness without history) simply get ``None``.
        """
        try:
            app = self.app
        except Exception:
            return None
        history = getattr(app, "vram_history", None)
        if history:
            return history[-1]
        return None

    def render_data(
        self,
        ledger: dict[str, Any],
        measured_used_mb: float | None = None,
        ollama_resident_gb: float | None = None,
    ) -> Table:
        table = Table(title="VRAM Ledger", expand=True, show_edge=False, pad_edge=False)
        table.add_column("key", style="bold", width=12)
        table.add_column("value")

        if not ledger:
            table.add_row(Text("(no data)", style="dim"), "")
            return table

        total = ledger.get("total_bytes")
        safety = ledger.get("safety_margin_bytes")
        allocated = ledger.get("allocated_bytes")
        reserved = ledger.get("reserved_bytes")
        available = ledger.get("available_bytes")
        active_res = ledger.get("active_reservations", 0)

        table.add_row("Total", format_bytes_gb(total))
        # GB like every other byte row here — a lone MB value among GB values
        # reads as a different quantity rather than a different unit.
        table.add_row("Safety", format_bytes_gb(safety))
        table.add_row("Allocated", Text(format_bytes_gb(allocated), style="cyan"))
        table.add_row("Reserved", Text(format_bytes_gb(reserved), style="yellow"))
        table.add_row("Available", Text(format_bytes_gb(available), style="green bold"))
        table.add_row("Reserv#", str(active_res))

        # Measured (nvidia-smi) vs reserved (ledger) — makes the gap explicit.
        if measured_used_mb is None:
            measured_used_mb = self._measured_used_mb_from_app()
        measured_bytes = (
            int(measured_used_mb * 1024 * 1024) if measured_used_mb is not None else None
        )
        booked = (allocated or 0) + (reserved or 0)
        ollama_bytes = (
            int(ollama_resident_gb * (1024 ** 3))
            if ollama_resident_gb is not None
            else None
        )
        if measured_bytes is not None:
            table.add_row(
                "Measured",
                Text(f"{format_bytes_gb(measured_bytes)} (all GPU procs)", style="cyan"),
            )

        if measured_bytes is not None and ollama_bytes is not None:
            # Split the gap into its two INDEPENDENT halves rather than showing
            # the net. They have unrelated causes and opposite signs, so a
            # single measured-minus-booked figure lets them cancel: a ledger
            # over-booking by 1.7GB against 1.5GB of non-Ollama VRAM nets to
            # -0.2GB, which reads as a rounding artifact instead of as two real
            # errors either of which could grow without the total moving.
            table.add_row(
                "Ollama",
                Text(f"{format_bytes_gb(ollama_bytes)} (resident models)", style="cyan"),
            )
            # Ledger vs Ollama: is what we booked what the models actually took?
            # Under-booked is the dangerous direction — admission is working
            # from a smaller number than the card is really giving up.
            #
            # Tolerance is derived from the ledger's own true-up policy rather
            # than picked: reconcile() leaves any per-model booking within
            # VRAM_TRUE_UP_MIN_BYTES of Ollama's measured size alone, so with N
            # models resident the total can sit up to N × that away while every
            # individual booking is correct BY DESIGN. A flat floor smaller than
            # one model's tolerance made a three-model residency report a red
            # UNDER-booking for a gap the ledger had deliberately declined to
            # close — the panel accusing the ledger of the ledger's own policy.
            booked_models = ledger.get("model_allocations") or {}
            table.add_row("Δ booking", delta_text(
                booked - ollama_bytes,
                positive="over-booked vs Ollama", positive_style="magenta",
                negative="UNDER-booked vs Ollama", negative_style="red bold",
                zero="matches Ollama", zero_style="green",
                tolerance=max(1, len(booked_models)) * VRAM_TRUE_UP_MIN_BYTES,
                tolerated="within true-up tolerance",
            ))
            # Ollama vs hardware: VRAM on the card that Ollama does not account
            # for at all — compositor, CUDA contexts, other GPU workloads. The
            # ledger cannot see these bytes; gpu.non_ollama_reserve_gb is the
            # knob that buys headroom for them. A negative value means Ollama
            # claims more resident than the card reports, which is sensor lag
            # rather than anything the operator can act on.
            table.add_row("Δ outside", delta_text(
                measured_bytes - ollama_bytes,
                positive="non-Ollama procs", positive_style="yellow",
                negative="Ollama over-reports", negative_style="dim",
                zero="nothing outside Ollama", zero_style="dim",
            ))
        elif measured_bytes is not None:
            # No residency figure (Ollama unreachable, or a caller that does not
            # supply one) — fall back to the net gap rather than inventing a
            # zero, which would read as "nothing resident" during an outage.
            delta = measured_bytes - booked
            # The sign flips the meaning, so the caption has to flip with it.
            # Positive: VRAM physically resident that the ledger never booked
            # (compositor, CUDA context, KV-cache growth after admission).
            # Negative: the ledger booked MORE than is physically resident —
            # over-estimated reservations, usually a model that is not declared
            # in config and took gpu.default_vram_estimate_gb instead.
            if delta >= 0:
                sign, caption, style = "+", "unledgered", "yellow"
            else:
                sign, caption, style = "-", "over-booked", "magenta"
            table.add_row(
                "Δ overhead",
                Text(
                    f"{sign}{format_bytes_gb(int(abs(delta)))} ({caption})",
                    style=style,
                ),
            )

        # Show utilization bar (safety margin shown separately, not counted here)
        if total and total > 0:
            pct = booked / total * 100
            bar_width = 20
            filled = int(min(pct, 100) / 100 * bar_width)
            # A model that is resident but never booked \u2014 loaded outside the
            # scheduler, or still awaiting reconcile() import \u2014 leaves this bar
            # near-empty while the GPU is visibly busy, which reads as a broken
            # gauge rather than as the ledger's narrower view. Shade the
            # unledgered remainder so the two cannot be confused for each other.
            ghost = 0
            if measured_bytes is not None and measured_bytes > booked:
                ghost_pct = (measured_bytes - booked) / total * 100
                ghost = int(min(ghost_pct, max(0.0, 100 - pct)) / 100 * bar_width)
            empty = max(0, bar_width - filled - ghost)
            # Off is a ledger that has booked more than it has, not one that is well used.
            color = "red bold" if (available or 0) < 0 else "cyan"
            bar = Text()
            bar.append("\u2588" * filled, style=color)
            bar.append("\u2592" * ghost, style="yellow")
            bar.append("\u2591" * empty, style="dim")
            # Name both the numerator and the denominator: this row is
            # ledger-booked-vs-hardware-total, while the GPU panel reports
            # measured-vs-total and the alert panel measured-vs-budget. All
            # three are correct and they do not agree, so an unqualified
            # "Usage %" reads as a contradiction.
            bar.append(f" {pct:.0f}% of {format_bytes_gb(total)}", style=color)
            table.add_row("Booked", bar)

        # Show individual reservations
        reservations = ledger.get("reservations", [])
        for r in reservations[:5]:
            model = r.get("model", "?")
            vram_bytes = r.get("vram_bytes", 0)
            age = r.get("age_seconds", 0)
            committed = r.get("committed", False)
            status_str = "committed" if committed else "pending"
            status_style = "green" if committed else "yellow"
            table.add_row(
                Text(f"  {model[:10]}", style="dim"),
                Text(
                    f"{format_bytes_mb(vram_bytes)} {status_str} ({age:.0f}s)",
                    style=status_style,
                ),
            )

        return table
