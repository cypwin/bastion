"""Modal dialogs for the BASTION dashboard."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label

# Re-exported as a patch seam: tests patch ``modals.SystemDataCollector`` to verify
# the GPU-process modal reads the cached snapshot without spawning a subprocess
# (the modal itself no longer references it after the T1 refactor).
from bastion.dashboard.collectors import SystemDataCollector  # noqa: F401

# ---------------------------------------------------------------------------
# Fan control constants and helper
# ---------------------------------------------------------------------------

FAN_WRAPPER_PATH = (
    Path(__file__).resolve().parent.parent.parent.parent
    / "scripts"
    / "gpu_fan_control_wrapper.py"
)
FAN_PYTHON_PATH = Path(sys.executable)

# The sudo path runs a root-owned copy of the wrapper with the system python,
# installed by scripts/install-fan-helper.sh together with a sudoers rule for
# exactly these commands. Never the repo copy or the conda python: both are
# user-writable, so a passwordless rule for them is root for anything running
# as the user.
FAN_HELPER_PATH = Path("/usr/local/libexec/bastion/gpu_fan_control_wrapper.py")
FAN_HELPER_PYTHON = Path("/usr/bin/python3")
FAN_HELPER_MISSING = (
    "fan writes need root: install the fan helper with "
    "'sudo scripts/install-fan-helper.sh'"
)
FAN_WRAPPER_MISSING = "fan control wrapper not found (requires source install)"
# What the wrapper says when it stopped before its first write to the card.
_FAN_WRAPPER_GAVE_UP_EARLY = (
    "Error: could not list GPUs and fans",
    "Error: nvidia-settings lists no",
)


def fan_write_started(message: str) -> bool:
    """False when this failure of :func:`set_fan_speed` can't have touched the fan."""
    return message not in (FAN_HELPER_MISSING, FAN_WRAPPER_MISSING) and not message.startswith(
        _FAN_WRAPPER_GAVE_UP_EARLY
    )


def fan_control_available(use_sudo: bool | None = None) -> bool:
    """Whether somebody set up fan control here, in the way that is in use.

    That is the installed helper, or with ``BASTION_FAN_CONTROL=direct`` the repo
    wrapper. The wrapper alone says nothing: every checkout has it. Fan control also
    needs ``nvidia-settings``, X11 and the helper's sudoers rule, which show only when
    a speed is set.
    """
    return (FAN_HELPER_PATH if _resolve_fan_use_sudo(use_sudo) else FAN_WRAPPER_PATH).exists()


def _resolve_fan_use_sudo(use_sudo: bool | None) -> bool:
    """Decide whether to run the fan wrapper through ``sudo``.

    An explicit ``use_sudo`` argument wins. Otherwise the ``BASTION_FAN_CONTROL``
    environment variable selects the mode: ``direct`` runs the repo wrapper as
    the current session user (Coolbits on X11 — only for nvidia-settings
    releases that still set fans through the X server; current ones go through
    NVML, which needs root), anything else (default) runs the installed helper
    through ``sudo -n``.
    """
    if use_sudo is not None:
        return use_sudo
    return os.environ.get("BASTION_FAN_CONTROL", "sudo").strip().lower() != "direct"


def set_fan_speed(speed: str, *, use_sudo: bool | None = None) -> tuple[bool, str]:
    """Set GPU fan speed via the wrapper script.

    By default the root-owned helper runs under ``sudo -n``: a missing sudoers
    rule fails at once instead of prompting for a password inside the TUI. Set
    ``BASTION_FAN_CONTROL=direct`` (or pass ``use_sudo=False``) to run the repo
    wrapper as the logged-in user instead — the Coolbits path, for drivers
    whose nvidia-settings still sets fans through the X server.

    Returns
    -------
    tuple[bool, str]
        ``(success, message)``
    """
    use_sudo = _resolve_fan_use_sudo(use_sudo)
    if use_sudo and FAN_WRAPPER_PATH.exists() and not FAN_HELPER_PATH.exists():
        return False, FAN_HELPER_MISSING
    if not fan_control_available(use_sudo):
        return False, FAN_WRAPPER_MISSING
    if use_sudo:
        cmd = ["sudo", "-n", str(FAN_HELPER_PYTHON), "-I", str(FAN_HELPER_PATH), speed]
    else:
        cmd = [str(FAN_PYTHON_PATH), str(FAN_WRAPPER_PATH), speed]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return True, result.stdout.strip()
        if use_sudo and "password is required" in result.stderr:
            return False, FAN_HELPER_MISSING  # helper present, sudoers rule not
        return False, result.stderr.strip() or "unknown error"
    except subprocess.TimeoutExpired:
        return False, "fan control timed out"
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# Confirm action modal
# ---------------------------------------------------------------------------

