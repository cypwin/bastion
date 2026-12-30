"""Hermetic tests for the desktop-app launch path.

Covers ``scripts/launch_dashboard.sh`` (conda-env resolution + fail-loud) and
``scripts/install-desktop.sh`` (XDG entry generation + active-env baking).

Design notes
------------
* Fully hermetic: every test builds a throwaway ``$HOME`` with *fake* conda
  envs (a ``python`` shell-stub that exits 0/1 on the import probe) and runs
  the scripts under a minimal ``PATH`` with no real conda. Nothing depends on
  the host having a particular env installed.
* ``BASTION_LAUNCH_SELFTEST=1`` makes ``launch_dashboard.sh`` resolve Python,
  verify deps, and exit *before* touching the GPU / Ollama / broker — so the
  suite never starts a service or calls sudo.
* ``stdin`` is always closed (``DEVNULL``); ``keep_open`` is a TTY-only no-op,
  so a fail path can never block the test on a key-press.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCH_SH = REPO_ROOT / "scripts" / "launch_dashboard.sh"
INSTALL_SH = REPO_ROOT / "scripts" / "install-desktop.sh"
TEMPLATE = REPO_ROOT / "packaging" / "bastion-dashboard.desktop.in"

# A POSIX shell + the coreutils the scripts call must exist.
pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash not available"
)


def _make_fake_env(home: Path, name: str, *, deps_ok: bool) -> Path:
    """Create ``$home/miniforge3/envs/<name>/bin/python`` as a probe stub.

    The stub exits 0 (deps importable) or 1 (missing) for the
    ``python -c "import ..."`` checks the launcher runs.
    """
    bindir = home / "miniforge3" / "envs" / name / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    py = bindir / "python"
    py.write_text(f"#!/bin/bash\nexit {0 if deps_ok else 1}\n")
    py.chmod(0o755)
    return py


def _run_launch(home: Path, tmp_path: Path, **extra_env: str) -> subprocess.CompletedProcess[str]:
    """Run launch_dashboard.sh in selftest mode under a clean, conda-free env."""
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "XDG_RUNTIME_DIR": str(run_dir),
        "BASTION_LAUNCH_SELFTEST": "1",
        **extra_env,
    }
    return subprocess.run(
        ["bash", str(LAUNCH_SH)],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


# ---------------------------------------------------------------------------
# launch_dashboard.sh — Python/env resolution
# ---------------------------------------------------------------------------

def test_autodetects_env_not_named_bastion(tmp_path: Path) -> None:
    """The original bug: only an env literally named 'bastion' was found.

    A deps-capable env under any other name must now be auto-detected.
    """
    home = tmp_path / "home"
    home.mkdir()
    py = _make_fake_env(home, "myenv", deps_ok=True)

    result = _run_launch(home, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Dashboard deps present" in result.stdout
    # Resolved interpreter is the fake env's python, not some system python.
    assert str(py) in result.stdout


def test_skips_envs_missing_deps_and_picks_capable_one(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _make_fake_env(home, "aaa_broken", deps_ok=False)
    good = _make_fake_env(home, "zzz_good", deps_ok=True)

    result = _run_launch(home, tmp_path)

    assert result.returncode == 0, result.stderr
    assert str(good) in result.stdout


def test_fail_loud_when_no_capable_env(tmp_path: Path) -> None:
    """No env with deps anywhere -> exit 1, visible message, no hang."""
    home = tmp_path / "home"
    home.mkdir()
    _make_fake_env(home, "broken", deps_ok=False)

    result = _run_launch(home, tmp_path)

    assert result.returncode == 1
    assert "[!!]" in result.stderr
    # Either flavour of the actionable error is acceptable.
    assert (
        "No Python found" in result.stderr
        or "missing required packages" in result.stderr
    )
    assert "BASTION_CONDA_ENV" in result.stderr


def test_explicit_env_that_cannot_activate_dies(tmp_path: Path) -> None:
    """BASTION_CONDA_ENV set but unactivatable (no conda) -> die, exit 1."""
    home = tmp_path / "home"
    home.mkdir()
    # A capable env exists, but the explicit request must take precedence and
    # fail loudly rather than silently falling through to auto-detect.
    _make_fake_env(home, "myenv", deps_ok=True)

    result = _run_launch(home, tmp_path, BASTION_CONDA_ENV="does_not_exist")

    assert result.returncode == 1
    assert "could not be activated" in result.stderr


def test_selftest_exits_before_starting_services(tmp_path: Path) -> None:
    """Selftest must short-circuit before any GPU/Ollama/broker output."""
    home = tmp_path / "home"
    home.mkdir()
    _make_fake_env(home, "myenv", deps_ok=True)

    result = _run_launch(home, tmp_path)

    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    # None of the service-startup banners should appear.
    for banner in ("Ollama", "BASTION broker", "nvidia-modprobe"):
        assert banner not in combined


# ---------------------------------------------------------------------------
# launch_dashboard.sh — the whole run: Ollama, the broker, the dashboard, the end
# ---------------------------------------------------------------------------

# As the real sg: it refuses an unknown group, else it waits in front of the program.
# A signal ends only sg, and the program behind it goes on.
_SG = f"""#!{sys.executable}
import os, subprocess, sys
with open(os.environ["CALLS"], "a") as calls:
    calls.write(f"sg {{sys.argv[1]}}\\n")
