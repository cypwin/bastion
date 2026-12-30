#!/usr/bin/env python3
"""
Minimal wrapper for GPU fan control commands.

This script validates input and only accepts predefined fan speeds.
It wraps nvidia-settings commands for fan control.

Two ways to run it, both supported by the dashboard (see
``BASTION_FAN_CONTROL`` in ``bastion.dashboard.modals.set_fan_speed``):

* **sudo** (default) — as root, from the root-owned copy that
  ``scripts/install-fan-helper.sh`` installs with a sudoers rule for exactly
  these speeds; ``get_display_env`` locates the logged-in user's X display.
* **direct, no privilege** — as the logged-in user on an X11 desktop with the
  NVIDIA ``Coolbits`` fan-control bit enabled. This only works where
  nvidia-settings still sets fans through the X server. Current releases set
  them through NVML, which refuses non-root callers whatever Coolbits says.

Usage:
    sudo -n /usr/bin/python3 -I /usr/local/libexec/bastion/gpu_fan_control_wrapper.py 90
    python gpu_fan_control_wrapper.py 90       # direct (Coolbits, as user)
    python gpu_fan_control_wrapper.py auto     # Reset to auto
    python gpu_fan_control_wrapper.py --list-speeds  # for the installer

Origin: Adapted from an earlier in-house monitoring project for BASTION standalone use.
"""

from __future__ import annotations

import contextlib
import os
import pwd
import re
import subprocess
import sys

# Only these values are allowed - no arbitrary input
VALID_SPEEDS = {'30', '50', '70', '90', '100', 'auto'}

# The only PATH nvidia-settings is looked up on when running as root.
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# nvidia-settings' wording when NVML refuses a non-root caller.
PERMISSION_MARKERS = ("does not have permission", "not permitted for the current user")
NEEDS_ROOT_HINT = (
    "fan writes need root with this NVIDIA driver (nvidia-settings sets fans "
    "through NVML, which Coolbits does not unlock). Install the sudo helper "
    "with 'sudo scripts/install-fan-helper.sh' and launch the dashboard "
    "without BASTION_FAN_CONTROL=direct."
)


def _owned_by(path: str, uid: int) -> bool:
    """True if ``path`` exists and (symlinks followed) belongs to ``uid``."""
    try:
        return os.stat(path).st_uid == uid
    except OSError:
        return False


def _root_display_env() -> dict:
    """Environment for running nvidia-settings as root, trusting no caller input.

    sudo may pass through the caller's PATH (no ``secure_path`` on some
    distros), DISPLAY and XAUTHORITY. Root therefore gets a fixed PATH, a
    local ``:N`` display only, and an Xauthority file only if the sudo user
    owns it — never one that would make root read someone else's file.
    """
    uid = os.environ.get("SUDO_UID", "")
    user = os.environ.get("SUDO_USER", "")
    env = {"PATH": SAFE_PATH, "HOME": pwd.getpwuid(0).pw_dir}

    display = os.environ.get("DISPLAY", "")
    if not re.fullmatch(r":\d+(\.\d+)?", display):
        display = next(
            (f":{n}" for n in ("1", "0") if os.path.exists(f"/tmp/.X11-unix/X{n}")), ""
        )
    if display:
        env["DISPLAY"] = display

    candidates = [os.environ.get("XAUTHORITY", ""), f"/run/user/{uid}/gdm/Xauthority"]
    with contextlib.suppress(KeyError):  # no such user: skip that candidate
        candidates.append(os.path.join(pwd.getpwnam(user).pw_dir, ".Xauthority"))
    if uid.isdigit():
        owned = next((p for p in candidates if p and _owned_by(p, int(uid))), None)
        if owned:
            env["XAUTHORITY"] = owned
    return env