class ConfirmActionModal(ModalScreen[bool]):
    """Generic confirmation dialog for destructive actions."""

    AUTO_FOCUS = "#confirm-no"  # one Enter too many must do nothing

    BINDINGS = [Binding("escape", "dismiss_cancel", "Cancel", show=False)]

    DEFAULT_CSS = """
    ConfirmActionModal {
        align: center middle;
    }

    #confirm-dialog {
        width: 60;
        height: auto;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }

    #confirm-buttons {
        width: 100%;
        height: auto;
        align: center middle;
    }

    Button {
        margin: 0 2;
    }
    """

    def __init__(self, action: str, details: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.action_name = action
        self.action_details = details

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-dialog"):
            yield Label(f"Confirm: {self.action_name}", id="confirm-title")
            yield Label(self.action_details, id="confirm-details")
            with Horizontal(id="confirm-buttons"):
                yield Button("Confirm", variant="error", id="confirm-yes")
                yield Button("Cancel", variant="primary", id="confirm-no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-yes")

    def action_dismiss_cancel(self) -> None:
        self.dismiss(False)


class TokenPromptModal(ModalScreen[str]):
    """Confirm a safety control by typing the management token.

    Dismisses with the token, or with ``""`` when cancelled or left empty. The
    caller uses it for one request; nothing keeps it. It starts in the empty input,
    where an Enter cancels like any other dialog's first Enter.
    """

    BINDINGS = [Binding("escape", "dismiss_cancel", "Cancel", show=False)]

    DEFAULT_CSS = """
    TokenPromptModal {
        align: center middle;
    }

    #token-dialog {
        width: 70;
        height: auto;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }

    #token-buttons {
        width: 100%;
        height: auto;
        align: center middle;
    }
    """

    def __init__(self, action: str, details: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.action_name = action
        self.action_details = details

    def compose(self) -> ComposeResult:
        with Vertical(id="token-dialog"):
            yield Label(f"Confirm: {self.action_name}", id="token-title")
            yield Label(self.action_details, id="token-details")
            yield Label("This control needs the management token. Paste it, then Enter.")
            yield Input(password=True, placeholder="management token", id="token-input")
            with Horizontal(id="token-buttons"):
                yield Button("Confirm", variant="error", id="token-yes")
                yield Button("Cancel", variant="primary", id="token-no")

    def on_mount(self) -> None:
        self.query_one("#token-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "token-yes":
            self.dismiss(self.query_one("#token-input", Input).value.strip())
        else:
            self.dismiss("")

    def action_dismiss_cancel(self) -> None:
        self.dismiss("")


# ---------------------------------------------------------------------------
# Model selection modal
# ---------------------------------------------------------------------------

class ModelSelectModal(ModalScreen[str]):
    """Modal to select a model from a list."""

    AUTO_FOCUS = "#cancel"

    BINDINGS = [Binding("escape", "dismiss_cancel", "Cancel", show=False)]

    DEFAULT_CSS = """
    ModelSelectModal {
        align: center middle;
    }

    #select-dialog {
        width: 60;
        height: auto;
        max-height: 90%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }

    /* A share of the window, because 1fr is no limit inside a box of automatic height:
       the button below was pushed out of a small window. */
    #select-list {
        height: auto;
        max-height: 54vh;
    }
    """

    def __init__(self, title: str, models: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.title_text = title
        self.model_list = models

    def compose(self) -> ComposeResult:
        with Vertical(id="select-dialog"):
            yield Label(self.title_text)
            with VerticalScroll(id="select-list"):
                for idx, model in enumerate(self.model_list):
                    # Index-based id — model names contain ':' and '.' which
                    # Textual rejects as widget ids.
                    yield Button(model, id=f"model-{idx}")
            yield Button("Cancel", variant="primary", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        btn_id = event.button.id
        if btn_id == "cancel" or btn_id is None:
            self.dismiss("")
            return
        if btn_id.startswith("model-"):
            try:
                idx = int(btn_id[len("model-"):])
                self.dismiss(self.model_list[idx])
                return
            except (ValueError, IndexError):
                pass
        self.dismiss("")

    def action_dismiss_cancel(self) -> None:
        self.dismiss("")


# ---------------------------------------------------------------------------
# Help modal
# ---------------------------------------------------------------------------

class HelpModal(ModalScreen[bool]):
    """Help overlay showing all keyboard bindings."""

    AUTO_FOCUS = "#close-help"

    BINDINGS = [
        Binding("escape", "dismiss_cancel", "Cancel", show=False),
        Binding("down", "scroll_text(3)", "Down", show=False),
        Binding("up", "scroll_text(-3)", "Up", show=False),
    ]

    DEFAULT_CSS = """
    HelpModal {
        align: center middle;
    }

    #help-dialog {
        width: 70;
        height: auto;
        max-height: 100%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }

    #help-title {
        text-align: center;
        text-style: bold;
    }

    #help-text {
        height: auto;
        max-height: 62vh;
    }

    #help-close-row {
        height: auto;
    }
    """

    def compose(self) -> ComposeResult:
        from bastion.dashboard.helpers import HISTORY_LEN, SPARKLINE_WIDTH
        with Vertical(id="help-dialog"):
            # markup=False throughout: every key is written as "[x]", which Rich
            # would parse as a style tag. "[r]", "[u]", "[s]" and "[d]" are real
            # styles (reverse/underline/strike/dim), so they were consumed —
            # the key vanished and the rest of the line took the styling. Keys
            # that are not style names ("[h]", "[q]", "[f]", "[g]", "[p]",
            # "[t]") were dropped outright. Only digits survived.
            yield Label(
                "BASTION Dashboard v2 -- Keyboard Shortcuts",
                id="help-title",
                markup=False,
            )
            yield Label("", markup=False)
            with VerticalScroll(id="help-text"):
                yield Label(" MONITORING", markup=False)
                yield Label("  [h]  Show this help overlay", markup=False)
                yield Label("  [r]  Force refresh all panels", markup=False)
                yield Label("  [c]  What uses the CPU and RAM, and why", markup=False)
                yield Label("  [q]  Quit the dashboard", markup=False)
                yield Label("", markup=False)
                yield Label(" LAYOUT", markup=False)
                yield Label("  [1]  Compact layout (1-column: GPU focused)", markup=False)
                yield Label("  [2]  Standard layout (2-column: GPU + system)", markup=False)
                yield Label("  [3]  Full layout (3-column: all panels)", markup=False)
                yield Label(
                    "  [t]  More panels in the full layout, instead of the trace",
                    markup=False,
                )
                yield Label("", markup=False)
                yield Label(" TRENDS (a full block: at the limit, or above it)", markup=False)
                yield Label(
                    f"  [+]  Longer trends (+5 chars, now {SPARKLINE_WIDTH})",
                    markup=False,
                )
                yield Label(
                    f"  [-]  Shorter trends (-5 chars, now {SPARKLINE_WIDTH})",
                    markup=False,
                )
                yield Label(
                    f"  []]  Longer history (+30 samples, now {HISTORY_LEN})",
                    markup=False,
                )
                yield Label(
                    f"  [[]  Shorter history (-30 samples, now {HISTORY_LEN})",
                    markup=False,
                )
                yield Label("", markup=False)
                yield Label(" GPU / MODELS", markup=False)
                yield Label("  [f]  GPU fan control (30/50/70/90/100%/auto)", markup=False)
                yield Label("  [g]  Kill a GPU process", markup=False)
                yield Label("  [p]  Preload a model into VRAM", markup=False)
                yield Label("  [u]  Unload a model from VRAM", markup=False)
                yield Label("", markup=False)
                yield Label(" BROKER", markup=False)
                yield Label(
                    "  [d]  Drain or resume scheduling (may ask for the token)", markup=False
                )
                yield Label("  [s]  Restart the broker (may ask for the token)", markup=False)
                yield Label("", markup=False)
                yield Label(
                    "  Data refreshes automatically at the configured interval.",
                    markup=False,
                )
                yield Label(
                    "  STALE marks figures from before the broker went away.",
                    markup=False,
                )
            with Horizontal(id="help-close-row"):
                yield Button("Close", variant="primary", id="close-help")
                yield Label("  [up] and [down] scroll the text", markup=False)

    def action_scroll_text(self, lines: int) -> None:
        """The button has the focus, so the arrow keys have to reach the text from here."""
        self.query_one("#help-text").scroll_relative(y=lines, animate=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(True)

    def action_dismiss_cancel(self) -> None:
        self.dismiss(False)


# ---------------------------------------------------------------------------
# Fan control modal
# ---------------------------------------------------------------------------

class FanControlModal(ModalScreen[str]):
    """Fan speed selection modal with auto-trigger toggle."""

    AUTO_FOCUS = "#fan-cancel"  # and not 30%, the slowest fan

    BINDINGS = [Binding("escape", "dismiss_cancel", "Cancel", show=False)]

    DEFAULT_CSS = """
    FanControlModal {
        align: center middle;
    }

    #fan-dialog {
        width: 60;
        height: auto;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }

    #fan-title {
        text-align: center;
        text-style: bold;
    }

    #fan-row-low, #fan-row-high, #fan-row-actions {
        width: 100%;
        height: auto;
        align: center middle;
    }

    #fan-row-low Button, #fan-row-high Button, #fan-row-actions Button {
        margin: 0 1;
    }

    /* Label defaults to width: auto, which sizes the widget to its text and
       lets the dialog clip the overflow. The auto-trigger detail runs to 74
       cells against 54 of content, so it lost its tail mid-word — including
       the GPU-safe floor and the speed actually applied. Full width makes it
       wrap instead. */
    #fan-auto-detail {
        width: 100%;
    }
    """

    def compose(self) -> ComposeResult:
        available = fan_control_available()
        auto_fan = getattr(self.app, "_auto_fan_enabled", False)
        auto_speed = getattr(self.app, "_auto_fan_speed", None)
        manual_speed = getattr(self.app, "_manual_fan_speed", None)
        auto_status = "ON" if auto_fan else "OFF"
        waits = getattr(self.app, "_auto_fan_waits", "")  # why the card runs the fan itself
        applied = f"{auto_speed}%" if auto_speed else f"auto, {waits}" if waits else "auto"
        if auto_fan and manual_speed:
            now = applied if auto_speed or waits else f"{manual_speed}%"
            auto_detail = (
                f" (your {manual_speed}% minimum; heat can raise it; "
                f"now {now}; Auto releases)"
            )
        elif auto_fan:
            auto_detail = (
                f" (CPU 60→30 70→50 80→90 85+→100, GPU-safe floor; now {applied})"
            )
        else:
            auto_detail = ""

        with Vertical(id="fan-dialog"):
            yield Label("GPU Fan Control", id="fan-title")
            if not available:
                yield Label("Fan control unavailable.")
                yield Label("Requires nvidia-settings + X11 and root via the")
                yield Label("helper: sudo scripts/install-fan-helper.sh")
                yield Label("(source install with the scripts/ directory).")
                yield Label("")
                with Horizontal(id="fan-row-actions"):
                    yield Button("Close", id="fan-cancel", variant="primary")
            else:
                yield Label("Press a button to set fan speed:")
                yield Label("")
                with Horizontal(id="fan-row-low"):
                    yield Button("30%", id="fan-30")
                    yield Button("50%", id="fan-50")
                    yield Button("70%", id="fan-70")
                with Horizontal(id="fan-row-high"):
                    yield Button("90%", id="fan-90")
                    yield Button("100%", id="fan-100", variant="error")
                    yield Button("Auto", id="fan-auto", variant="success")
                yield Label("")
                yield Label(
                    f"Auto-trigger: {auto_status}{auto_detail}",
                    id="fan-auto-detail",
                )
                with Horizontal(id="fan-row-actions"):
                    yield Button(
                        f"Auto-trigger: {auto_status}",
                        id="fan-toggle-auto",
                        variant="warning" if auto_fan else "default",
                    )
                    yield Button("Cancel", id="fan-cancel", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        btn_id = event.button.id
        if btn_id == "fan-cancel":
            self.dismiss("")
        elif btn_id == "fan-toggle-auto":
            self.dismiss("toggle-auto")
        elif btn_id and btn_id.startswith("fan-"):
            speed = btn_id.replace("fan-", "")
            self.dismiss(speed)

    def action_dismiss_cancel(self) -> None:
        self.dismiss("")


# ---------------------------------------------------------------------------
# GPU process list modal
# ---------------------------------------------------------------------------

# What draws the desktop, by the kernel's name, which ends after 15 letters. To end one
# of these can close every window, this dashboard's own included.
_DESKTOP = frozenset({
    "Xorg", "X", "Xwayland", "gnome-shell", "gnome-session-b", "mutter", "mutter-x11-fram",
    "kwin_wayland", "kwin_x11", "plasmashell", "ksmserver", "cinnamon", "muffin", "marco",
    "xfwm4", "xfce4-session", "budgie-wm", "gala", "cosmic-comp", "sway", "Hyprland", "labwc",
    "niri", "river", "wayfire", "weston", "i3", "openbox", "gdm-wayland-ses", "gdm-x-session",
    "sddm", "sddm-greeter", "lightdm", "xdg-desktop-por",
})


def what_it_is(name: str, role: str | None) -> tuple[str, str]:
    """A mark for a program that many others need, and what its end would cost.

    *role* is the broker's word for its own programs. Both are "" for any other program.
    """
    if role == "runner":
        return "model server", "This runs a loaded model. Every answer it is writing ends with it."
    # The broker can't always say which processes are Ollama's. Then the name has to do.
    if role == "ollama" or (role is None and name == "ollama"):
        return "model server", "This is the model server. Every answer it is writing ends with it."
    if role == "bastion":
        return "this broker", "This is the broker. Every request in its queue is lost with it."
    if name in _DESKTOP:
        return "your desktop", "This is part of your desktop. Your open windows may close with it."
    return "", ""


class GPUProcessListModal(ModalScreen[str]):
    """List GPU processes and select one to kill."""

    # Not on the first program: that is usually the model server.
    AUTO_FOCUS = "#gpuproc-cancel"

    BINDINGS = [Binding("escape", "dismiss_cancel", "Cancel", show=False)]

    DEFAULT_CSS = """
    GPUProcessListModal {
        align: center middle;
    }

    #gpuproc-list {
        height: auto;
        max-height: 50vh;
    }

    #gpuproc-dialog {
        width: 70;
        height: auto;
        max-height: 100%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }

    #gpuproc-title {
        text-align: center;
        text-style: bold;
    }

    #gpuproc-dialog Button {
        margin: 0 1;
    }
    """

    def __init__(self, procs: list[dict[str, Any]] | None = None, **kwargs: Any) -> None:
        """*procs* are the rows to offer; without them the app's last list is read."""
        super().__init__(**kwargs)
        self._given = procs
        self._procs: list[dict[str, Any]] = []

    @staticmethod
    def rows_from_snapshot(snapshot: Any) -> list[dict[str, Any]]:
        """Normalize ``ProcessSnapshot.gpu_processes`` to the modal's row shape.

        Reads the cached snapshot (a ``model_dump()`` dict the broker's 10s slow
        tick maintains) and returns one ``{pid, name, vram_mb, start_ticks, role}`` row per
        GPU process, ``pid`` and ``vram_mb`` as text. Whatever answers on the port,
        a missing or odd list gives no rows, and an odd row is left out: a PID is a
        whole number above 1, and appears once.
        """
        gpu_rows = snapshot.get("gpu_processes") if isinstance(snapshot, dict) else None
        out: dict[int, dict[str, Any]] = {}
        for row in gpu_rows if isinstance(gpu_rows, list) else []:
            pid = row.get("pid") if isinstance(row, dict) else None
            if type(pid) is not int or pid <= 1 or pid in out:
                continue
            vram = row.get("vram_mb")
            out[pid] = {
                "pid": str(pid),
                "name": str(row.get("name") or ""),
                "vram_mb": str(vram) if vram is not None else "?",
                "start_ticks": row.get("start_ticks"),
                "role": row.get("role") if row.get("is_inference_owned") else None,
            }
        return list(out.values())

    def compose(self) -> ComposeResult:
        # Read the broker-maintained cached snapshot instead of spawning an
        # nvidia-smi subprocess on open (spec 5.3 — moves the modal off the
        # UI-thread subprocess; the always-on ProcessAttributionPanel owns
        # collection now). ``app._last_process_snapshot`` may be absent on a
        # host app that does not poll /broker/processes -> empty (graceful).
        if self._given is not None:
            self._procs = self._given
        else:
            snapshot = getattr(self.app, "_last_process_snapshot", None)
            self._procs = self.rows_from_snapshot(snapshot)
        with Vertical(id="gpuproc-dialog"):
            yield Label("GPU Processes", id="gpuproc-title")
            if self._procs:
                yield Label("Select a process to kill:")
                yield Label("")
                with VerticalScroll(id="gpuproc-list"):
                    for proc in self._procs[:9]:
                        name = proc["name"] or "(name not visible)"
                        # Text, because a name may hold what reads as markup.
                        label = Text(
                            f"{name:<18s}  PID {proc['pid']:>7s}  {proc['vram_mb']:>6s} MB  "
                        )
                        mark, _ = what_it_is(proc["name"], proc.get("role"))
                        label.append(f"{mark:<12s}", style="bold yellow")
                        yield Button(label, id=f"gpuproc-{proc['pid']}")
            else:
                yield Label("No GPU compute processes found.")
            yield Label("")
            yield Button("Cancel", id="gpuproc-cancel", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        btn_id = event.button.id
        if btn_id == "gpuproc-cancel" or btn_id is None:
            self.dismiss("")
        elif btn_id.startswith("gpuproc-"):
            pid = btn_id.replace("gpuproc-", "")
            self.dismiss(pid)

    def action_dismiss_cancel(self) -> None:
        self.dismiss("")


# ---------------------------------------------------------------------------
# Confirm GPU kill modal
# ---------------------------------------------------------------------------

class ConfirmGPUKillModal(ModalScreen[str]):
    """Confirm kill of a GPU process with normal and force options."""

    AUTO_FOCUS = "#kill-cancel"

    BINDINGS = [Binding("escape", "dismiss_cancel", "Cancel", show=False)]

    DEFAULT_CSS = """
    ConfirmGPUKillModal {
        align: center middle;
    }

    #gpukill-title {
        text-align: center;
        text-style: bold;
    }

    #gpukill-buttons {
        width: 100%;
        height: auto;
        align: center middle;
    }

    #gpukill-buttons Button {
        margin: 0 1;
    }

    #gpukill-cost {
        width: 100%;
        color: $warning;
        text-style: bold;
    }

    #gpukill-dialog {
        width: 66;
        height: auto;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    """

    def __init__(
        self, pid: str, name: str, vram_mb: str, role: str | None = None, **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.proc_pid = pid
        self.proc_name = name
        self.proc_vram = vram_mb
        self.proc_role = role

    def compose(self) -> ComposeResult:
        with Vertical(id="gpukill-dialog"):
            yield Label("Kill GPU Process?", id="gpukill-title")
            yield Label(f"PID:  {self.proc_pid}", markup=False)
            yield Label(f"Name: {self.proc_name or '(name not visible)'}", markup=False)
            yield Label(f"VRAM: {self.proc_vram} MB", markup=False)
            _, cost = what_it_is(self.proc_name, self.proc_role)
            if cost:
                yield Label(cost, id="gpukill-cost")
            yield Label("")
            with Horizontal(id="gpukill-buttons"):
                yield Button("Kill", id="kill-normal", variant="warning")
                yield Button("Force Kill (SIGKILL)", id="kill-force", variant="error")
                yield Button("Cancel", id="kill-cancel", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        btn_id = event.button.id
        if btn_id == "kill-cancel":
            self.dismiss("")
        elif btn_id == "kill-normal":
            self.dismiss("kill")
        elif btn_id == "kill-force":
            self.dismiss("kill-9")

    def action_dismiss_cancel(self) -> None:
        self.dismiss("")
