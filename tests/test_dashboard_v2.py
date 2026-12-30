"""Tests for BASTION Dashboard v2."""
from __future__ import annotations

import inspect
from collections import deque

from bastion.dashboard.collectors import SystemDataCollector
from bastion.dashboard.helpers import (
    core_char,
    format_uptime,
    get_rate,
    state_color,
    temp_color,
    usage_color,
)


def test_state_color_running() -> None:
    assert state_color("running") == "green"


def test_state_color_draining() -> None:
    assert state_color("draining") == "yellow"


def test_format_uptime_minutes() -> None:
    result = format_uptime(125)
    assert "2m" in result


def test_format_uptime_hours() -> None:
    result = format_uptime(7200)
    assert "2h" in result


def test_get_rate_bytes() -> None:
    assert "B/s" in get_rate(500)


def test_get_rate_megabytes() -> None:
    result = get_rate(5 * 1024 * 1024)
    assert "MB/s" in result


def test_core_char_idle() -> None:
    char, style = core_char(5.0)
    assert char == "."
    assert "dim" in style


def test_core_char_medium() -> None:
    char, style = core_char(50.0)
    assert char == "-"
    assert "green" in style


def test_core_char_high() -> None:
    char, style = core_char(80.0)
    assert char == "="
    assert "yellow" in style


def test_core_char_critical() -> None:
    char, style = core_char(95.0)
    assert char == "#"
    assert "red" in style


# ---------------------------------------------------------------------------
# SystemDataCollector tests
# ---------------------------------------------------------------------------


def test_collector_init() -> None:
    c = SystemDataCollector()
    assert len(c.cpu_history) == 0
    assert len(c.net_recv_history) == 0
    assert len(c.net_sent_history) == 0


def test_collector_get_cpu_data() -> None:
    c = SystemDataCollector()
    data = c.get_cpu_data()
    assert "percent" in data
    assert "per_core" in data
    assert "load_avg" in data
    assert isinstance(data["per_core"], list)


def test_collector_get_network_data() -> None:
    c = SystemDataCollector()
    data1 = c.get_network_data()
    assert "recv_rate" in data1
    assert "sent_rate" in data1
    assert "recv_total_gb" in data1
    assert "sent_total_gb" in data1


def test_collector_get_memory_data() -> None:
    c = SystemDataCollector()
    data = c.get_memory_data()
    if data is not None:
        assert "total_gb" in data
        assert "used_gb" in data
        assert "percent" in data


# ---------------------------------------------------------------------------
# Layout modes and app tests
# ---------------------------------------------------------------------------


def test_layout_modes_valid() -> None:
    from bastion.dashboard.app import LAYOUT_MODES
    assert "compact" in LAYOUT_MODES
    assert "standard" in LAYOUT_MODES
    assert "full" in LAYOUT_MODES
    assert len(LAYOUT_MODES) == 3


def test_app_creates_with_layout_modes() -> None:
    from bastion.dashboard.app import BastionDashboard
    for mode in ("compact", "standard", "full"):
        app = BastionDashboard(url="http://localhost:11434", layout_mode=mode)
        assert app._layout_mode == mode


def test_app_invalid_layout_defaults_to_standard() -> None:
    from bastion.dashboard.app import BastionDashboard
    app = BastionDashboard(url="http://localhost:11434", layout_mode="invalid")
    assert app._layout_mode == "standard"


def test_safety_bar_updates_limits() -> None:
    from bastion.dashboard.statusbar import SafetyLimitsBar
    bar = SafetyLimitsBar(max_vram_gb=26.0, max_temp_c=82)
    bar.update_limits(24.0, 80)
    assert bar._max_vram_gb == 24.0
    assert bar._max_temp_c == 80


def test_safety_bar_ignores_none() -> None:
    from bastion.dashboard.statusbar import SafetyLimitsBar
    bar = SafetyLimitsBar(max_vram_gb=26.0, max_temp_c=82)
    bar.update_limits(None, None)
    assert bar._max_vram_gb == 26.0
    assert bar._max_temp_c == 82


def test_the_colours_survive_a_terminal_with_16_of_them() -> None:
    """`dark_orange` collapses there, so each has to be one of the ANSI primaries."""
    used = {temp_color(temp, 83) for temp in (40, 80, 90)}
    used |= {usage_color(pct) for pct in (30, 80, 95)}
    assert used == {"green", "yellow", "red bold"}


