"""The fan wrapper must report a refused ``nvidia-settings`` write as a failure.

It used to discard every ``nvidia-settings`` error (stderr to DEVNULL,
``check=False``) and print ``OK`` regardless, so a write the X server refused —
no Coolbits, wrong display, a fan index that does not exist — looked like
success in the dashboard while the fan never moved. It also guessed fan
indices (two per GPU), which skips the third fan on a three-fan card.

A refusal for lack of root (current drivers set fans through NVML) must say
how to fix it, since Coolbits — the old no-root route — no longer helps.

``subprocess.run`` is faked; nothing here touches a real GPU or X display.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

WRAPPER_PATH = (
    Path(__file__).resolve().parent.parent / "scripts" / "gpu_fan_control_wrapper.py"
)

_LISTING = """
1 GPU on host:1

    [0] host:1[gpu:0] (NVIDIA GeForce RTX 5090)

3 Fans on host:1

    [0] host:1[fan:0] (Fan 0)
    [1] host:1[fan:1] (Fan 1)
    [2] host:1[fan:2] (Fan 2)
"""


def _load_wrapper() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gpu_fan_control_wrapper", WRAPPER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeNvidiaSettings:
    """Stands in for ``subprocess.run``: lists targets, records assignments."""

    def __init__(
        self,
        listing: str = _LISTING,
        assign_returncode: int = 0,
        assign_stderr: str = "",
    ) -> None:
        self.listing = listing
        self.assign_returncode = assign_returncode
        self.assign_stderr = assign_stderr
        self.assignments: list[str] = []

    def __call__(self, cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "nvidia-settings", f"unexpected command: {cmd}"
        if "-q" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=self.listing, stderr="")
        self.assignments += [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-a"]
        return subprocess.CompletedProcess(
            cmd, self.assign_returncode, stdout="", stderr=self.assign_stderr
        )


@pytest.fixture()
def wrapper() -> ModuleType:
    return _load_wrapper()


def test_refused_write_is_a_failure_with_the_reason(
    wrapper: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = (
        "ERROR: Error assigning value 1 to attribute 'GPUFanControlState' "
        "(host:1[gpu:0]) as specified in assignment "
        "'[gpu:0]/GPUFanControlState=1' (Unknown Error)."
    )
    fake = _FakeNvidiaSettings(assign_returncode=1, assign_stderr=refusal)
    with patch.object(wrapper.subprocess, "run", side_effect=fake):
        assert wrapper.set_fan_speed("70") is False
    assert "GPUFanControlState" in capsys.readouterr().err


def test_error_line_fails_even_with_exit_zero(wrapper: ModuleType) -> None:
    fake = _FakeNvidiaSettings(
        assign_returncode=0,
        assign_stderr="ERROR: Error resolving target specification 'fan:1'",
    )
    with patch.object(wrapper.subprocess, "run", side_effect=fake):
        assert wrapper.set_fan_speed("70") is False


def test_sets_every_listed_fan(wrapper: ModuleType) -> None:
    fake = _FakeNvidiaSettings()
    with patch.object(wrapper.subprocess, "run", side_effect=fake):
        assert wrapper.set_fan_speed("70") is True
    assert fake.assignments == [
        "[gpu:0]/GPUFanControlState=1",
        "[fan:0]/GPUTargetFanSpeed=70",
        "[fan:1]/GPUTargetFanSpeed=70",
        "[fan:2]/GPUTargetFanSpeed=70",
    ]


def test_auto_only_hands_control_back(wrapper: ModuleType) -> None:
    fake = _FakeNvidiaSettings()
    with patch.object(wrapper.subprocess, "run", side_effect=fake):
        assert wrapper.set_fan_speed("auto") is True
    assert fake.assignments == ["[gpu:0]/GPUFanControlState=0"]


def test_no_fan_targets_is_a_failure(
    wrapper: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeNvidiaSettings(listing="\n1 GPU on host:1\n\n    [0] host:1[gpu:0] (GPU)\n")
    with patch.object(wrapper.subprocess, "run", side_effect=fake):
        assert wrapper.set_fan_speed("70") is False
    assert fake.assignments == []
    assert "fan" in capsys.readouterr().err.lower()


# nvidia-settings 6xx sets fans through NVML, which refuses non-root callers
# whatever Coolbits says. This is the refusal it printed on 2026-11-09.
_NVML_REFUSAL = (
    "ERROR: The current user does not have permission for operation\n"
    "ERROR: Error assigning value 1 to attribute 'GPUFanControlState' "
    "(host:1[gpu:0]) as specified in assignment '[gpu:0]/GPUFanControlState=1' "
    "(Operation not permitted for the current user).\n"
)


def test_permission_refusal_as_user_says_how_to_get_root(
    wrapper: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeNvidiaSettings(assign_returncode=1, assign_stderr=_NVML_REFUSAL)
    with patch.object(wrapper.subprocess, "run", side_effect=fake), patch.object(
        wrapper.os, "geteuid", return_value=1000
    ):
        assert wrapper.set_fan_speed("70") is False
    err = capsys.readouterr().err
    assert "install-fan-helper.sh" in err
    assert "root" in err


def test_permission_refusal_as_root_keeps_the_raw_error(
    wrapper: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    # Root refused too: the install hint would be wrong, so show the real text.
    fake = _FakeNvidiaSettings(assign_returncode=1, assign_stderr=_NVML_REFUSAL)
    with patch.object(wrapper.subprocess, "run", side_effect=fake), patch.object(
        wrapper.os, "geteuid", return_value=0
    ):
        assert wrapper.set_fan_speed("70") is False
    err = capsys.readouterr().err
    assert "GPUFanControlState" in err
    assert "install-fan-helper.sh" not in err


def test_root_env_ignores_the_callers_path_and_remote_display(
    wrapper: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under sudo the caller's PATH would pick which nvidia-settings runs as root
    # on distros without secure_path; a remote DISPLAY would aim root elsewhere.
    monkeypatch.setenv("PATH", "/home/alice/evil-bin")
    monkeypatch.setenv("DISPLAY", "attacker.example:0")
    with patch.object(wrapper.os, "geteuid", return_value=0):
        env = wrapper.get_display_env()
    assert env["PATH"] == wrapper.SAFE_PATH
    assert env.get("DISPLAY") != "attacker.example:0"


def test_root_env_takes_xauthority_only_from_the_sudo_user(
    wrapper: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mine = tmp_path / "Xauthority"
    mine.write_text("")
    owner = mine.stat().st_uid
    monkeypatch.setenv("XAUTHORITY", str(mine))
    monkeypatch.setenv("DISPLAY", ":1")
    with patch.object(wrapper.os, "geteuid", return_value=0):
        monkeypatch.setenv("SUDO_UID", str(owner))
        assert wrapper.get_display_env()["XAUTHORITY"] == str(mine)
        assert wrapper.get_display_env()["DISPLAY"] == ":1"
        # Someone else's file (e.g. a root-only one) is never handed to root.
        monkeypatch.setenv("SUDO_UID", str(owner + 1))
        assert wrapper.get_display_env().get("XAUTHORITY") != str(mine)


def test_list_speeds_prints_every_valid_speed(
    wrapper: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    # The installer builds its sudoers rule from this list.
    with patch.object(wrapper.sys, "argv", ["wrapper", "--list-speeds"]), pytest.raises(
        SystemExit
    ) as exit_info:
        wrapper.main()
    assert exit_info.value.code == 0
    listed = capsys.readouterr().out.split()
    assert sorted(listed) == sorted(wrapper.VALID_SPEEDS)
    assert listed[-1] == "auto"
