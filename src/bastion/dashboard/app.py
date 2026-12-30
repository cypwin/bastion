"""Main BASTION dashboard application with switchable layout modes."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections import deque
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any, NamedTuple

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll

from bastion.dashboard.client import BastionClient, describe_failure, error_text
from bastion.dashboard.collectors import SystemDataCollector
from bastion.dashboard.helpers import NEAR_HEAT_LIMIT_C, figure, over
from bastion.dashboard.modals import (
    FAN_HELPER_MISSING,
    ConfirmActionModal,
    ConfirmGPUKillModal,
    FanControlModal,
    GPUProcessListModal,
    HelpModal,
    ModelSelectModal,
    TokenPromptModal,
    fan_control_available,
    fan_write_started,
    set_fan_speed,
)
from bastion.dashboard.panels_broker import (
    AlertPanel,
    CircuitBreakerPanel,
    ProtectionPanel,
    QueuePanel,
    SchedulerPanel,
    ThrashingPanel,
    WatchdogPanel,
)
from bastion.dashboard.panels_correlation import CorrelationPanel
from bastion.dashboard.panels_gpu import (
    GPUPanel,
    ModelsPanel,
    VRAMLedgerPanel,
    models_gb,
    on_card_gb,
    over_budget_gb,
)
from bastion.dashboard.panels_processes import ProcessAttributionPanel
from bastion.dashboard.panels_secondary import (
    A2ATaskPanel,
    AuditStreamPanel,
    LeasePanel,
    TracePanel,
)
from bastion.dashboard.panels_system import (
    CPUPanel,
    MemoryPanel,
    NetworkPanel,
    TemperaturePanel,
)
from bastion.dashboard.screen_programs import ProgramsScreen
from bastion.dashboard.statusbar import SafetyLimitsBar, StatusBar
from bastion.dashboard.verdict import (
    ABOUT_BROKER,
    ABOUT_CARD,
    ABOUT_HEAT,
    Verdict,
    judge,
    no_broker,
)
from bastion.hostproc import kernel_name, machine_fingerprint, start_ticks
from bastion.machine_warnings import MachineWarnings, memory_pressure
from bastion.modelname import model_key
from bastion.programs import ProgramReader, Reading, broker_view, file_of_model

# ---------------------------------------------------------------------------
# Layout modes
# ---------------------------------------------------------------------------

LAYOUT_MODES: set[str] = {"compact", "standard", "full"}

# ---------------------------------------------------------------------------
# Auto-fan constants
# ---------------------------------------------------------------------------
# Moved to ``bastion.constants`` so the correlation engine can reuse the
# definitive fan curve without importing this (Textual) app module (spec
# Section 6.5; ADR-005). Re-exported here for back-compat with existing
# references in this module.
from bastion.constants import _AUTO_FAN_HYSTERESIS_C, _fan_band  # noqa: E402

# After a failed curve write, wait this long before the curve takes the fan again.
# The write runs on the UI loop and can block it for the wrapper's full timeout,
# and a broken setup fails every time — retrying each refresh would freeze it.
_AUTO_FAN_RETRY_S = 60.0

# A fan that could not be given back is not left for that long, as the card may heat up.
# The next try comes after this, or after twice the time that the last one took, so that
# the screen stays usable when each try blocks it.
_RELEASE_AGAIN_S = 5.0

# How long the curve holds a speed on one card temperature when no newer one comes.
_FAN_TRUSTS_A_READING_S = 20.0

# So long the card runs its fan alone once it has it back. The first readings after that
# can still show the speed that was held before.
_CARD_DECIDES_S = 30.0

# Work that comes in turns heats the card again and again, but never for long enough to show
# its choice there. The curve would take the fan in each pause and lose it at the next turn.
# So after such a peak it leaves the fan alone for this long. Then it goes by the fastest fan
# it saw. A speed picked by hand is an order and does not wait for that.
_AFTER_A_PEAK_S = 600.0

# A card that stays hot for longer than this is not working in turns.
_A_TURN_S = 90.0

# The curve takes the fan only for this many points more than the card chooses itself.
# Else the two would take turns each time the card changes its mind a little.
_FAN_GAIN_PCT = 5

# A fan follows the heat slowly. A fan that did not get faster for so long has reached what
# the card wants at the lowest heat of that time.
_FAN_SETTLES_S = 10.0
_STILL_PCT = 2

# A reading goes up and down by a degree or two while the card keeps its heat, and no two
# turns get equally hot. So what the card did at one heat stands for a little more, too.
_STILL_C = 3


class _CardReading(NamedTuple):
    """What the card was like at one refresh."""

    at: float  # time.monotonic()
    heat: float
    fan: float | None  # the fastest the card runs its fan then, None when nobody knows


# So many answers in a row without the fan's speed, and the card is one that never says it.
_NO_FAN_SPEED_ENDS_IT = 5

_KEEPS_TRYING = "The dashboard keeps trying to give it back."

_RUNNING_CODE_EVERY_S = 30.0

# A figure that wavers around a limit comes and goes. The alert does too, but the same
# warning pops up again only after this long.
_POP_UP_AGAIN_S = 300.0

# How long a refresh waits for the reading of this machine, which takes about 10 ms.
_WAIT_FOR_READING_S = 0.5

logger = logging.getLogger(__name__)


def _as_dict(answer: Any) -> dict[str, Any]:
    """*answer*, or nothing when it failed or is of another kind."""
    return answer if isinstance(answer, dict) else {}


class BastionDashboard(App):
    """BASTION TUI dashboard with switchable layout modes."""

    TITLE = "BASTION Dashboard"

    DEFAULT_CSS = """
    /* Not docked: two widgets docked to one edge overlap, and the limits line
       used to cover the status line. */
    StatusBar {
        height: auto;
        max-height: 4;
    }

    SafetyLimitsBar {
        height: auto;
        max-height: 4;
        background: $boost;
    }

    /* No room at all without an alert, and never the whole screen. */
    #alerts-box {
        height: auto;
        max-height: 40%;
        display: none;
    }

    #main {
        height: 1fr;
    }

    #left-col, #right-col, #third-col {
        width: 1fr;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("p", "preload", "Preload"),
        Binding("u", "unload", "Unload"),
        Binding("d", "drain", "Drain"),
        Binding("s", "service_restart", "Service"),
        Binding("f", "fan_control", "Fan"),
        Binding("g", "gpu_kill", "GPU Kill"),
        Binding("c", "programs", "Programs"),
        Binding("h", "help", "Help"),
        Binding("t", "toggle_secondary", "Secondary"),
        Binding("1", "layout_compact", "Compact"),
        Binding("2", "layout_standard", "Standard"),
        Binding("3", "layout_full", "Full"),
        Binding("plus,equal", "sparkline_wider", "+Spark", show=False),
        Binding("minus,underscore", "sparkline_narrower", "-Spark", show=False),
        Binding("right_square_bracket", "history_longer", "+Hist", show=False),
        Binding("left_square_bracket", "history_shorter", "-Hist", show=False),
    ]

    def __init__(
        self,
        url: str = "http://localhost:11434",
        interval: float = 2.0,
        api_key: str | None = None,
        layout_mode: str = "standard",
        auto_fan: bool = True,
        proxy_url: str | None = None,
        **kwargs: Any,
    ) -> None:
        """*url* answers ``/broker/*``. *proxy_url* answers Ollama's own routes, which a
        two-port broker keeps on its other port; by default it is the same."""
        super().__init__(**kwargs)

        # Validate layout mode
        if layout_mode not in LAYOUT_MODES:
            layout_mode = "standard"
        self._layout_mode: str = layout_mode

        self._url = url
        self._interval = interval
        self._client = BastionClient(url, api_key=api_key, proxy_url=proxy_url)
        self._collector = SystemDataCollector()

        # What uses this machine, read by the dashboard itself and never by the broker.
        self._programs = ProgramReader()
        self._reading_task: asyncio.Task[None] | None = None
        self._reading: Reading | None = None
        self._reading_failed: str | None = None
        self._read_at: float | None = None  # when the last reading was done (monotonic)
        self._model_files: dict[str, str | None] = {}
        self._machine_warnings = MachineWarnings()
        self._warned: dict[str, float] = {}  # a warning's key: when it appeared
        # When it last popped up (monotonic), and how often the thing had happened then.
        self._popped_up: dict[str, tuple[float, int]] = {}

        # History deques (length configurable via helpers.HISTORY_LEN)
        from bastion.dashboard.helpers import HISTORY_LEN
        self.vram_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.temp_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.queue_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.power_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.throughput_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.swap_rate_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.latency_p50_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.latency_p95_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.ollama_latency_history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.alert_history: deque[dict[str, Any]] = deque(maxlen=100)

        # Previous counters for rate computation (delta between polls)
        self._prev_requests_served: float | None = None

        # Connection tracking
        self._connected: bool = False
        self._consecutive_failures: int = 0
        self._last_ok_time: str | None = None
        self._last_data: dict[str, Any] | None = None
        self._last_queue: dict[str, Any] = {}
        self._last_health: dict[str, Any] = {}
        self._alert_since: dict[str, float] = {}  # what an alert is about: when it began
        self._failure: tuple[str, str] | None = None  # label and cause of the last failed poll
        # The broker's running code, and how far this checkout is past it.
        self._running_version: dict[str, Any] = {}
        self._running_code_checked_at: float | None = None
        # Cached per-process attribution snapshot (spec 5.3). Populated by
        # refresh_data from GET /broker/processes; consumed by the
        # ProcessAttributionPanel and read by GPUProcessListModal on open
        # (no UI-thread subprocess). None until the first poll lands.
        self._last_process_snapshot: dict[str, Any] | None = None
        self._backoff_until: float = 0.0

        # Auto-fan state. Defaults ON: it acts only where somebody set up fan
        # control, by installing the root helper or by setting
        # BASTION_FAN_CONTROL=direct, and _check_auto_fan() is a no-op for
        # everyone else. Defaulting OFF meant the thermal protection sat idle
        # until someone found [f]. --no-auto-fan turns it off for a session.
        self._auto_fan_enabled: bool = auto_fan
        self._auto_fan_state: str = "idle"  # idle | cooling
        self._auto_fan_speed: str | None = None  # applied curve speed, None = BIOS auto
        # A speed picked by hand in [f] is the curve's floor until Auto is
        # pressed: heat may still raise the fan, nothing takes it below the pick.
        self._manual_fan_speed: str | None = None
        self._auto_fan_retry_at: float = 0.0  # time.monotonic() when it may take the fan
        # The fixed speed this dashboard last set, None once the card's own curve
        # is back. A fixed speed outlives the dashboard, so quitting releases it.
        self._fan_held: str | None = None
        # Why the last write failed, while the fan may be held because of that. It has to go
        # back to the card then, and the next try is due at _fan_release_at.
        self._fan_stuck: str = ""
        self._fan_release_at: float = 0.0  # time.monotonic()
        # The curve's temperatures come from the broker. Is that this machine's card?
        self._broker_is_here: bool = False
        # What the card chose for its fan at each temperature while it ran it itself.
        self._card_chose: dict[float, float] = {}
        # The last ten minutes, but nothing from before the card last got its fan back.
        self._card_readings: deque[_CardReading] = deque()
        self._card_decides_until: float = 0.0  # time.monotonic()
        self._fan_let_go: float | None = None  # the speed this dashboard last gave up
        # Whether the card surely runs its own fan while this dashboard does not hold it.
        # A dashboard that was killed, or another tool, may have left it at a fixed speed.
        self._fan_was_released: bool = False
        self._auto_fan_waits: str = ""  # why the curve leaves the fan to the card, for [f]
        self._no_fan_speed: int = 0  # how many answers in a row were without it
        self._fan_deadline: asyncio.TimerHandle | None = None

        # Secondary panel toggle
        self._show_secondary: bool = False

        # Refresh timer handle
        self._refresh_timer: asyncio.TimerHandle | None = None

    # ------------------------------------------------------------------
    # Compose
    # ------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield StatusBar(id="status-bar")
        yield SafetyLimitsBar(id="safety-bar")
        with VerticalScroll(id="alerts-box"):
            yield AlertPanel(id="alerts")
        with Horizontal(id="main"):
            with VerticalScroll(id="left-col"):
                # Temperatures leads: compact mode renders ONLY this column, so
                # this is the sole thermal readout at that size. It also owns
                # the GPU temperature outright — GPUPanel deliberately no longer
                # prints the number, to avoid showing it twice on one screen.
                yield TemperaturePanel(id="temperatures")
                yield GPUPanel(id="gpu")
                yield ModelsPanel(id="models")
                yield QueuePanel(id="queue")
                yield VRAMLedgerPanel(id="vram-ledger")
            with VerticalScroll(id="right-col"):
                # First, so that a small window shows it beside the card's figures.
                yield ProtectionPanel(id="protection")
                yield MemoryPanel(id="memory")
                yield NetworkPanel(id="network")
                yield CPUPanel(id="cpu")
                # The one panel with a row per tracked agent. This column has the
                # vertical slack for it.
                yield ThrashingPanel(id="thrashing")
            with VerticalScroll(id="third-col"):
                yield SchedulerPanel(id="scheduler")
                yield WatchdogPanel(id="watchdog")
                yield CircuitBreakerPanel(id="circuit-breaker")
                yield TracePanel(id="trace")
                # Secondary toggle group (spec 7.1): five panels rendered as a
                # 3+2 two-column sub-grid so the column does not grow too tall.
                # Shown only when [t] toggles _show_secondary in full layout.
                with Horizontal(id="secondary-grid"):
                    with VerticalScroll(id="secondary-col-a"):
                        yield A2ATaskPanel(id="a2a-tasks")
                        yield LeasePanel(id="leases")
                        yield AuditStreamPanel(id="audit-stream")
                    with VerticalScroll(id="secondary-col-b"):
                        yield ProcessAttributionPanel(id="processes")
                        yield CorrelationPanel(id="correlation")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def on_mount(self) -> None:
        """Apply initial layout and start the refresh loop."""
        self._apply_layout()
        # The alerts come first on the screen, so they would get the focus, even while hidden,
        # and the arrow keys would scroll nothing.
        self.query_one("#left-col").focus()
        # A closed terminal or a kill should end like [q], so the fan is released.
        if not self.is_headless:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGTERM, signal.SIGHUP):
                    loop.add_signal_handler(sig, self.exit)
        self.set_interval(self._interval, self._tick)

    def say(self, message: str, **kwargs: Any) -> None:
        """Show one of our notices exactly as it is written.

        Most carry the broker's or nvidia-smi's own words, and ``notify`` would take a
        bracketed part such as "[Unknown Error]" for markup and drop it. ``notify``
        itself stays as it is, because Textual's own notices do use markup.
        """
        self.notify(message, markup=False, **kwargs)

    async def _tick(self) -> None:
        """Timer callback that triggers a data refresh."""
        await self.refresh_data()

    async def on_unmount(self) -> None:
        """Release the fan and clean up the HTTP client on exit."""
        self.release_fan()
        if self._reading_task is not None:
            self._reading_task.cancel()
        await self._client.close()

    # ------------------------------------------------------------------
    # Layout management
    # ------------------------------------------------------------------

    def _apply_layout(self) -> None:
        """Show/hide columns and panels based on current layout mode."""
        right_col = self.query_one("#right-col")
        third_col = self.query_one("#third-col")

        # Secondary panels: hidden by default, shown with [t] toggle. Grew from
        # 3 to 5 (spec 7.1) — `processes` + `correlation` joined — and now render
        # as a 3+2 two-column sub-grid (`#secondary-grid`) so the third column
        # does not become too tall.
        secondary_ids = {
            "a2a-tasks", "leases", "audit-stream", "processes", "correlation",
        }
        # Always visible in full mode (trace is request history — essential).
        # third-col members ONLY: the secondary toggle swaps these out for the
        # secondary grid, which lives in that column. Listing a panel that sits
        # in another column would blank it there whenever [t] is pressed —
        # 'thrashing' moved to right-col and is deliberately absent.
        non_secondary_ids = {"scheduler", "watchdog", "circuit-breaker", "trace"}

        if self._layout_mode == "compact":
            right_col.display = False
            third_col.display = False
        elif self._layout_mode == "standard":
            right_col.display = True
            third_col.display = False
        else:
            # full
            right_col.display = True
            third_col.display = True

            # Toggle secondary vs non-secondary panels within third-col. The
            # wrapping sub-grid container is toggled too so it occupies no space
            # when the secondaries are hidden.
            with contextlib.suppress(Exception):
                self.query_one("#secondary-grid").display = self._show_secondary
            for panel_id in secondary_ids:
                with contextlib.suppress(Exception):
                    self.query_one(f"#{panel_id}").display = self._show_secondary

            for panel_id in non_secondary_ids:
                with contextlib.suppress(Exception):
                    self.query_one(f"#{panel_id}").display = not self._show_secondary

        self._show_status()

    def _verdict(self) -> Verdict:
        """What the last answers say about the flow of work."""
        if not self._connected or self._last_data is None:
            return no_broker(self._url, self._failure, self._consecutive_failures)
        return judge(self._last_data, self._last_queue, self._last_health)

    def _show_status(self) -> None:
        """Draw the top line and the figures below it."""
        bar = self.query_one("#status-bar", StatusBar)
        bar.update(
            bar.render_status(
                self._verdict(),
                self._last_data,
                stale=not self._connected,
                last_ok_time=self._last_ok_time,
                layout_mode=self._layout_mode,
            )
        )

    def _show_alerts(self, alerts: list[dict[str, Any]]) -> None:
        """Show what needs a look, under the top lines. Without an alert the box is gone.

        The top line tells the worst of them already, so that one is left out here.
        """
        about = self._verdict().about
        shown = [one for one in alerts if not about or one.get("about") != about]
        panel = self.query_one("#alerts", AlertPanel)
        panel.update(panel.render_data(shown))
        box = self.query_one("#alerts-box")
        if box.has_focus and not shown:
            self.query_one("#left-col").focus()  # else nothing has it, and no key scrolls
        box.display = bool(shown)

    # ------------------------------------------------------------------
    # Data refresh
    # ------------------------------------------------------------------

    async def refresh_data(self) -> None:
        """Poll the broker and update all panels."""
        await self._read_programs()  # needs no broker, so it does not wait for one
        now = time.monotonic()

        # Backoff check
        if now < self._backoff_until:
            self._drive_fan(None)
            self._show_status()
            self._show_machine_alone()
            return

        # Poll broker status
        before = (self._last_data, self._last_queue, self._last_health, self._last_ok_time)
        try:
            data = await self._client.poll()
            self._connected = True
            self._failure = None
            self._consecutive_failures = 0
            self._last_ok_time = datetime.now().strftime("%H:%M:%S")
            self._last_data = data
        except Exception as exc:
            self._connected = False
            self._failure = describe_failure(exc)
            self._consecutive_failures += 1
            # Exponential backoff: 2s, 4s, 8s, max 30s
            backoff = min(2 ** self._consecutive_failures, 30)
            self._backoff_until = now + backoff
            data = self._last_data  # Use cached data

        self._drive_fan(data if self._connected else None)

        if data is None:
            self._show_status()
            self._show_machine_alone()
            return

        try:
            await self._show_answer(data)
        except Exception as exc:
            # A newer broker, or another program on that port, may send what no panel
            # expects. The last good screen stays, and the next look may be a good one.
            logger.debug("The broker's answer could not be shown", exc_info=True)
            self._last_data, self._last_queue, self._last_health, self._last_ok_time = before
            self._connected = False
            self._failure = (
                "BROKER ERROR", f"the broker's answer can't be read ({type(exc).__name__})",
            )
            self._show_status()
            self._show_machine_alone()
            if self._last_data is not None:
                self._show_card_and_protection(self._last_data)

    async def _show_answer(self, data: dict[str, Any]) -> None:
        """Ask for the rest that goes with this status, and draw all of it."""
        # Update histories
        gpu = data.get("gpu", {})
        temp = gpu.get("temperature_c")
        for history, value in (
            (self.vram_history, gpu.get("vram_used_mb")),
            (self.temp_history, temp),
            (self.power_history, gpu.get("power_draw_watts")),
        ):
            # What is no figure would come back with every look, as long as the trend holds it.
            if (number := figure(value)) is not None:
                history.append(number)
        self.queue_history.append(figure(data.get("queue_depth")) or 0.0)

        # Throughput rate (requests/poll interval → requests/min)
        served = figure(data.get("total_requests_served"))
        if served is not None and self._prev_requests_served is not None:
            delta = served - self._prev_requests_served
            if delta >= 0:  # skip on broker restart (counter reset)
                rate_per_min = delta * (60.0 / self._interval) if self._interval > 0 else 0
                self.throughput_history.append(rate_per_min)
        self._prev_requests_served = served

        # The broker's own count over the last minute. One load between two looks would
        # read as thirty a minute.
        moves = figure(data.get("windowed_rate_per_min"))
        if moves is not None:
            self.swap_rate_history.append(moves)

        # Fetch supplemental data in parallel
        (
            health_data, vram_ledger, watchdog_data, queue_diag, recent,
            counters, thrashing, processes, snapshot,
        ) = (
            await asyncio.gather(
                self._client.get_health(),
                self._client.get_vram_ledger(),
                self._client.get_watchdog(),
                self._client.get_queue(),
                self._client.get_recent(),
                self._client.get_counters(),
                self._client.get_thrashing(),
                self._client.get_processes(),
                self._client.get_snapshot(),
                return_exceptions=True,
            )
        )

        # What failed, or is of another kind, counts as empty. Empty processes matter: [g]
        # must not offer PIDs from an old list.
        health_data, vram_ledger, watchdog_data, queue_diag, counters, thrashing = (
            _as_dict(one) for one in (
                health_data, vram_ledger, watchdog_data, queue_diag, counters, thrashing,
            )
        )
        # Snapshot carries the correlation leg (RiskIndex / thermal / contention
        # / enriched stall / ring tail) — direct-accessor dict for the panel.
        processes, snapshot = _as_dict(processes), _as_dict(snapshot)
        recent = [r for r in recent if isinstance(r, dict)] if isinstance(recent, list) else []
        # Cache the process-attribution snapshot so the ProcessAttributionPanel
        # and the GPUProcessListModal (which now reads app._last_process_snapshot
        # instead of spawning a subprocess, spec 5.3) share one fetch.
        self._last_process_snapshot = processes
        await self._learn_model_files(data)
        alerts = self._evaluate_alerts(data)
        alerts += self._machine_alerts(data if self._connected else None, vram_ledger)

        if self._connected:
            self._last_queue, self._last_health = queue_diag, health_data

        # Compute latency percentiles from recent requests
        durations = sorted(figure(r.get("duration_s")) or 0.0 for r in recent)
        if durations:
            n = len(durations)
            p50 = durations[n // 2]
            p95 = durations[min(int(n * 0.95), n - 1)]
            self.latency_p50_history.append(p50)
            self.latency_p95_history.append(p95)

        # Track Ollama response latency from watchdog
        ollama_ms = figure(watchdog_data.get("ollama_latency_ms"))
        if ollama_ms is not None:
            self.ollama_latency_history.append(ollama_ms)

        safety_bar = self.query_one("#safety-bar", SafetyLimitsBar)
        safety_bar.update_limits(
            data.get("max_vram_gb"), data.get("max_temperature_c"), data.get("max_power_watts"),
        )
        if self._connected:
            await self._refresh_running_code()

        # Collect system data
        net_data = self._collector.get_network_data()
        cpu_temp = self._collector.read_cpu_temp()
        nvme_temps_raw = self._collector.read_nvme_temps()
        nvme_temps = [int(t) for _, t in nvme_temps_raw] if nvme_temps_raw else None

        self._show_status()
        self._show_alerts(alerts)

        # Update left-col panels
        temp_panel = self.query_one("#temperatures", TemperaturePanel)
        temp_panel.update(
            temp_panel.render_data(
                cpu_temp=int(cpu_temp) if cpu_temp is not None else None,
                nvme_temps=nvme_temps,
                gpu_temp=temp,
                gpu_ceiling_c=data.get("max_temperature_c"),
            )
        )

        self._show_card_and_protection(data)

        models_panel = self.query_one("#models", ModelsPanel)
        models_panel.update(models_panel.render_data(data))

        queue_panel = self.query_one("#queue", QueuePanel)
        queue_panel.update(queue_panel.render_data(
            data,
            queue_diag=queue_diag,
            latency_p50_history=list(self.latency_p50_history),
            latency_p95_history=list(self.latency_p95_history),
        ))

        vram_panel = self.query_one("#vram-ledger", VRAMLedgerPanel)
        # Ollama's own residency total, so the panel can separate "we booked the
        # wrong size" from "something outside Ollama is holding VRAM". Left None
        # during an /api/ps outage: loaded_models is [] then, and summing it to
        # 0.0 would render as "nothing resident" rather than "we cannot tell".
        ollama_resident_gb = (
            on_card_gb(data.get("loaded_models", []))
            if data.get("vram_state") != "unknown"
            else None
        )
        vram_panel.update(vram_panel.render_data(
            vram_ledger, ollama_resident_gb=ollama_resident_gb
        ))

        # Update right-col panels
        self._update_cpu_and_memory()

        net_panel = self.query_one("#network", NetworkPanel)
        net_panel.update(
            net_panel.render_data(
                {
                    "recv_bytes_sec": net_data.get("recv_rate", 0.0),
                    "sent_bytes_sec": net_data.get("sent_rate", 0.0),
                    "total_recv_bytes": net_data.get("recv_total_gb", 0.0) * (1024 ** 3),
                    "total_sent_bytes": net_data.get("sent_total_gb", 0.0) * (1024 ** 3),
                },
                recv_history=list(self._collector.net_recv_history),
                sent_history=list(self._collector.net_sent_history),
            )
        )

        thrashing_panel = self.query_one("#thrashing", ThrashingPanel)
        thrashing_panel.update(thrashing_panel.render_data(
            thrashing,
            halt_total=counters.get("thrashing_halt_total") if isinstance(counters, dict) else None,
            reset_epoch=counters.get("reset_epoch") if isinstance(counters, dict) else None,
        ))

        # Update third-col panels
        sched_panel = self.query_one("#scheduler", SchedulerPanel)
        sched_panel.update(sched_panel.render_data(
            data,
            throughput_history=list(self.throughput_history),
            swap_rate_history=list(self.swap_rate_history),
            version=self._running_version,
        ))

        wd_panel = self.query_one("#watchdog", WatchdogPanel)
        wd_panel.update(wd_panel.render_data(
            watchdog_data,
            ollama_latency_history=list(self.ollama_latency_history),
        ))

        cb_panel = self.query_one("#circuit-breaker", CircuitBreakerPanel)
        cb_panel.update(cb_panel.render_data(health_data))

        trace_panel = self.query_one("#trace", TracePanel)
        trace_panel.update(trace_panel.render_data(recent))

        a2a_panel = self.query_one("#a2a-tasks", A2ATaskPanel)
        a2a_panel.update(a2a_panel.render_data(data))

        lease_panel = self.query_one("#leases", LeasePanel)
        lease_panel.update(lease_panel.render_data(data))

        audit_panel = self.query_one("#audit-stream", AuditStreamPanel)
        audit_events = data.get("recent_audit_events", [])
        audit_panel.update(audit_panel.render_data(audit_events))

        # Process attribution (spec 5.3) — dict-accessor panel fed the cached
        # ProcessSnapshot from GET /broker/processes (TUI + JSON only).
        with contextlib.suppress(Exception):
            proc_panel = self.query_one("#processes", ProcessAttributionPanel)
            proc_panel.update(
                proc_panel.render_data(self._last_process_snapshot)
            )

        # Correlation (spec 6.x) — dict-accessor panel fed the `correlation` leg
        # of GET /broker/snapshot (RiskIndex / thermal / contention / stall /
        # ring tail). Tolerates an empty leg (no engine yet / no risk inputs).
        with contextlib.suppress(Exception):
            corr_panel = self.query_one("#correlation", CorrelationPanel)
            corr_panel.update(
                corr_panel.render_data(
                    snapshot.get("correlation") if isinstance(snapshot, dict) else None
                )
            )

    def _show_card_and_protection(self, data: dict[str, Any]) -> None:
        """Both speak of now: whether the card is safe, what is held back for how long. Old
        figures may stay, marked as old in the top lines, but no old verdict."""
        if not self._connected:
            data = {**data, "gpu_state": None, "gpu_is_safe": None}
        gpu = self.query_one("#gpu", GPUPanel)
        gpu.update(gpu.render_data(
            data, power_history=list(self.power_history), health=self._last_health,
        ))
        protection = self.query_one("#protection", ProtectionPanel)
        protection.update(protection.render_data(data if self._connected else {}))

    # ------------------------------------------------------------------
    # What uses this machine
    # ------------------------------------------------------------------

    async def _read_programs(self) -> None:
        """Have this machine read, and wait only a moment for it.

        On a machine that swaps heavily a reading takes seconds. The rest of the screen,
        and the fan curve, go on with the last one meanwhile.
        """
        if self._reading_task is None or self._reading_task.done():
            self._reading_task = asyncio.create_task(self._read_programs_once())
        done, _ = await asyncio.wait({self._reading_task}, timeout=_WAIT_FOR_READING_S)
        if not done:
            self._show_programs()  # so that an old list says how old it is

    async def _read_programs_once(self) -> None:
        """Read this machine, with what the broker's last answers say about its PIDs."""
        try:
            view = broker_view(
                self._last_data if self._connected else None,
                self._last_process_snapshot,
                self._model_files,
            )
            self._reading = await asyncio.to_thread(self._programs.read, view)
            self._reading_failed, self._read_at = None, time.monotonic()
        except Exception as exc:
            self._reading, self._reading_failed = None, type(exc).__name__
        self._show_programs()

    def _show_programs(self) -> None:
        """Hand the last reading, and what there is to say about it, to an open ``[c]``."""
        # Declared as object: from Textual's own type, mypy takes the branch for unreachable.
        screen: object = self.screen
        if isinstance(screen, ProgramsScreen):
            screen.show(self._reading, self._programs_note())

    def _show_machine_alone(self) -> None:
        """What can be said while the broker is away: this machine still can run short."""
        self._update_cpu_and_memory()
        self._show_alerts(
            self._evaluate_alerts(self._last_data or {}) + self._machine_alerts(None, {})
        )

    def _update_cpu_and_memory(self) -> None:
        cpu_data = self._collector.get_cpu_data()
        memory = self.query_one("#memory", MemoryPanel)
        memory.update(memory.render_data(self._collector.get_memory_data()))
        cpu = self.query_one("#cpu", CPUPanel)
        cpu.update(
            cpu.render_data(
                {
                    "overall_pct": cpu_data.get("percent", 0.0),
                    "load_avg": cpu_data.get("load_avg"),
                    "freq_mhz": cpu_data.get("freq_mhz"),
                    "per_core": cpu_data.get("per_core"),
                },
                cpu_history=list(self._collector.cpu_history),
                programs=self._reading.programs if self._reading else None,
            )
        )

    def _programs_note(self) -> str:
        """What the reader of the program list has to know about it, or nothing."""
        if self._reading_failed:
            return f"This machine could not be read ({self._reading_failed})."
        age = time.monotonic() - self._read_at if self._read_at is not None else 0.0
        if age > max(10.0, 3 * self._interval):
            return f"This list is {age:.0f} s old: the machine is slow to answer."
        snapshot = self._last_process_snapshot
        if snapshot is None and self._failure is None:
            return ""  # nobody has asked the broker yet
        if not snapshot:
            return "The broker gives no answer, so models and the card are missing here."
        view = broker_view(None, snapshot)
        if view.too_old:
            return "This broker is too old to say which programs are models."
        if view.elsewhere:
            return (
                "The broker runs on another machine or in a container. "
                "This list is of the machine you are on."
            )
        return ""

    async def _learn_model_files(self, data: dict[str, Any]) -> None:
        """Ask for the files of the loaded models, which tell their runners apart.

        With one model and one runner there is nothing to tell apart. Each is asked for once
        while it is loaded.
        """
        names = [str(m.get("name")) for m in data.get("loaded_models") or [] if m.get("name")]
        known = {name: file for name, file in self._model_files.items() if name in names}
        roles = (self._last_process_snapshot or {}).get("own_pids") or {}
        runners = list(roles.values()).count("runner") if isinstance(roles, dict) else 0
        if self._connected and max(len(names), runners) > 1:
            for name in names:
                if name not in known:
                    known[name] = file_of_model(await self._client.show_model(name))
        self._model_files = known

    def _machine_alerts(
        self, status: dict[str, Any] | None, ledger: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """This machine's warnings as alerts. A new one pops up, once."""
        if self._reading is None:
            return []
        checks = self._machine_warnings.check(
            self._reading, status, self._last_process_snapshot if status else None, ledger,
            memory_pressure(),
        )
        active = [check for check in checks if check.verdict == "warn"]
        now = time.monotonic()
        for check in active:
            last, events = self._popped_up.get(check.key, (None, 0))
            is_new = check.key not in self._warned or check.events > events
            if is_new and (last is None or now - last > _POP_UP_AGAIN_S):
                self._popped_up[check.key] = (now, check.events)
                self.say(check.text, severity="warning", timeout=10)
        self._warned = {
            check.key: self._warned.get(check.key, time.time()) for check in active
        }
        return [
            {
                "severity": AlertPanel.SEVERITY_WARN,
                "message": check.text,
                "time": self._warned[check.key],
            }
            for check in active
        ]

    def action_programs(self) -> None:
        """Open the full list of programs, with the story of one of them."""
        self.push_screen(ProgramsScreen(self._reading, self._programs_note()))

    # ------------------------------------------------------------------
    # Alert evaluation
    # ------------------------------------------------------------------

    def _evaluate_alerts(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """What the broker's answer says that needs a look.

        Without an answer there is one thing to say. How hot the card was a while ago is
        still on the panels, marked as old.
        """
        if self._connected:
            found = self._broker_alerts(data)
        else:
            _label, cause = self._failure or ("", "no answer")
            found = [(
                ABOUT_BROKER, AlertPanel.SEVERITY_CRITICAL, f"No data from {self._url}: {cause}",
            )]
        if stuck := self._fan_trouble():
            found.append(("fan", AlertPanel.SEVERITY_CRITICAL, f"{stuck} {_KEEPS_TRYING}"))
        now = time.time()
        self._alert_since = {about: self._alert_since.get(about, now) for about, _, _ in found}
        alerts = [
            {
                "about": about,
                "severity": severity,
                "message": message,
                "time": self._alert_since[about],
            }
            for about, severity, message in found
        ]
        self.alert_history.extend(alerts)
        return alerts

    def _broker_alerts(self, data: dict[str, Any]) -> list[tuple[str, str, str]]:
        """Each alert as what it is about, how bad it is, and what it says."""
        warn, critical = AlertPanel.SEVERITY_WARN, AlertPanel.SEVERITY_CRITICAL
        found: list[tuple[str, str, str]] = []

        # The models' memory against the models' budget. The card's own figure holds the
        # desktop too, whose share has been taken off the budget already.
        if too_much := over_budget_gb(data):
            held, budget = models_gb(data) or 0.0, data["max_vram_gb"]
            found.append((
                "models",
                critical if too_much / budget * 100 > AlertPanel.VRAM_CRIT_PCT else warn,
                f"The models hold {held:.1f}GB, over their budget of {budget:.1f}GB",
            ))

        heat = figure((data.get("gpu") or {}).get("temperature_c"))
        limit = figure(data.get("max_temperature_c"))
        if heat is not None and limit is not None:
            if over(heat, limit):
                found.append((
                    ABOUT_HEAT, critical,
                    f"The GPU is at {heat:.0f}\u00b0C, over its limit of {limit:.0f}\u00b0C",
                ))
            elif heat >= limit - NEAR_HEAT_LIMIT_C:
                found.append((
                    ABOUT_HEAT, warn,
                    f"The GPU is at {heat:.0f}\u00b0C: work stops above {limit:.0f}\u00b0C",
                ))

        waits = int(figure(data.get("queue_depth")) or 0)
        if waits >= AlertPanel.QUEUE_CRIT:
            found.append(("queue", critical, f"Queue overloaded: {waits} requests wait"))
        elif waits >= AlertPanel.QUEUE_WARN:
            found.append(("queue", warn, f"Long queue: {waits} requests wait"))

        # The card can't be read: new work is paused, or an operator runs blind
        if data.get("gpu_state") == "unknown":
            reason = data.get("gpu_state_reason") or "no reason given"
            found.append((ABOUT_CARD, critical, f"The GPU can't be read: {reason}"))
        return found

    # ------------------------------------------------------------------
    # Auto-fan control
    # ------------------------------------------------------------------

    def _drive_fan(self, status: dict[str, Any] | None) -> None:
        """Let the curve act on the broker's answer of this moment, ``None`` without one.

        A fan that could not be given back comes first, whether the curve is on or not.
        """
        if self._fan_stuck:
            self._give_fan_back_again()
            return
        if not self._auto_fan_enabled:
            return
        if not fan_control_available():
            if self._fan_held is not None:  # the helper was there a moment ago
                self._apply_auto_fan(None)
            return
        gpu = _as_dict((status or {}).get("gpu"))
        if gpu.get("temperature_c") is not None:
            silent = gpu.get("fan_speed_pct") is None
            self._no_fan_speed = self._no_fan_speed + 1 if silent else 0
        why = self._why_no_fan_curve(gpu)
        if why:
            self._end_fan_curve(why)
            self._stop_fan_curve()
            return
        self._check_auto_fan(status, self._why_not_on_this(gpu))

    def _why_no_fan_curve(self, gpu: dict[str, Any]) -> str | None:
        """Why the curve can't work in this session, or ``None``."""
        if self._interval > _FAN_TRUSTS_A_READING_S / 2:
            return f"a refresh every {self._interval:.0f} s is too slow for it"
        machine = (self._last_process_snapshot or {}).get("machine")
        if machine is not None:
            self._broker_is_here = machine == machine_fingerprint()
            if not self._broker_is_here:
                return "the broker runs on another machine or in a container"
        if (figure(gpu.get("cards_found")) or 1) > 1:
            return "this machine has several cards, and the broker reads only one"
        if self._no_fan_speed >= _NO_FAN_SPEED_ENDS_IT:
            return "this card does not say how fast its fan runs"
        return None

    def _why_not_on_this(self, gpu: dict[str, Any]) -> str:
        """Why the curve must not act on this answer, or "".

        Until the broker has said which machine it runs on and how many cards there are,
        its temperature may be another card's.
        """
        if gpu.get("temperature_c") is None:
            return "no fresh GPU temperature"
        if not self._broker_is_here:
            if self._last_process_snapshot:
                return (
                    "the broker does not say which machine it runs on; "
                    "an older one has to be restarted"
                )
            return "the broker has not said yet which machine it runs on"
        if "cards_found" not in gpu:
            return "the broker does not say how many cards there are; restart it to update"
        if gpu["cards_found"] is None:
            return "the broker has not counted the cards yet"
        if gpu.get("fan_speed_pct") is None:
            return "no fresh fan speed"
        return ""

    def _end_fan_curve(self, why: str) -> None:
        """The curve switches itself off for this session.

        Heat can't raise a speed picked by hand any more, so the pick ends with it. Only a
        user who switches the curve off himself keeps his pick.
        """
        self._auto_fan_enabled = False
        self._manual_fan_speed = None
        self.say(f"The fan curve is off: {why}", severity="warning")

    def _stop_fan_curve(self) -> None:
        """Take the curve's speed off the fan, back to the speed picked by hand if any."""
        picked = self._manual_fan_speed
        if self._fan_stuck or self._auto_fan_speed is not None or self._fan_held != picked:
            # The curve holds the fan, or tried to and may have got half way.
            ok, msg = self._set_fan(picked or "auto")
            if not ok and not self._fan_stuck:
                self.say(f"Fan control failed: {msg}", severity="error")
        self._auto_fan_state = "idle"
        self._auto_fan_speed = None
        self._auto_fan_waits = ""

    def _check_auto_fan(self, data: dict[str, Any] | None, unfit: str = "") -> None:
        """Walk the GPU fan along the escalation curve, CPU-triggered.

        *data* is the broker's answer of this moment, ``None`` when there is none. *unfit*
        says why the curve must not go by it, else "".

        The CPU temperature decides when to engage and when to release the
        override (60→30%, 70→50%, 80→90%, >85→100%; release below the curve
        with ``_AUTO_FAN_HYSTERESIS_C`` of hysteresis). The GPU's own
        temperature demands at least the same steps.

        A fixed speed suspends the card's own fan curve, so it is held only
        while the card is known to choose no more by itself. Behind a fixed
        speed that choice can't be seen. So once the card is hotter than it was
        ever seen choosing at most this speed, it gets the fan back, and the
        curve looks again after ``_CARD_DECIDES_S``. Under work that comes in
        turns the choice never shows; ``_card_wants`` says what counts then. The
        card gets the fan back at once when a temperature is missing, and before
        the curve takes it for the first time, because somebody else may have
        left it at a fixed speed.

        A speed picked by hand is the least the curve asks for until Auto is
        pressed. After a failed write the curve does not take the fan again for
        ``_AUTO_FAN_RETRY_S``. Giving it back never waits for that.
        """
        if self._fan_stuck or not self._auto_fan_enabled or not fan_control_available():
            return
        gpu = _as_dict((data or {}).get("gpu"))
        gpu_temp = None if unfit else figure(gpu.get("temperature_c"))
        cpu_temp = self._collector.read_cpu_temp()
        manual = self._manual_fan_speed
        holds = self._auto_fan_speed is not None or self._fan_held is not None

        if gpu_temp is None or (cpu_temp is None and manual is None):
            missing = "GPU" if gpu_temp is None else "CPU"
            self._auto_fan_waits = unfit or f"no fresh {missing} temperature"
            self._card_readings.clear()
            if holds:
                self._apply_auto_fan(None)
                if self._fan_held is None:
                    self.say(
                        f"The card runs its fan itself again: {self._auto_fan_waits}",
                        severity="warning",
                    )
            return

        self._note_the_card(gpu_temp, None if holds else figure(gpu.get("fan_speed_pct")))
        if not holds and time.monotonic() < max(
            self._card_decides_until, self._auto_fan_retry_at
        ):
            return

        def pct(temp: float | None) -> int:
            return 0 if temp is None else int(_fan_band(temp) or 0)

        # *_up: band at the actual temperature (escalation). *_down: band as
        # if hotter by the hysteresis margin — only when even THIS lands
        # lower has the temperature genuinely left the applied band.
        margin = _AUTO_FAN_HYSTERESIS_C
        cpu_up = pct(cpu_temp)
        cpu_down = 0 if cpu_temp is None else pct(cpu_temp + margin)
        if manual is None and not (cpu_down if self._auto_fan_speed else cpu_up):
            # Engagement is CPU-driven; a hot GPU alone is the firmware's job.
            self._auto_fan_waits = ""
            if holds:
                self._apply_auto_fan(None)
            return

        least = int(manual or 0)
        target_up = max(cpu_up, pct(gpu_temp), least)
        target_down = max(cpu_down, pct(gpu_temp + margin), least)
        picked = manual if self._fan_held == manual else None
        current = int(self._auto_fan_speed or picked or 0)
        speed = target_up if target_up > current else min(target_down, current)

        if not holds and not self._fan_was_released:
            self._auto_fan_waits = "looking at what the card chooses"
            self._apply_auto_fan(None)
            return
        wants = self._card_wants()
        if holds:  # what the last look showed still counts while nobody can see the choice
            self._card_readings[-1] = self._card_readings[-1]._replace(fan=wants)
        gain = 0 if holds else 1 if manual else _FAN_GAIN_PCT
        if (speed < 100) if wants is None else (speed < wants + gain):
            self._auto_fan_waits = (
                "looking at what the card chooses" if wants is None
                else f"the card chooses up to {wants:.0f}% itself"
            )
            if holds:
                self._apply_auto_fan(None)
                if manual is not None and not self._card_chose and self._fan_held is None:
                    self.say(
                        "The card runs its fan itself for about half a minute, to show what "
                        f"it chooses. Then {manual}% is the least.",
                    )
            return
        self._auto_fan_waits = ""
        if speed != current:
            self._apply_auto_fan(str(speed))
        self._watch_fan()

    def _note_the_card(self, heat: float, fan: float | None) -> None:
        """Take down this reading, and the card's choice at this heat when the fan shows it.

        *fan* is ``None`` while the dashboard holds the fan. Before the card surely has it,
        its speed may be one that somebody else left. Right after that it may still be the
        speed that was held, until the fan is seen to leave it.
        """
        now = time.monotonic()
        old = self._fan_let_go
        may_be_old = now < self._card_decides_until and (
            old is None or fan is None or abs(fan - old) <= _STILL_PCT
        )
        if may_be_old or not self._fan_was_released:
            fan = None
        readings = self._card_readings
        if readings and now - readings[-1].at > _FAN_TRUSTS_A_READING_S:
            readings.clear()  # the curve was off meanwhile; a fan on its way up is no choice
        while len(readings) > 1 and readings[1].at <= now - _AFTER_A_PEAK_S:
            readings.popleft()
        readings.append(_CardReading(now, heat, fan))
        settling = self._last_readings(_FAN_SETTLES_S)
        before = settling[0]
        if fan is None or before.fan is None or before.at > now - _FAN_SETTLES_S:
            return
        if fan - before.fan <= _STILL_PCT:
            self._card_chose[min(reading.heat for reading in settling)] = fan

    def _last_readings(self, seconds: float) -> list[_CardReading]:
        """The readings since so long ago, with the one that held at that moment."""
        since = time.monotonic() - seconds
        last: list[_CardReading] = []
        for reading in reversed(self._card_readings):
            last.insert(0, reading)
            if reading.at <= since:
                break
        return last

    def _card_wants(self) -> float | None:
        """The most the card can choose for its fan now, or ``None`` when that is unknown.

        A hotter card never chooses less, so what it chose at this heat or a greater one
        is the most it chooses now.

        Under work that comes in turns the fan is always on its way, and its choice at the
        peaks never shows. Then the fastest fan of the last turns counts instead, up to the
        heat they reached. That can be less than the choice, so it does not count for a
        card that stays hotter than where its choice is known.
        """
        readings = list(self._card_readings)
        if not readings:
            return None
        now, heat = time.monotonic(), readings[-1].heat
        chose = min((speed for at, speed in self._card_chose.items() if at >= heat), default=None)
        known = max(self._card_chose, default=0.0)
        if self._fan_held is not None:
            if chose is not None:
                return chose
            if heat > max((reading.heat for reading in readings[:-1]), default=0.0):
                return None
        else:
            # The next turn may get as hot as the last ones, and the fan has to stay then.
            peak = max(reading.heat for reading in readings)
            if peak <= known:
                return chose
            if heat == peak > self._last_readings(_FAN_SETTLES_S)[0].heat:
                return None  # still getting hotter
            by_turns = chose is None or peak > known + _STILL_C
            if by_turns and not self._manual_fan_speed and now < readings[0].at + _AFTER_A_PEAK_S:
                return None
        turn = self._last_readings(_A_TURN_S)
        if turn[0].at <= now - _A_TURN_S and min(reading.heat for reading in turn) > known:
            return None
        seen = [(reading.heat, reading.fan) for reading in readings if reading.fan is not None]
        if not seen or heat > max(seen)[0] + _STILL_C:
            return None
        return max(self._card_chose.get(known, 0.0), *(fan for _heat, fan in seen))

    def _watch_fan(self) -> None:
        """See to a held fan again after a while, even if no refresh comes by then.

        Not to one that the user holds with the curve off: that is his own order.
        """
        if self._fan_deadline is not None:
            self._fan_deadline.cancel()
            self._fan_deadline = None
        if self._fan_stuck:
            wait = max(0.0, self._fan_release_at - time.monotonic())
        elif self._fan_held is not None and self._auto_fan_enabled:
            wait = _FAN_TRUSTS_A_READING_S
        else:
            return
        self._fan_deadline = asyncio.get_running_loop().call_later(wait, self._drive_fan, None)

    def _set_fan(self, speed: str) -> tuple[bool, str]:
        """Set the fan while the dashboard runs, and see to what comes of it.

        A speed that could not be set leaves the fan at one that nobody chose for this
        heat, or half taken. So the card gets it back at once.
        """
        was_stuck = bool(self._fan_stuck)
        success, message = self._write_fan(speed)
        if self._fan_stuck and speed != "auto":
            self._write_fan("auto")
        self._watch_fan()
        stuck = self._fan_trouble()
        if stuck and not was_stuck:
            self.say(f"{stuck} {_KEEPS_TRYING}", severity="error")
        return success, message

    def _write_fan(self, speed: str) -> tuple[bool, str]:
        """Set the fan, and remember who runs it now."""
        started = time.monotonic()
        success, message = set_fan_speed(speed)
        now = time.monotonic()
        if speed == "auto":
            if success:
                self._fan_let_go = float(self._fan_held) if self._fan_held else None
                self._fan_held = None
                self._auto_fan_speed = None
                self._auto_fan_state = "idle"
                self._fan_was_released = True
                self._card_decides_until = now + _CARD_DECIDES_S
                # What was seen before belongs to another look, but for the heat of now.
                while len(self._card_readings) > 1:
                    self._card_readings.popleft()
                if self._card_readings:
                    self._card_readings[0] = self._card_readings[0]._replace(fan=None)
        elif success or fan_write_started(message):
            # A write that fails part way may hold the fan already: the card's own
            # curve is suspended before the first speed is set.
            self._fan_held = speed
        self._fan_stuck = "" if success or self._fan_held is None else message
        self._fan_release_at = now + max(_RELEASE_AGAIN_S, 2 * (now - started))
        return success, message

    def _give_fan_back_again(self) -> None:
        """Try once more to give the fan back, when it is time for that."""
        if time.monotonic() < self._fan_release_at:
            self._watch_fan()
            return
        success, _message = self._set_fan("auto")
        if success:
            self.say("The card runs its fan itself again")

    def _fan_trouble(self) -> str | None:
        """What to tell the user while the card may not have its fan back, else ``None``."""
        if not self._fan_stuck:
            return None
        return f"The GPU fan may still be held at {self._fan_held}%: {self._fan_stuck}."

    def release_fan(self) -> str | None:
        """Give the fan back to the card if this dashboard holds it, when it ends.

        Returns what to tell the user when that failed, else ``None``.
        """
        if self._fan_deadline is not None:
            self._fan_deadline.cancel()
        if self._fan_held is None:
            return None
        self._write_fan("auto")
        stuck = self._fan_trouble()
        return f"{stuck} Start the dashboard again and pick Auto in [f]." if stuck else None

    async def _refresh_running_code(self) -> None:
        """Learn which code the broker runs, and whether a restart would change it.

        Asked every half minute at most: it changes only when the broker restarts
        or someone commits.
        """
        now = time.monotonic()
        last = self._running_code_checked_at
        if last is not None and now - last < _RUNNING_CODE_EVERY_S:
            return
        self._running_code_checked_at = now
        self._running_version = _as_dict(await self._client.get_version())

    def _apply_auto_fan(self, speed: str | None) -> None:
        """Set the fan to ``speed`` (None = the card's own control) and track the state."""
        success, msg = self._set_fan(speed if speed is not None else "auto")
        if success:
            if speed is not None:
                self._auto_fan_speed = speed
                self._auto_fan_state = "cooling"
        elif msg == FAN_HELPER_MISSING:  # a later try to take the fan would end the same way
            self._end_fan_curve(msg)
        elif speed is not None or not self._fan_stuck:
            self._auto_fan_retry_at = time.monotonic() + _AUTO_FAN_RETRY_S
            self.say(
                f"Auto-fan failed, retrying in {_AUTO_FAN_RETRY_S:.0f}s: {msg}",
                severity="warning",
            )

    # ------------------------------------------------------------------
    # Action methods
    # ------------------------------------------------------------------

    def action_layout_compact(self) -> None:
        """Switch to compact layout."""
        self._layout_mode = "compact"
        self._apply_layout()

    def action_layout_standard(self) -> None:
        """Switch to standard layout."""
        self._layout_mode = "standard"
        self._apply_layout()

    def action_layout_full(self) -> None:
        """Switch to full layout."""
        self._layout_mode = "full"
        self._apply_layout()

    def action_toggle_secondary(self) -> None:
        """Toggle secondary panels (only effective in [3] full layout)."""
        if self._layout_mode != "full":
            self.say(
                "Secondary panels require [3] full layout",
                severity="warning",
            )
            return
        self._show_secondary = not self._show_secondary
        self._apply_layout()

    def action_sparkline_wider(self) -> None:
        """Increase sparkline width by 5 chars."""
        from bastion.dashboard import helpers
        helpers.SPARKLINE_WIDTH = min(helpers.SPARKLINE_WIDTH + 5, 60)
        self.say(f"Sparkline width: {helpers.SPARKLINE_WIDTH} chars")

    def action_sparkline_narrower(self) -> None:
        """Decrease sparkline width by 5 chars."""
        from bastion.dashboard import helpers
        helpers.SPARKLINE_WIDTH = max(helpers.SPARKLINE_WIDTH - 5, 5)
        self.say(f"Sparkline width: {helpers.SPARKLINE_WIDTH} chars")

    def action_history_longer(self) -> None:
        """Increase history length by 30 samples."""
        from bastion.dashboard import helpers
        helpers.HISTORY_LEN = min(helpers.HISTORY_LEN + 30, 600)
        self._resize_histories(helpers.HISTORY_LEN)
        secs = helpers.HISTORY_LEN * self._interval
        self.say(f"History: {helpers.HISTORY_LEN} samples (~{secs:.0f}s)")

    def action_history_shorter(self) -> None:
        """Decrease history length by 30 samples."""
        from bastion.dashboard import helpers
        helpers.HISTORY_LEN = max(helpers.HISTORY_LEN - 30, 30)
        self._resize_histories(helpers.HISTORY_LEN)
        secs = helpers.HISTORY_LEN * self._interval
        self.say(f"History: {helpers.HISTORY_LEN} samples (~{secs:.0f}s)")

    def _resize_histories(self, new_maxlen: int) -> None:
        """Resize all history deques to a new maxlen, preserving data."""
        for attr in (
            "vram_history", "temp_history", "queue_history",
            "power_history", "throughput_history", "swap_rate_history",
            "latency_p50_history", "latency_p95_history",
            "ollama_latency_history",
        ):
            old = getattr(self, attr)
            new = deque(old, maxlen=new_maxlen)
            setattr(self, attr, new)
        # Also resize collector histories
        for attr in ("cpu_history", "net_recv_history", "net_sent_history"):
            old = getattr(self._collector, attr)
            new = deque(old, maxlen=new_maxlen)
            setattr(self._collector, attr, new)

    async def action_refresh(self) -> None:
        """Force an immediate data refresh."""
        self._backoff_until = 0.0
        await self.refresh_data()

    def action_help(self) -> None:
        """Show the help modal."""
        self.push_screen(HelpModal())

    def action_fan_control(self) -> None:
        """Open fan control modal."""

        def _handle_fan(speed: str) -> None:
            if not speed:
                return
            if speed == "toggle-auto":
                self._auto_fan_enabled = not self._auto_fan_enabled
                if self._auto_fan_enabled:
                    self._watch_fan()  # a pick is the curve's from now on
                else:
                    self._stop_fan_curve()
                return
            wants = self._card_wants() if self._auto_fan_enabled and speed != "auto" else None
            if wants is not None and int(speed) < wants:
                self.say(
                    f"The card may choose up to {wants:.0f}% itself now, so it keeps its fan. "
                    f"{speed}% is the least from now on. Switch the auto-trigger off to hold "
                    f"{speed}% whatever the card wants.",
                )
                success, msg = self._set_fan("auto") if self._fan_held else (True, "")
            else:
                success, msg = self._set_fan(speed)
            # Auto releases a hand-picked floor, and the curve starts again
            # from BIOS auto; any other speed becomes the curve's floor.
            if speed == "auto":
                self._manual_fan_speed = None
            if not success:
                self.say(f"Fan control failed: {msg}", severity="error")
                return
            if speed != "auto":
                self._manual_fan_speed = speed
            self._auto_fan_speed = None
            self._auto_fan_waits = ""
            self._auto_fan_state = "idle"
            self._auto_fan_retry_at = 0.0

        self.push_screen(FanControlModal(), callback=_handle_fan)

    def _why_no_gpu_kill(self) -> str | None:
        """Why [g] has nothing to offer now, or ``None`` when its PIDs are of this machine."""
        snapshot = self._last_process_snapshot
        if not snapshot:
            return "The broker gave no list of GPU programs"
        machine = snapshot.get("machine")
        if machine is None:
            return (
                "The broker does not say which machine its programs run on (an older one "
                "never does), so none can be ended from here"
            )
        if machine != machine_fingerprint():
            return (
                "These programs run on another machine or in a container. "
                "Open a dashboard there to end one"
            )
        return None

    def action_gpu_kill(self) -> None:
        """Open GPU process list for killing."""
        blocked = self._why_no_gpu_kill()
        if blocked:
            self.say(blocked, severity="warning")
            return
        # What is offered now is what can be picked. The list is renewed underneath while
        # the window is open, and a PID in the new one may be another program. The PIDs
        # are this machine's, so its own kernel names them, not the answer.
        offered = GPUProcessListModal.rows_from_snapshot(self._last_process_snapshot)
        for row in offered:
            row["name"] = kernel_name(int(row["pid"])) or ""

        def _handle_process_select(pid: str) -> None:
            if not pid:
                return
            proc = next((row for row in offered if row["pid"] == pid), None)
            if proc is None:
                self.say(f"Process {pid} no longer exists", severity="warning")
                return
            started = proc["start_ticks"]

            def _handle_kill_confirm(action: str) -> None:
                if not action:
                    return
                # Linux hands a PID out again, and this dialog may have been open for
                # long. Checked last, so nothing can come in between.
                if started is None or start_ticks(int(pid)) != started:
                    self.say(
                        f"Nothing was killed: PID {pid} can't be confirmed as the "
                        "program you picked",
                        severity="warning",
                    )
                    return
                try:
                    sig = signal.SIGKILL if action == "kill-9" else signal.SIGTERM
                    os.kill(int(pid), sig)
                    self.say(f"Sent {sig.name} to PID {pid}")
                except (ProcessLookupError, PermissionError) as exc:
                    self.say(f"Kill failed: {exc}", severity="error")

            self.push_screen(
                ConfirmGPUKillModal(
                    pid=proc["pid"],
                    name=proc["name"],
                    vram_mb=proc["vram_mb"],
                    role=proc["role"],
                ),
                callback=_handle_kill_confirm,
            )

        self.push_screen(GPUProcessListModal(offered), callback=_handle_process_select)

    def action_preload(self) -> None:
        """Open model selection for preloading."""
        if self._last_data is None:
            self.say("No broker data available", severity="warning")
            return

        self.run_worker(self._choose_preload())

    async def _choose_preload(self) -> None:
        """Ask the broker which models can be loaded, and offer them."""
        try:
            catalog = await self._client.fetch_catalog()
        except Exception as exc:
            self.say(f"Can't list the models: {error_text(exc)}", severity="error")
            return

        installed = catalog.get("installed_models")
        registered = [m.get("name", "") for m in catalog.get("models", [])]
        # An older broker sends neither list; its registry is the next best thing.
        offered = registered if installed is None else installed
        loaded = {model_key(name) for name in catalog.get("loaded_models", [])}
        candidates = sorted(n for n in offered if n and model_key(n) not in loaded)
        if not candidates:
            if installed is None:
                message = "The installed models could not be listed: Ollama did not answer"
            elif installed:
                message = "Every installed model is already loaded"
            else:
                message = "Ollama has no models installed"
            self.say(message, severity="warning")
            return

        def _handle_model(model: str | None) -> None:
            if model:
                self.say(f"Loading {model} ...")
                self.run_worker(self._do_preload(model))

        self.push_screen(
            ModelSelectModal("Select model to preload", candidates),
            callback=_handle_model,
        )

    async def _do_preload(self, model: str) -> None:
        """Execute preload request."""
        try:
            result = await self._client.post_preload(model)
            status = result.get("status")
            if status:
                self.say(f"Preload: {status}")
            else:
                detail = result.get("detail") or result.get("error") or "unknown response"
                self.say(f"Preload failed: {detail}", severity="warning")
        except Exception as exc:
            self.say(f"Preload failed: {error_text(exc)}", severity="error")

    def action_unload(self) -> None:
        """Open model selection for unloading."""
        if self._last_data is None:
            self.say("No broker data available", severity="warning")
            return

        loaded = self._last_data.get("loaded_models", [])
        names = [m.get("name", "") for m in loaded if m.get("name")]

        if not names:
            self.say("No models loaded to unload", severity="warning")
            return

        def _handle_model(model: str) -> None:
            if model:
                self.run_worker(self._do_unload(model))

        self.push_screen(
            ModelSelectModal("Select model to unload", names),
            callback=_handle_model,
        )

    async def _do_unload(self, model: str) -> None:
        """Execute unload request."""
        try:
            result = await self._client.post_unload(model)
            status = result.get("status")
            ok = status not in (None, "", "failed")
            if ok:
                self.say(f"Unload: {status}")
            else:
                detail = result.get("detail") or result.get("error") or status or "unknown response"
                self.say(f"Unload failed: {detail}", severity="warning")
        except Exception as exc:
            self.say(f"Unload failed: {error_text(exc)}", severity="error")

    def _confirm_control(
        self,
        path: str,
        action_name: str,
        details: str,
        run: Callable[[str | None], Coroutine[Any, Any, None]],
    ) -> None:
        """Confirm a safety control, asking for the management token if *path* needs it.

        The broker lists the token-guarded controls on ``/broker/status``. An older
        broker, one whose gate is off, or one whose hash is broken gets the plain
        dialog: no token would help there, and any refusal is shown as it comes.
        """
        gate = (self._last_data or {}).get("management_gate") or {}
        if gate.get("state") == "on" and path in (gate.get("control_paths") or []):

            def _handle_token(token: str | None) -> None:
                if token:
                    self.run_worker(run(token), exclusive=True)

            self.push_screen(TokenPromptModal(action_name, details), callback=_handle_token)
            return

        def _handle_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self.run_worker(run(None), exclusive=True)

        self.push_screen(ConfirmActionModal(action_name, details), callback=_handle_confirm)

    def action_drain(self) -> None:
        """Drain the scheduler, or resume it when it is draining."""
        state = self._last_data.get("state", "") if self._last_data else ""
        if state == "draining":
            path = "/broker/resume"
            action_name = "Resume Scheduling"
            details = "Resume the scheduler from drain mode?"
        else:
            path = "/broker/drain"
            action_name = "Drain Mode"
            details = "Pause the scheduler? No new requests will be dispatched."
        self._confirm_control(
            path, action_name, details, lambda token: self._do_drain(state, token),
        )

    async def _do_drain(self, current_state: str, token: str | None = None) -> None:
        """Execute drain/resume toggle."""
        try:
            if current_state == "draining":
                result = await self._client.post_resume(token)
            else:
                result = await self._client.post_drain(token)
            status = result.get("status")
            if result.get("warning"):
                self.say(f"Drain toggle: {status} — {result['warning']}", severity="warning")
            elif status in ("draining", "running"):
                self.say(f"Drain toggle: {status}")
            else:
                detail = result.get("detail") or result.get("error") or "unknown response"
                self.say(f"Drain toggle failed: {detail}", severity="warning")
        except Exception as exc:
            self.say(f"Drain toggle failed: {error_text(exc)}", severity="error")

    def action_service_restart(self) -> None:
        """Restart the broker via POST /broker/control/restart (ADR-006 call-7).

        Replaces the former privileged shellout — the broker gracefully
        drains and re-execs itself; no elevated grant needed.
        """
        self._confirm_control(
            "/broker/control/restart",
            "Restart Broker",
            "Restart the broker via its control endpoint?",
            self._do_restart,
        )

    async def _do_restart(self, token: str | None = None) -> None:
        """Ask the broker to restart itself."""
        try:
            result = await self._client.post_restart(token)
            if result.get("status") == "restarting":
                self.say("Broker restart requested (graceful re-exec)")
            else:
                detail = result.get("detail") or result.get("error") or "unknown response"
                self.say(f"Restart failed: {detail}", severity="warning")
        except Exception as exc:
            self.say(f"Restart failed: {error_text(exc)}", severity="error")
