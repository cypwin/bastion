#!/usr/bin/env bash
# Install a BASTION Dashboard launcher icon on the current user's Desktop.
#
# Portable by design — NOTHING is hard-coded to a specific user or path:
#   * project + launcher paths are resolved relative to THIS script
#   * the Desktop folder is discovered via xdg-user-dir (locale-aware),
#     falling back to ~/Desktop
#   * the active conda env (if any) is detected and baked in, so the GUI
#     launch — which does not load your shell — can still find Python
#   * a terminal emulator is auto-detected (gnome-terminal / konsole /
#     xfce4-terminal / xterm), else the desktop's default terminal is used
#
# Clone the repo anywhere, run this as your normal user, get a working icon.
#
# Usage:
#   scripts/install-desktop-icon.sh            # install to your Desktop
#   scripts/install-desktop-icon.sh --dry-run  # print the .desktop, write nothing
#   scripts/install-desktop-icon.sh uninstall  # remove the icon
#
# Optional env baked into the launcher command when set at install time:
#   BASTION_FAN_CONTROL=direct scripts/install-desktop-icon.sh
#     -> no-sudo GPU fan control (needs NVIDIA Coolbits on X11; see README)
#
# Run as YOUR normal user — NOT with sudo (sudo installs into root's Desktop,
# which your session never shows).

set -euo pipefail

# --- Refuse root: sudo would drop the icon in /root, invisible to you -------
if [ "$(id -u)" -eq 0 ]; then
    echo "error: run this WITHOUT sudo, as your normal user." >&2
    echo "       (sudo installs into root's Desktop, which your session never shows.)" >&2
    exit 1
fi

# --- Resolve project + launcher relative to this script (no hard-coded paths)-
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHER="$SCRIPT_DIR/launch_dashboard.sh"

if [ ! -x "$LAUNCHER" ]; then
    echo "error: launcher not found or not executable:" >&2
    echo "       $LAUNCHER" >&2
    echo "       run this from inside a BASTION checkout (the scripts/ directory)." >&2
    exit 1
fi

# --- Desktop directory: locale-aware via xdg-user-dir, else ~/Desktop -------
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
[ -z "$DESKTOP_DIR" ] && DESKTOP_DIR="$HOME/Desktop"
DEST="$DESKTOP_DIR/bastion-dashboard.desktop"

# --- uninstall --------------------------------------------------------------
if [ "${1:-}" = "uninstall" ]; then
    if [ -f "$DEST" ]; then
        rm -f "$DEST"
        echo "removed: $DEST"
    else
        echo "nothing to remove at $DEST"
    fi
    exit 0
fi

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

# --- Bake env the GUI launch needs (conda env; optional fan mode) -----------
# GUI .desktop launches do NOT source your shell, so conda is never init'd and
# these must be made explicit or the launcher can't find its interpreter.
ENV_ASSIGNS=""
if [ -n "${CONDA_DEFAULT_ENV:-}" ] && [ "${CONDA_DEFAULT_ENV}" != "base" ]; then
    ENV_ASSIGNS="${ENV_ASSIGNS} BASTION_CONDA_ENV=${CONDA_DEFAULT_ENV}"
fi
if [ -n "${BASTION_FAN_CONTROL:-}" ]; then
    ENV_ASSIGNS="${ENV_ASSIGNS} BASTION_FAN_CONTROL=${BASTION_FAN_CONTROL}"
fi
ENV_PREFIX=""
[ -n "$ENV_ASSIGNS" ] && ENV_PREFIX="env${ENV_ASSIGNS} "
LAUNCH_CMD="${ENV_PREFIX}${LAUNCHER}"

# --- Pick a terminal; else fall back to the desktop's default (Terminal=true)-
TITLE="BASTION Dashboard"
GEOM="200x55"
TERMINAL_MODE="false"
if command -v gnome-terminal >/dev/null 2>&1; then
    EXEC="gnome-terminal --title=\"$TITLE\" --geometry=$GEOM -- $LAUNCH_CMD"
elif command -v konsole >/dev/null 2>&1; then
    EXEC="konsole --geometry $GEOM -e $LAUNCH_CMD"
elif command -v xfce4-terminal >/dev/null 2>&1; then
    EXEC="xfce4-terminal --title=\"$TITLE\" --geometry=$GEOM -x $LAUNCH_CMD"
elif command -v xterm >/dev/null 2>&1; then
    EXEC="xterm -T \"$TITLE\" -geometry $GEOM -e $LAUNCH_CMD"
else
    EXEC="$LAUNCH_CMD"       # no known terminal — let the DE wrap it
    TERMINAL_MODE="true"
fi

emit_desktop() {
cat <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=BASTION Dashboard
GenericName=GPU Broker Monitor
Comment=Monitor BASTION's GPU/LLM broker — queues, models, VRAM, alerts
Exec=$EXEC
Icon=utilities-system-monitor
Terminal=$TERMINAL_MODE
Categories=Development;System;Monitor;
Keywords=GPU;LLM;Ollama;Broker;BASTION;Monitor;
StartupNotify=true
EOF
}

if [ "$DRY_RUN" -eq 1 ]; then
    echo "# would write to: $DEST"
    emit_desktop
    exit 0
fi

# --- Write, make executable, mark trusted (GNOME/Nautilus) ------------------
mkdir -p "$DESKTOP_DIR"
emit_desktop > "$DEST"
chmod +x "$DEST"
# Clear GNOME/Nautilus' "Untrusted application launcher" prompt where possible.
if command -v gio >/dev/null 2>&1; then
    gio set "$DEST" metadata::trusted true 2>/dev/null || true
fi

echo "installed: $DEST"
echo "launcher : $LAUNCHER"
[ -n "$ENV_ASSIGNS" ] && echo "baked env:${ENV_ASSIGNS}"
echo
echo "Double-click 'BASTION Dashboard' on your Desktop to launch."
echo "If the desktop marks it untrusted, right-click -> Allow Launching."
