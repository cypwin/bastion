#!/usr/bin/env bash
# Install the GPU fan helper the BASTION dashboard runs through sudo.
#
# Current NVIDIA drivers set fan speeds through NVML, which refuses anyone but
# root — the Coolbits route no longer helps. So the dashboard runs a ROOT-OWNED
# copy of scripts/gpu_fan_control_wrapper.py with `sudo -n`, and this script
# installs that copy plus a sudoers rule allowing exactly those commands:
#
#   /usr/local/libexec/bastion/gpu_fan_control_wrapper.py   root:root 0755
#   /etc/sudoers.d/bastion-fan                               root:root 0440
#
# Root-owned on purpose: a passwordless rule for a file you can edit (the repo
# copy, a conda python) hands root to anything running as you.
#
# Usage:
#   sudo scripts/install-fan-helper.sh                # install or update
#   scripts/install-fan-helper.sh --dry-run           # print the sudoers rule only
#   sudo scripts/install-fan-helper.sh --scan-legacy  # list older fan rules (exit 3)
#
# The installed copy does not follow the repo: re-run this after pulling a
# change to the wrapper. The rule is for the user who ran sudo; set
# BASTION_FAN_USER=<name> to pick another.

set -euo pipefail

HELPER_DIR=/usr/local/libexec/bastion
HELPER="$HELPER_DIR/gpu_fan_control_wrapper.py"
PYTHON=/usr/bin/python3
SUDOERS=/etc/sudoers.d/bastion-fan

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE="$SCRIPT_DIR/gpu_fan_control_wrapper.py"

fail() {
    echo "error: $*" >&2
    exit 1
}

# --- Older fan rules that still grant root ------------------------------------
# Earlier setups allowed a wrapper you can edit, sometimes at a path that no
# longer exists — anything running as you could put a script there and run it
# as root. Report them (exit 3); switching one off is your call. This finds
# rules naming the fan wrapper in /etc/sudoers and /etc/sudoers.d only; it is
# not a sudoers audit (a bare interpreter grant, or an @include'd file, is
# out of its reach — `sudo -l -U <user>` shows everything).
scan_legacy() {
    local dir="$1" extra="${2:-}" f hits found=""
    # An unreadable directory globs to nothing, which would read as "clean".
    [ -d "$dir" ] && [ -r "$dir" ] && [ -x "$dir" ] || fail "cannot read $dir — run with sudo"
    for f in "$dir"/* $extra; do
        [ -f "$f" ] || continue
        case "$(basename "$f")" in
            "$(basename "$SUDOERS")" | *.* | *~) continue ;;  # ours, or skipped by sudo
        esac
        [ -r "$f" ] || fail "cannot read $f — run with sudo"
        hits="$(grep -n 'gpu_fan_control_wrapper' "$f" | grep -v '^[0-9]*:[[:space:]]*#' || true)"
        [ -n "$hits" ] && found="$found$f:"$'\n'"$hits"$'\n'
    done
    [ -z "$found" ] && return 0
    echo
    echo "WARNING: these sudo rules still grant passwordless root to a fan wrapper"
    echo "you can edit. The dashboard no longer uses them. Switch each off with"
    echo "'sudo visudo -f <file>' (comment the line out):"
    echo "$found"
    return 3
}

if [ "${1:-}" = "--scan-legacy" ]; then
    if [ -n "${2:-}" ]; then
        scan_legacy "$2" && echo "no older fan rules found in $2"
    else
        scan_legacy /etc/sudoers.d /etc/sudoers && echo "no older fan rules found"
    fi
    exit
fi

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

[ -x "$PYTHON" ] || fail "$PYTHON not found (the helper runs on the system python)"
[ -f "$SOURCE" ] || fail "wrapper not found at $SOURCE — run this from a BASTION checkout"

if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
    fail "needs root — run: sudo $0"
fi

# --- Who the rule is for ------------------------------------------------------
FAN_USER="${BASTION_FAN_USER:-${SUDO_USER:-$(id -un)}}"
# The name is written into sudoers verbatim, so accept a plain login name only.
[[ "$FAN_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || fail "not a plain user name: '$FAN_USER'"
if [ "$FAN_USER" = root ] && [ "$DRY_RUN" -eq 0 ]; then
    fail "run via sudo from your own account, or set BASTION_FAN_USER=<name>"
fi

# --- The rule: one entry per speed, read from the wrapper so it cannot drift --
SPEED_LIST="$("$PYTHON" -I "$SOURCE" --list-speeds)" || fail "the wrapper could not list its speeds"
read -r -a SPEEDS <<< "$SPEED_LIST"
[ "${#SPEEDS[@]}" -gt 0 ] || fail "the wrapper listed no speeds"
# Each speed lands in sudoers verbatim, so a stray comma or path would add a command.
for s in "${SPEEDS[@]}"; do
    [[ "$s" =~ ^([0-9]{1,3}|auto)$ ]] || fail "unexpected speed from the wrapper: '$s'"
done

emit_sudoers() {
    local last=$(( ${#SPEEDS[@]} - 1 )) i sep
    echo "# BASTION dashboard GPU fan control, written by scripts/install-fan-helper.sh."
    echo "# Allows only the wrapper's fixed speeds, run from its root-owned copy."
    echo "Cmnd_Alias BASTION_FAN = \\"
    for i in "${!SPEEDS[@]}"; do
        sep=", \\"
        [ "$i" -eq "$last" ] && sep=""
        echo "    $PYTHON -I $HELPER ${SPEEDS[$i]}$sep"
    done
    echo "$FAN_USER ALL=(root) NOPASSWD: BASTION_FAN"
}

if [ "$DRY_RUN" -eq 1 ]; then
    echo "# would install: $HELPER" >&2
    echo "# would write:   $SUDOERS" >&2
    emit_sudoers
    exit 0
fi

# --- Install the root-owned copy ----------------------------------------------
install -d -o root -g root -m 0755 "$HELPER_DIR"
install -o root -g root -m 0755 "$SOURCE" "$HELPER"

# --- Write the rule, validated before it goes live ----------------------------
# sudo ignores sudoers.d names containing a dot, so the staged file is inert
# until visudo passes and it is renamed into place.
STAGED="$SUDOERS.staged"
( umask 0227; emit_sudoers > "$STAGED" )
chown root:root "$STAGED"
if ! visudo -cf "$STAGED" >/dev/null; then
    fail "the generated rule failed visudo; nothing activated (left at $STAGED)"
fi
mv -f "$STAGED" "$SUDOERS"

echo "installed: $HELPER"
echo "rule     : $SUDOERS (for $FAN_USER)"
scan_legacy /etc/sudoers.d /etc/sudoers || true
echo
echo "Check: sudo -n $PYTHON -I $HELPER auto"