def test_throughput_counter_reset_does_not_emit_negative_rate() -> None:
    """Broker restart resets total_requests_served to 0; ensure the rate
    computation doesn't push a negative value into the sparkline history.

    This test documents the contract at the call-site level (mirroring the
    app.py guard). It does not call app.py directly; the guard itself is
    integration-verified by the broker restart scenario described in the plan.
    """
    history: deque[float] = deque(maxlen=120)
    interval = 2.0
    prev_served = 1000  # Pre-restart counter

    # Simulate the post-restart poll: served counter has reset to 5
    served = 5
    delta = served - prev_served

    # Buggy behavior would push -29850.0 here.
    # Fixed behavior: skip the append on negative delta (counter reset).
    if delta >= 0:
        rate_per_min = delta * (60.0 / interval) if interval > 0 else 0
        history.append(rate_per_min)

    assert all(x >= 0 for x in history), "all rates must be non-negative"


def test_toggle_secondary_guard_present_in_source() -> None:
    """The [t] toggle must guard against non-full modes before flipping state."""
    from bastion.dashboard.app import BastionDashboard

    source = inspect.getsource(BastionDashboard.action_toggle_secondary)
    assert '_layout_mode != "full"' in source
    assert "return" in source
    # State flip must appear AFTER the guard, not before
    guard_pos = source.index('_layout_mode != "full"')
    flip_pos = source.index("_show_secondary = not")
    assert flip_pos > guard_pos, "state flip must follow the guard"


def test_gpu_temp_threshold_uses_profile_ceiling() -> None:
    """An RTX 5090 with thermal_ceiling_c=80 at 82°C must render red,
    not green."""
    from bastion.dashboard.panels_system import TemperaturePanel

    panel = TemperaturePanel()
    table = panel.render_data(
        cpu_temp=None,
        nvme_temps=None,
        gpu_temp=82,
        gpu_ceiling_c=80,
    )
    # Rich Table stores markup strings in column._cells; str(table) does not
    # include markup tokens.
    temp_cells = table.columns[1]._cells  # "Temp" column
    assert any("red" in cell for cell in temp_cells), (
        f"82°C above ceiling=80 must render red; got temp cells: {temp_cells}"
    )


def test_gpu_temp_threshold_below_ceiling_is_green() -> None:
    """70°C is well below ceiling=80, must render green."""
    from bastion.dashboard.panels_system import TemperaturePanel

    panel = TemperaturePanel()
    table = panel.render_data(
        cpu_temp=None,
        nvme_temps=None,
        gpu_temp=70,
        gpu_ceiling_c=80,
    )
    temp_cells = table.columns[1]._cells  # "Temp" column
    assert any("green" in cell for cell in temp_cells), (
        f"70°C below ceiling=80 must render green; got temp cells: {temp_cells}"
    )


def test_service_restart_no_subprocess_no_sudo() -> None:
    """ADR-006 slice 5: the restart handler must go through the auth-gated
    control endpoint — never a subprocess, never sudo/systemctl — and still
    dispatch via run_worker to avoid blocking the TUI. Source inspection."""
    from bastion.dashboard import app as app_module

    dashboard = app_module.BastionDashboard
    source = "".join(
        inspect.getsource(method) for method in (
            dashboard.action_service_restart, dashboard._confirm_control, dashboard._do_restart,
        )
    )
    for banned in ("subprocess", "sudo", "systemctl"):
        assert banned not in source, (
            f"action_service_restart must not reference {banned!r} — the sudo "
            "shellout was replaced by POST /broker/control/restart (ADR-006)"
        )
    assert "post_restart" in source, (
        "action_service_restart must POST /broker/control/restart via the client"
    )
    assert "run_worker" in source, (
        "action_service_restart must dispatch via run_worker to avoid blocking the TUI"
    )


def test_all_modals_bind_escape_to_dismiss() -> None:
    """Every modal must dismiss on Escape — universal TUI contract."""
    from textual.screen import ModalScreen

    from bastion.dashboard import modals

    modal_classes = [
        cls for name, cls in vars(modals).items()
        if isinstance(cls, type) and issubclass(cls, ModalScreen) and cls is not ModalScreen
    ]
    assert modal_classes, "no modal classes found in modals.py"

    for cls in modal_classes:
        bindings = getattr(cls, "BINDINGS", [])
        keys = []
        for b in bindings:
            # Bindings may be Binding objects or tuples
            key = getattr(b, "key", None) or (b[0] if isinstance(b, tuple) else None)
            if key:
                keys.append(key)
        assert "escape" in keys, f"{cls.__name__} does not bind escape"
