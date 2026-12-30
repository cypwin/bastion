"""Queue, scheduler, circuit breaker, watchdog, and alert panels."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from rich.table import Table
from rich.text import Text

from bastion.dashboard.helpers import (
    cb_state_color,
    figure,
    format_countdown,
    format_uptime,
    local_hms,
    name_list,
    sparkline,
    state_color,
)
from bastion.dashboard.widgets import BastionPanel

# Why queued work waits, in words. The scheduler's codes, one entry each: a test
# reads them out of scheduler.py, so a new code can't ship without its words.
_STALL_WORDS: dict[str, str] = {
    "swap_cooldown": "pause between model loads",
    "strain_pacing": "short rest for the card",
    "strain_cooldown": "longer rest for the card",
    "duty_pacing": "rest between two requests",
    "at_max_concurrent": "request limit reached",
    "all_models_inflight": "model busy with another request",
    "non_resident_models": "next model can't load yet",
    "card_full": "not enough free memory on the card",
    "budget_full": "the memory budget is used up",
    "tracker_state_unknown": "Ollama is not answering",
    "gpu_unknown": "the GPU can't be read",
    "gpu_unsafe": "the GPU is over a safety limit",
    "unknown": "no reason given",
}


def stall_text(code: str) -> str:
    """Plain words for a stall code; a code from a newer broker is shown as it is."""
    return _STALL_WORDS.get(code, code)


# Where the scale of a trend ends when the broker has no limit for the figure.
_LATENCY_TOP_S = 60.0
_REQUESTS_TOP_PER_MIN = 60.0
_SWAPS_TOP_PER_MIN = 10.0
_OLLAMA_TOP_MS = 500.0


class QueuePanel(BastionPanel):
    """Queue depth by model, and what it waits for. The top line says it in full."""

    def render_data(
        self,
        data: dict[str, Any],
        queue_diag: dict[str, Any] | None = None,
        latency_p50_history: list[float] | None = None,
        latency_p95_history: list[float] | None = None,
    ) -> Table:
        by_model = data.get("queue_by_model", {})
        total = data.get("queue_depth", 0)

        table = Table(title="Queue", expand=True, show_edge=False, pad_edge=False)
        table.add_column("Model", ratio=1)
        table.add_column("Depth", ratio=1, justify="right")

        if not by_model:
            table.add_row(Text("(empty)", style="dim"), "")
        else:
            for model, depth in sorted(by_model.items()):
                table.add_row(Text(model), str(depth))  # a client chose it: no markup

        table.add_row("", "")
        table.add_row(Text("Total", style="bold"), str(total))

        # Stall diagnostics from /broker/queue
        if queue_diag:
            inflight_total = queue_diag.get("inflight_total", 0)
            if inflight_total > 0:
                table.add_row(Text("In-flight", style="bold"), str(inflight_total))

            # The scheduler keeps its last reason when the queue empties.
            stall_reason = queue_diag.get("stall_reason", "")
            if stall_reason and total:
                words = stall_text(stall_reason)
                cooldown = queue_diag.get("cooldown_remaining") or 0
                if stall_reason == "swap_cooldown" and brake_holds(data):
                    words = f"the swap brake {brake_text(data)[0]}"
                elif stall_reason == "swap_cooldown" and cooldown > 0:
                    words = f"{words} ({cooldown:.1f}s left)"
                table.add_row(
                    Text("Waiting", style="bold"), Text(words, style="yellow"),
                )

        # Queue depth sparkline
        if hasattr(self.app, "queue_history") and self.app.queue_history:
            table.add_row(
                Text("Trend", style="bold"),
                Text(
                    sparkline(
                        list(self.app.queue_history), AlertPanel.QUEUE_CRIT, width=self.trend_width,
                    ),
                    style="cyan",
                ),
            )

        # Request latency sparklines (p50 / p95). No colour: a long answer is no fault.
        for label, history in (("p50", latency_p50_history), ("p95", latency_p95_history)):
            if history:
                trend = sparkline(history, _LATENCY_TOP_S, width=self.trend_width)
                table.add_row(
                    Text(f"{label} \u2581\u2582", style="bold"),
                    Text(f"{trend} {history[-1]:.1f}s", style="cyan"),
                )

        return table


def _running_code(version: dict[str, Any]) -> Text:
    """The broker's version and commit, and whether a restart would change them."""
    number = version.get("version")
    if not number:
        return Text("n/a", style="dim")
    commit = version.get("git_sha") or "unknown"
    line = Text(str(number) if commit == "unknown" else f"{number} at {commit[:7]}")
    behind = version.get("commits_behind")  # an older broker does not say
    if behind:
        commits = "commit" if behind == 1 else "commits"
        line.append(
            f"; its checkout is {behind} {commits} ahead, restart with [s]",
            style="yellow",
        )
    return line


