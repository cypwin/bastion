"""``scripts/install-fan-helper.sh`` must grant root to exactly the fan helper.

Current NVIDIA drivers set fans through NVML, which needs root, so the
dashboard runs a root-owned copy of the fan wrapper through ``sudo -n``. The
installer writes the sudoers rule for that copy. These tests read the rule its
``--dry-run`` prints, so nothing here needs root or touches ``/etc``.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from bastion.dashboard.modals import FAN_HELPER_PATH, FAN_HELPER_PYTHON

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
INSTALLER = SCRIPTS / "install-fan-helper.sh"


def _valid_speeds() -> set[str]:
    spec = importlib.util.spec_from_file_location(
        "gpu_fan_control_wrapper", SCRIPTS / "gpu_fan_control_wrapper.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return set(module.VALID_SPEEDS)


def _run(*args: str, user: str = "alice") -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "BASTION_FAN_USER": user}
    return subprocess.run(
        ["bash", str(INSTALLER), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


@pytest.fixture(scope="module")
def rule() -> str:
    result = _run("--dry-run")
    assert result.returncode == 0, result.stderr
    return result.stdout


def _rule_lines(rule: str) -> list[str]:
    return [line for line in rule.splitlines() if line.strip() and not line.startswith("#")]


def test_rule_allows_each_dashboard_command(rule: str) -> None:
    for speed in _valid_speeds():
        assert f"{FAN_HELPER_PYTHON} -I {FAN_HELPER_PATH} {speed}" in rule, speed


def test_rule_allows_nothing_else(rule: str) -> None:
    body = " ".join(_rule_lines(rule))
    assert "*" not in body  # no wildcard arguments
    assert body.count(str(FAN_HELPER_PATH)) == len(_valid_speeds())
    assert "alice ALL=(root) NOPASSWD:" in body


def test_rule_passes_visudo(rule: str, tmp_path: Path) -> None:
    visudo = shutil.which("visudo") or "/usr/sbin/visudo"
    if not Path(visudo).exists():
        pytest.skip("visudo not installed")
    staged = tmp_path / "bastion-fan"
    staged.write_text(rule)
    result = subprocess.run(
        [visudo, "-cf", str(staged)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_rejects_a_user_name_that_would_inject_a_rule() -> None:
    result = _run("--dry-run", user="alice ALL=(ALL) NOPASSWD: ALL #")
    assert result.returncode != 0
    assert result.stdout == ""


def test_scan_legacy_flags_a_live_rule_for_another_wrapper(tmp_path: Path) -> None:
    sudoers_d = tmp_path / "sudoers.d"
    sudoers_d.mkdir()
    old = "alice ALL=(ALL) NOPASSWD: /home/alice/OLD/scripts/gpu_fan_control_wrapper.py\n"
    (sudoers_d / "old-fan-control").write_text(old)
    (sudoers_d / "bastion").write_text(
        "alice ALL=(root) NOPASSWD: /usr/bin/systemctl restart bastion.service\n"
        f"# {old}"  # commented out: already off
    )
    (sudoers_d / "old.disabled").write_text(old)  # sudo skips dotted names
    (sudoers_d / "bastion-fan").write_text(
        f"alice ALL=(root) NOPASSWD: {FAN_HELPER_PYTHON} -I {FAN_HELPER_PATH} auto\n"
    )
    result = _run("--scan-legacy", str(sudoers_d))
    assert result.returncode == 3
    assert "old-fan-control" in result.stdout
    for quiet in ("/bastion:", "old.disabled", "bastion-fan"):
        assert quiet not in result.stdout


def test_scan_legacy_clean_dir_says_so(tmp_path: Path) -> None:
    (tmp_path / "bastion").write_text("alice ALL=(root) NOPASSWD: /usr/bin/true\n")
    result = _run("--scan-legacy", str(tmp_path))
    assert result.returncode == 0
    assert "no older fan rules" in result.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads anything")
def test_scan_legacy_unreadable_dir_is_an_error_not_clean(tmp_path: Path) -> None:
    locked = tmp_path / "sudoers.d"
    locked.mkdir()
    (locked / "old-fan-control").write_text("x gpu_fan_control_wrapper.py\n")
    locked.chmod(0o000)
    try:
        result = _run("--scan-legacy", str(locked))
    finally:
        locked.chmod(0o755)
    assert result.returncode not in (0, 3)
    assert "no older fan rules" not in result.stdout
    assert "sudo" in result.stderr


def test_rejects_a_speed_list_that_would_widen_the_rule(tmp_path: Path) -> None:
    # The speeds go into sudoers verbatim; a token like "30, /bin/sh" must stop it.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(INSTALLER, scripts / INSTALLER.name)
    (scripts / "gpu_fan_control_wrapper.py").write_text(
        "print('30, /bin/sh auto')\n"
    )
    result = subprocess.run(
        ["bash", str(scripts / INSTALLER.name), "--dry-run"],
        capture_output=True,
        text=True,
        env={**os.environ, "BASTION_FAN_USER": "alice"},
        check=False,
    )
    assert result.returncode != 0
    assert "NOPASSWD" not in result.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="checks the non-root refusal")
def test_install_without_root_refuses() -> None:
    result = _run()
    assert result.returncode != 0
    assert "sudo" in result.stderr