if os.environ["GROUP_EXISTS"] != "yes":
    sys.exit(f"sg: group '{{sys.argv[1]}}' does not exist")
sys.exit(subprocess.Popen(["/bin/sh", "-c", sys.argv[3]]).wait())
"""

# Ollama is up when the test says so. The broker is asked for real, but on the port
# the test gave it: the launcher's own port may be in use on this machine.
_CURL = """#!/bin/bash
case "$*" in
    *:11435/*) [ "$OLLAMA_UP" = yes ] ;;
    *:11434/*) args=("$@"); exec "$REAL_CURL" --noproxy '*' "${args[@]/:11434/:$TEST_PORT}" ;;
    *) exit 7 ;;
esac
"""

_PYTHON = """#!/bin/bash
case "$1 $2" in
    "-m bastion.dashboard") exit 0 ;;
    "-m pip") echo "$*" >> "$CALLS"; exit 0 ;;
    -c*) exit "${DEPS_MISSING:-0}" ;;
    *) BASTION_PORT="$TEST_PORT" exec "$REAL_PYTHON" "$@" ;;
esac
"""

_ID = '#!/bin/bash\n[ "$1" = -un ] && echo me || echo "$GROUPS_OF_ME"\n'
_ONLY_LOGGED = '#!/bin/bash\necho "$(basename "$0") $*" >> "$CALLS"\n'
_NO_SERVICE = "#!/bin/bash\nexit 1\n"
_OLLAMA = '#!/bin/bash\nenv | grep ^OLLAMA_ | grep -v ^OLLAMA_UP= >> "$CALLS"\n'


class _Desk:
    """A desk with a checkout, an Ollama that answers or not, and a real broker."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.calls = root / "calls"
        self.checkout = root / "checkout"
        self.stubs = root / "stubs"
        self.broker_was_left = False
        env_bin = self.home / "miniforge3" / "envs" / "myenv" / "bin"
        for folder in (self.checkout / "scripts", self.stubs, env_bin, root / "run"):
            folder.mkdir(parents=True)
        shutil.copy(LAUNCH_SH, self.checkout / "scripts")
        (self.checkout / "src").symlink_to(REPO_ROOT / "src")
        self.calls.touch()
        for path, text in (
            (self.stubs / "sg", _SG),
            (self.stubs / "curl", _CURL),
            (self.stubs / "id", _ID),
            (self.stubs / "nvidia-smi", "#!/bin/bash\n"),
            (self.stubs / "systemctl", _ONLY_LOGGED),
            (self.stubs / "sudo", _ONLY_LOGGED),
            (env_bin / "python", _PYTHON),
        ):
            path.write_text(text)
            path.chmod(0o755)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = int(sock.getsockname()[1])
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "XDG_RUNTIME_DIR": str(root / "run"),
            "CALLS": str(self.calls),
            "REAL_CURL": shutil.which("curl") or "",
            "REAL_PYTHON": sys.executable,
            "TEST_PORT": str(self.port),
            "BASTION_OLLAMA_PORT": "9",
            "OLLAMA_UP": "yes",
            "GROUP_EXISTS": "no",
            "GROUPS_OF_ME": "me adm",
        }

    def launch(self, **env: str) -> str:
        """Run the launcher to its end, and return what it said."""
        said = self.checkout / "said"
        with said.open("wb") as out:
            launcher = subprocess.Popen(
                ["bash", str(self.checkout / "scripts" / "launch_dashboard.sh")],
                env={**self.env, **env}, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                start_new_session=True,
            )
            try:
                launcher.wait(timeout=90)
                self.broker_was_left = self.listening()
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(launcher.pid, signal.SIGKILL)
                launcher.wait()
        return said.read_text()

    def listening(self) -> bool:
        with socket.socket() as sock:
            return sock.connect_ex(("127.0.0.1", self.port)) == 0


@pytest.fixture
def desk(tmp_path: Path) -> _Desk:
    if shutil.which("curl") is None or shutil.which("pgrep") is None:
        pytest.skip("the launcher needs curl and pgrep")
    return _Desk(tmp_path)


@pytest.mark.parametrize(
    ("group_exists", "groups", "calls"),
    [
        pytest.param("no", "me adm", [], id="no such group"),
        # sg would ask for a group password. And bastion-dev is some other group.
        pytest.param("yes", "me bastion-dev", [], id="not a member"),
        # With the firewall rule in place, only that group reaches Ollama.
        pytest.param("yes", "me bastion adm", ["sg bastion"], id="a member"),
    ],
)
def test_the_launcher_starts_the_broker_and_stops_it_at_the_end(
    desk: _Desk, group_exists: str, groups: str, calls: list[str],
) -> None:
    """The group is only for the optional firewall rule, and most machines have none."""
    said = desk.launch(GROUP_EXISTS=group_exists, GROUPS_OF_ME=groups)
    assert "[ok] Ollama already running" in said
    assert "[ok] BASTION started" in said, said
    assert sorted(set(desk.calls.read_text().splitlines())) == calls, "sudo has no business here"
    assert "Stopping BASTION" in said
    assert not desk.broker_was_left


def test_an_ollama_started_by_hand_gets_only_the_port(desk: _Desk) -> None:
    """The user's own settings hold, and nothing else about his models changes."""
    for name, text in (("systemctl", _NO_SERVICE), ("ollama", _OLLAMA)):
        (desk.stubs / name).write_text(text)
        (desk.stubs / name).chmod(0o755)
    said = desk.launch(OLLAMA_UP="no", OLLAMA_NUM_PARALLEL="3")
    assert "no systemd service found" in said
    assert sorted(desk.calls.read_text().splitlines()) == [
        "OLLAMA_HOST=127.0.0.1:11435", "OLLAMA_NUM_PARALLEL=3",
    ]


def test_a_broker_that_was_there_before_is_left_running(desk: _Desk) -> None:
    broker = subprocess.Popen(
        [sys.executable, "-m", "bastion"], cwd=desk.checkout,
        env={**desk.env, "BASTION_PORT": str(desk.port), "PYTHONPATH": "src"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not desk.listening() and time.monotonic() < deadline:
            time.sleep(0.1)
        said = desk.launch()
        assert "[ok] BASTION already running" in said, said
        assert "Stopping BASTION" not in said
        assert desk.broker_was_left
    finally:
        broker.kill()
        broker.wait()


def test_the_launcher_installs_only_versions_the_project_supports(desk: _Desk) -> None:
    profile = desk.home / "miniforge3" / "etc" / "profile.d"
    profile.mkdir(parents=True)
    (profile / "conda.sh").write_text(
        'conda() { [ "$1" = activate ] && PATH="$HOME/miniforge3/envs/$2/bin:$PATH"; }\n'
    )
    desk.launch(BASTION_CONDA_ENV="myenv", DEPS_MISSING="1")
    asked = set(re.findall(r"[a-z]+[<>=]\S+", desk.calls.read_text()))
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    allowed = {*project["dependencies"], *project["optional-dependencies"]["dashboard"]}
    assert {re.split("[<>=]", r)[0] for r in asked} == {"textual", "httpx", "psutil"}
    assert asked <= allowed


def test_launcher_syntax_is_valid() -> None:
    result = subprocess.run(
        ["bash", "-n", str(LAUNCH_SH)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# install-desktop.sh — XDG entry generation
# ---------------------------------------------------------------------------

def _run_install(
    tmp_path: Path, *args: str, conda_env: str | None
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    data_home = tmp_path / "data"
    config_home = tmp_path / "cfg"
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "XDG_DATA_HOME": str(data_home),
        "XDG_CONFIG_HOME": str(config_home),
    }
    if conda_env is not None:
        env["CONDA_DEFAULT_ENV"] = conda_env
    result = subprocess.run(
        ["bash", str(INSTALL_SH), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    app_entry = data_home / "applications" / "bastion-dashboard.desktop"
    autostart_entry = config_home / "autostart" / "bastion-dashboard.desktop"
    return result, app_entry, autostart_entry


def test_install_writes_app_and_autostart(tmp_path: Path) -> None:
    result, app_entry, autostart_entry = _run_install(
        tmp_path, "install", conda_env="myenv"
    )
    assert result.returncode == 0, result.stderr
    assert app_entry.is_file()
    assert autostart_entry.is_file()


def test_install_bakes_active_conda_env_into_exec(tmp_path: Path) -> None:
    _, app_entry, _ = _run_install(tmp_path, "install", conda_env="myenv")
    exec_line = next(
        ln for ln in app_entry.read_text().splitlines() if ln.startswith("Exec=")
    )
    assert "env BASTION_CONDA_ENV=myenv" in exec_line
    assert "launch_dashboard.sh" in exec_line


def test_install_omits_env_prefix_for_base(tmp_path: Path) -> None:
    """A 'base' (or unset) env must not bake a misleading BASTION_CONDA_ENV."""
    _, app_entry, _ = _run_install(tmp_path, "install", conda_env="base")
    exec_line = next(
        ln for ln in app_entry.read_text().splitlines() if ln.startswith("Exec=")
    )
    assert "BASTION_CONDA_ENV" not in exec_line
    assert exec_line.endswith("launch_dashboard.sh")


def test_no_autostart_flag_skips_autostart(tmp_path: Path) -> None:
    result, app_entry, autostart_entry = _run_install(
        tmp_path, "--no-autostart", conda_env="myenv"
    )
    assert result.returncode == 0, result.stderr
    assert app_entry.is_file()
    assert not autostart_entry.exists()


def test_uninstall_removes_entries(tmp_path: Path) -> None:
    _run_install(tmp_path, "install", conda_env="myenv")
    result, app_entry, autostart_entry = _run_install(
        tmp_path, "uninstall", conda_env=None
    )
    assert result.returncode == 0, result.stderr
    assert not app_entry.exists()
    assert not autostart_entry.exists()


def test_generated_entry_is_valid_desktop_file(tmp_path: Path) -> None:
    _, app_entry, _ = _run_install(tmp_path, "install", conda_env="myenv")
    text = app_entry.read_text()
    assert text.startswith("[Desktop Entry]")
    assert "Type=Application" in text
    assert "Terminal=true" in text
    # Template placeholder must be fully substituted.
    assert "@LAUNCHER@" not in text


def test_installer_syntax_is_valid() -> None:
    result = subprocess.run(
        ["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