class SchedulerPanel(BastionPanel):
    """Scheduler uptime, requests served, model swaps, throughput and swap rate sparklines."""

    def render_data(
        self,
        data: dict[str, Any],
        throughput_history: list[float] | None = None,
        swap_rate_history: list[float] | None = None,
        version: dict[str, Any] | None = None,
    ) -> Table:
        uptime = data.get("uptime_seconds", 0)
        served = data.get("total_requests_served", 0)
        swaps = data.get("total_model_swaps", 0)
        state = data.get("state", "unknown")

        table = Table(title="Scheduler", expand=True, show_edge=False, pad_edge=False)
        table.add_column("key", style="bold", width=10)
        table.add_column("value")

        table.add_row("Code", _running_code(version or {}))
        table.add_row("Uptime", format_uptime(uptime))
        table.add_row("Served", str(served))
        table.add_row("Swaps", str(swaps))
        # Not in green: it runs also while the card can't be read. The top line judges.
        table.add_row("State", Text(state, style="" if state == "running" else state_color(state)))

        # Throughput sparkline (requests/min)
        if throughput_history:
            rate = throughput_history[-1]
            line = Text()
            line.append(sparkline(throughput_history, _REQUESTS_TOP_PER_MIN), style="cyan")
            line.append(f" {rate:.1f}/min", style="cyan")
            table.add_row("Thru \u2581\u2582", line)

        # Loads and unloads in the last minute. The broker judges how many are too many.
        if swap_rate_history:
            rate = swap_rate_history[-1]
            color = {"warn": "yellow", "critical": "red bold"}.get(
                str(data.get("swap_rate_level")), "cyan",
            )
            line = Text()
            line.append(sparkline(swap_rate_history, _SWAPS_TOP_PER_MIN), style=color)
            line.append(f" {rate:.1f}/min", style=color)
            table.add_row("Swap \u2581\u2582", line)

        return table


class CircuitBreakerPanel(BastionPanel):
    """Circuit breaker state, failure count, and recovery countdown."""

    def render_data(self, health_data: dict[str, Any]) -> Table:
        circuit_state = health_data.get("circuit", "n/a")
        healthy = health_data.get("healthy")
        reason = health_data.get("reason", "")
        scheduler_running = health_data.get("scheduler_running", False)

        table = Table(title="Circuit Breaker", expand=True, show_edge=False, pad_edge=False)
        table.add_column("key", style="bold", width=10)
        table.add_column("value")
        if not health_data:
            table.add_row("(no data)", "")
            return table

        if circuit_state == "n/a":
            table.add_row("State", Text("disabled", style="dim"))
        else:
            table.add_row("State", Text(circuit_state, style=cb_state_color(circuit_state)))

        health_str = "healthy" if healthy else "unhealthy"
        health_style = "green" if healthy else "red bold"
        table.add_row("Health", Text(health_str, style=health_style))

        if reason and not healthy:
            table.add_row("Reason", Text(str(reason)))

        sched_str = "running" if scheduler_running else "stopped"
        sched_style = "" if scheduler_running else "red"
        table.add_row("Scheduler", Text(sched_str, style=sched_style))

        return table