def get_display_env() -> dict:
    """Get environment with DISPLAY and XAUTHORITY set."""
    if os.geteuid() == 0:
        return _root_display_env()
    env = os.environ.copy()

    # Try to find the active display
    if 'DISPLAY' not in env:
        # Check common display values
        for display in [':1', ':0']:
            x_socket = f"/tmp/.X11-unix/X{display[1:]}"
            if os.path.exists(x_socket):
                env['DISPLAY'] = display
                break

    # Try to find XAUTHORITY
    if 'XAUTHORITY' not in env:
        uid = os.getenv('SUDO_UID', '1000')
        possible_paths = [
            f"/run/user/{uid}/gdm/Xauthority",
            f"/home/{os.getenv('SUDO_USER', os.getenv('USER', 'nobody'))}/.Xauthority",
        ]
        for path in possible_paths:
            if os.path.exists(path):
                env['XAUTHORITY'] = path
                break

    return env


def run_nvidia_settings(args: list[str], env: dict) -> tuple[str, str | None]:
    """Run nvidia-settings; return ``(stdout, error)``, ``error`` None on success.

    A refused query or write (no Coolbits, no X display, a missing target) is
    reported on an ``ERROR:`` line, so those count as failure alongside a
    non-zero exit — the wrapper must never print OK for a fan that did not move.
    """
    result = subprocess.run(
        ["nvidia-settings", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False
    )
    errors = [
        line.strip()
        for line in f"{result.stdout}\n{result.stderr}".splitlines()
        if line.lstrip().startswith("ERROR")
    ]
    if errors:
        return result.stdout, " ".join(errors)
    if result.returncode != 0:
        return result.stdout, f"nvidia-settings exited with status {result.returncode}"
    return result.stdout, None


def target_ids(listing: str, kind: str) -> list[int]:
    """Target indices of ``kind`` (``gpu`` or ``fan``) in a ``-q`` listing."""
    return sorted({int(n) for n in re.findall(rf"\[{kind}:(\d+)\]", listing)})


def set_fan_speed(speed: str) -> bool:
    """Set GPU fan to specified speed or auto."""
    env = get_display_env()

    try:
        # Ask the X server which GPUs and fans it controls, rather than
        # guessing two fans per GPU (a three-fan card kept its third on auto).
        listing, error = run_nvidia_settings(["-q", "gpus", "-q", "fans"], env)
        if error:
            raise RuntimeError(f"could not list GPUs and fans: {error}")
        gpus = target_ids(listing, "gpu")
        fans = target_ids(listing, "fan")
        if not gpus:
            raise RuntimeError("nvidia-settings lists no GPU on this X display")

        # GPUFanControlState=1 takes the fans off the VBIOS curve; 0 hands
        # them back, and the target speed is then irrelevant.
        control_state = "0" if speed == 'auto' else "1"
        assignments = [f"[gpu:{gpu}]/GPUFanControlState={control_state}" for gpu in gpus]
        if speed != 'auto':
            if not fans:
                raise RuntimeError("nvidia-settings lists no controllable fan")
            assignments += [f"[fan:{fan}]/GPUTargetFanSpeed={speed}" for fan in fans]

        _, error = run_nvidia_settings(
            [arg for assignment in assignments for arg in ("-a", assignment)], env
        )
        if error:
            # Only a non-root refusal has a known fix; root's goes out verbatim.
            if os.geteuid() != 0 and any(m in error for m in PERMISSION_MARKERS):
                raise RuntimeError(NEEDS_ROOT_HINT)
            raise RuntimeError(error)
        return True

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return False


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: gpu_fan_control_wrapper.py <speed|auto>")
        print(f"Valid speeds: {', '.join(sorted(VALID_SPEEDS))}")
        sys.exit(1)

    if sys.argv[1] == "--list-speeds":
        # Numbers ascending, then auto: the installer's sudoers rule reads this.
        print(" ".join(sorted(VALID_SPEEDS, key=lambda s: (not s.isdigit(), s.zfill(3)))))
        sys.exit(0)

    speed = sys.argv[1].lower()

    if speed not in VALID_SPEEDS:
        print(f"Error: Invalid speed '{speed}'")
        print(f"Valid speeds: {', '.join(sorted(VALID_SPEEDS))}")
        sys.exit(1)

    if set_fan_speed(speed):
        if speed == 'auto':
            print("OK: Fan control set to AUTO")
        else:
            print(f"OK: Fan speed set to {speed}%")
        sys.exit(0)
    else:
        print("FAIL: Could not set fan speed")
        sys.exit(1)


if __name__ == "__main__":
    main()