class WatchdogPanel(BastionPanel):
    """Process monitor status: Ollama health and GPU responsiveness."""

    def render_data(
        self,
        watchdog_data: dict[str, Any],
        ollama_latency_history: list[float] | None = None,
    ) -> Table:
        table = Table(title="Watchdog", expand=True, show_edge=False, pad_edge=False)
        table.add_column("key", style="bold", width=12)
        table.add_column("value")

        if not watchdog_data:
            table.add_row(Text("(no data)", style="dim"), "")
            return table

        # Ollama state
        ollama_state = watchdog_data.get("ollama_state", "unknown")
        if ollama_state == "healthy":
            ollama_style = "green"
        elif ollama_state == "unhealthy":
            ollama_style = "red bold"
        else:
            ollama_style = "dim"
        table.add_row("Ollama", Text(ollama_state, style=ollama_style))

        # GPU state
        gpu_state = watchdog_data.get("gpu_state", "unavailable")
        if gpu_state == "responsive":
            gpu_style = "green"
        elif gpu_state in ("timeout", "driver_mismatch", "failed"):
            gpu_style = "red bold"
        else:
            gpu_style = "dim"
        table.add_row("GPU", Text(gpu_state, style=gpu_style))
        # nvidia-smi's own message, so a failed query is not mistaken for a hang
        gpu_error = watchdog_data.get("gpu_error")
        if gpu_error:
            table.add_row("GPU error", Text(str(gpu_error), style="red"))

        # Latencies
        ollama_ms = watchdog_data.get("ollama_latency_ms")
        if ollama_ms is not None:
            latency_style = "green" if ollama_ms < 100 else ("yellow" if ollama_ms < 500 else "red")
            table.add_row("Ollama ms", Text(f"{ollama_ms:.0f}ms", style=latency_style))

        gpu_ms = watchdog_data.get("gpu_query_latency_ms")
        if gpu_ms is not None:
            latency_style = "green" if gpu_ms < 500 else ("yellow" if gpu_ms < 2000 else "red")
            table.add_row("GPU ms", Text(f"{gpu_ms:.0f}ms", style=latency_style))

        # Ollama latency sparkline
        if ollama_latency_history:
            ms_val = ollama_latency_history[-1]
            color = "green" if ms_val < 100 else ("yellow" if ms_val < 500 else "red")
            line = Text()
            line.append(sparkline(ollama_latency_history, _OLLAMA_TOP_MS), style=color)
            line.append(f" {ms_val:.0f}ms", style=color)
            table.add_row("Lat \u2581\u2582", line)

        # Failure counts
        ollama_fails = watchdog_data.get("consecutive_ollama_failures", 0)
        gpu_timeouts = watchdog_data.get("consecutive_gpu_timeouts", 0)
        gpu_failures = watchdog_data.get("consecutive_gpu_failures", 0)
        if ollama_fails > 0:
            table.add_row("Ollama fail", Text(str(ollama_fails), style="red"))
        if gpu_timeouts > 0:
            table.add_row("GPU timeout", Text(str(gpu_timeouts), style="red"))
        if gpu_failures > 0:
            table.add_row("GPU fail", Text(str(gpu_failures), style="red"))

        # Scheduler paused
        paused = watchdog_data.get("scheduler_paused", False)
        override = watchdog_data.get("operator_override", False)
        if paused or override:
            if paused:
                table.add_row("Sched", Text("PAUSED", style="red bold"))
            else:
                table.add_row("Sched", Text("operator override", style="yellow bold"))
            reason = watchdog_data.get("unhealthy_reason")
            if reason:
                table.add_row("Why", Text(str(reason), style="red"))

        # Last check time
        last_check = watchdog_data.get("last_check")
        if last_check is not None:
            try:
                # Local time, like every other clock on this dashboard (the
                # request trace, alerts, the status bar). Rendering this one row
                # in UTC put it an offset behind its neighbours on the same
                # screen, which reads as a stalled watchdog rather than as a
                # different timezone.
                dt = datetime.fromtimestamp(last_check)
                table.add_row("Checked", dt.strftime("%H:%M:%S"))
            except (ValueError, OSError, TypeError):
                pass

        return table


def brake_holds(status: dict[str, Any]) -> bool:
    """Whether the swap brake is what keeps any model from loading now."""
    holding = status.get("brake_holding")
    if holding is not None:
        return bool(holding)
    # An older broker sends only the state, which leaves the shorter holds out.
    engaged = status.get("brake_state") in ("open", "half_open", "throttled")
    return engaged and not status.get("force_release_active")


def refused_models(status: dict[str, Any]) -> list[str]:
    """The models that the swap brake refuses to load for now."""
    names = status.get("brake_latched_models")
    if not isinstance(names, list) or status.get("brake_enabled") is False:
        return []
    return [str(name) for name in names]


def brake_text(status: dict[str, Any]) -> tuple[str, str]:
    """What the swap brake does now, as a verb and its object, and its colour."""
    state = status.get("brake_state")
    if status.get("brake_enabled") is False:
        return "is switched off in the configuration", "red bold"
    if status.get("force_engage_active"):
        return "holds every model load, set by hand", "yellow"
    if status.get("force_release_active"):
        left = format_countdown(figure(status.get("force_release_remaining_s")) or 0.0)
        return f"is OFF for another {left}, released by hand", "red bold"
    holding = status.get("brake_holding")
    left_s = figure(status.get("cooloff_remaining_s" if holding is None
                               else "brake_hold_remaining_s")) or 0.0
    if holding or (holding is None and state == "open" and left_s > 0):
        if left_s > 0:
            return f"holds model loads for another {format_countdown(max(left_s, 1))}", "yellow"
        trial = " until its trial load has settled" if state == "half_open" else ""
        return f"holds model loads{trial}", "yellow"
    if state in ("open", "half_open"):
        return "lets one model load as a trial", "yellow"
    if holding is None:
        if state == "throttled":
            return "spaces model loads out", "yellow"
        return "is not reported" if state is None else f"state: {state}", "dim"
    if refused := refused_models(status):
        return f"refuses to load {name_list(refused)} for now", "yellow"
    return "holds nothing back", "green"


def strain_text(governor: Any) -> tuple[str, str]:
    """What the strain governor adds to long work now, and its colour."""
    if not isinstance(governor, dict) or not governor:
        return "not reported", "dim"
    if not governor.get("enabled", True):
        return "switched off", "yellow"
    rest = figure(governor.get("cooling_for_seconds")) or 0.0
    if rest > 0:
        return f"a longer rest, {format_countdown(rest)} left", "yellow"
    busy = figure(governor.get("sustained_busy_seconds")) or 0.0
    after = f" after {format_countdown(busy)} of work" if busy >= 1 else ""
    level = governor.get("level_name")
    if level == "pace":
        return f"short rests{after}", "yellow"
    if level == "cooldown":
        return f"a longer rest is due{after}", "yellow"
    return "adds no rests", "green"


class ProtectionPanel(BastionPanel):
    """What BASTION itself does to spare the card: swap brake, strain governor, pins."""

    _MOST_PINS = 3

    def render_data(self, status: dict[str, Any]) -> Table:
        table = Table(
            title="Protection", expand=True, show_header=False, show_edge=False, pad_edge=False,
        )
        table.add_column("key", style="bold", no_wrap=True)
        table.add_column("value", ratio=1)
        if not status:
            table.add_row(Text("(no data)", style="dim"), "")
            return table

        words, style = brake_text(status)
        brake = Text(words, style=style)
        moves = figure(status.get("windowed_rate_per_min"))
        if moves:
            brake.append(f"; last minute: {moves:.0f} loads/unloads", style="dim")
        table.add_row("Swap brake", brake)
        if status.get("hardware_gate_blind"):
            table.add_row("", Text("the card's free memory can't be read", style="yellow"))

        words, style = strain_text(status.get("strain_governor"))
        table.add_row("Strain", Text(words, style=style))
        table.add_row("Pinned", self._pins(status))
        return table

    def _pins(self, status: dict[str, Any]) -> Text:
        """The models a program asked Ollama to keep. The broker unloads none of them."""
        pins = status.get("pinned_models")
        if not isinstance(pins, list):
            return Text("not reported", style="dim")
        if not pins:
            return Text("none", style="dim")
        names = name_list([str(name) for name in pins], self._MOST_PINS)
        size = figure(status.get("pinned_vram_gb"))
        return Text(names + (f" ({size:.1f}GB)" if size else ""))


class ThrashingPanel(BastionPanel):
    """Thrashing detector: global verdict, halt counter, per-agent rows."""

    _VERDICT_STYLES: dict[str, str] = {
        "OK": "green",
        "WARNED": "yellow bold",
        "HALTED": "red bold",
    }

    def render_data(
        self,
        thrashing_data: dict[str, Any],
        halt_total: int | None = None,
        reset_epoch: str | None = None,
    ) -> Table:
        table = Table(title="Thrashing", expand=True, show_edge=False, pad_edge=False)
        table.add_column("key", style="bold", width=10)
        table.add_column("value")

        if not thrashing_data:
            table.add_row(Text("(no data)", style="dim"), "")
            return table

        state = thrashing_data.get("detector_state", "OK")
        state_style = self._VERDICT_STYLES.get(state, "dim")
        table.add_row("State", Text(state, style=state_style))

        if halt_total is not None:
            halt_style = "red bold" if halt_total > 0 else "dim"
            table.add_row("Halts", Text(str(halt_total), style=halt_style))

        if reset_epoch:
            # reset_epoch is ISO-8601 UTC. Slicing out the HH:MM:SS substring
            # printed that UTC time verbatim beside the local-time clocks
            # elsewhere on the dashboard, so a broker started seconds ago
            # appeared to have been up for hours. Parse and convert instead.
            table.add_row("Since", Text(local_hms(reset_epoch), style="dim"))

        agents = thrashing_data.get("agents", [])
        if not agents:
            table.add_row(Text("Agents", style="bold"), Text("(none tracked)", style="dim"))
            return table

        # Header for agent rows
        table.add_row("", "")
        table.add_row(Text("Agent", style="bold"), Text("Verdict · ratio · cooloff", style="bold"))
        for agent in agents:
            agent_id = agent.get("agent_id", "?")
            verdict = agent.get("verdict", "OK")
            ratio = agent.get("swap_ratio", 0.0)
            cooloff = agent.get("cooloff_remaining_s", 0.0)
            style = self._VERDICT_STYLES.get(verdict, "dim")
            detail = f"{verdict} · {ratio:.2f} · {cooloff:.0f}s"
            table.add_row(Text(agent_id[:18], style="dim"), Text(detail, style=style))

        return table


class AlertPanel(BastionPanel):
    """What needs a look, one line each, right under the top lines. Hidden when empty."""

    DEFAULT_CSS = """
    AlertPanel {
        border: none;
        min-height: 0;
        background: $boost;
    }
    """

    SEVERITY_INFO = "info"
    SEVERITY_WARN = "warn"
    SEVERITY_CRITICAL = "critical"

    # So many percent over the models' budget is critical, any less a warning. A full budget
    # is a normal day; more of it eats into the room that is kept free for safety.
    VRAM_CRIT_PCT = 10.0
    QUEUE_WARN = 10
    QUEUE_CRIT = 50

    _SEVERITY_STYLES: dict[str, str] = {
        "info": "cyan",
        "warn": "yellow",
        "critical": "red bold",
    }

    _SEVERITY_LABELS: dict[str, str] = {
        "info": "INFO",
        "warn": "WARN",
        "critical": "CRIT",
    }

    def render_data(self, alerts: list[dict[str, Any]]) -> Table:
        """One row per alert, the critical ones first, each with the time it began."""
        table = Table.grid(padding=(0, 1), expand=True)
        table.add_column(width=4)
        table.add_column(ratio=1)
        table.add_column(style="dim", justify="right", no_wrap=True)
        for alert in sorted(alerts, key=lambda one: one.get("severity") != self.SEVERITY_CRITICAL):
            severity = alert.get("severity", self.SEVERITY_INFO)
            style = self._SEVERITY_STYLES.get(severity, "dim")
            since = alert.get("time")
            when = datetime.fromtimestamp(since).strftime("since %H:%M:%S") if since else ""
            table.add_row(
                Text(self._SEVERITY_LABELS.get(severity, "?"), style=f"{style} bold"),
                # The label carries the colour. Red is the hardest colour to read here.
                Text(str(alert.get("message", ""))),
                when,
            )
        return table
