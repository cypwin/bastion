"""The example systemd files, started the way systemd would start them.

A test run has no systemd. So a test fills in a unit's placeholders, takes the
command line, the folder and the environment from the file, and runs that. Where
the unit asks for a read-only home, the broker gets a home it can't write to.
"""

from __future__ import annotations

import http.client
import importlib.util
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SYSTEMD = REPO / "systemd"
SYSTEM_UNIT = SYSTEMD / "bastion.service.example"
USER_UNIT = SYSTEMD / "bastion-user.service.example"
OVERRIDE = SYSTEMD / "ollama-port-override.conf.example"
BOTH_UNITS = pytest.mark.parametrize("unit", [SYSTEM_UNIT, USER_UNIT], ids=lambda u: u.stem)

Settings = dict[str, list[tuple[str, str]]]


def _settings(text: str) -> Settings:
    """The active lines of a unit file, by section. A key may appear twice."""
    sections: Settings = {}
    for line in map(str.strip, text.splitlines()):
        if line.startswith("["):
            section = sections.setdefault(line.strip("[]"), [])
        elif line and line[0] not in "#;":
            key, _, value = line.partition("=")
            section.append((key, value))
    return sections


def _one(settings: Settings, section: str, key: str) -> str | None:
    return dict(settings.get(section, [])).get(key)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _alive(port: int) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/broker/livez")
        return connection.getresponse().status == 200
    except OSError:
        return False
    finally:
        connection.close()


class Machine:
    """A checkout, a home folder, and what the unit file makes of them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.checkout = root / "checkout"
        for folder in (self.home, self.checkout / "config", root / "bin"):
            folder.mkdir(parents=True)
        (self.checkout / "src").symlink_to(REPO / "src")
        self.log = ""

    def bastion(self, *args: str) -> None:
        """What the reader runs in his own shell before he starts the service."""
        subprocess.run(
            [sys.executable, "-m", "bastion", *args], check=True, capture_output=True,
            env={"HOME": str(self.home), "PYTHONPATH": str(REPO / "src"),
                 "PATH": str(self.root / "bin")},
        )

    def filled_in(self, unit: Path) -> str:
        text = unit.read_text()
        for placeholder, value in (
            ("<RUN_USER>", "someone"),
            ("<BASTION_DIR>", str(self.checkout)),
            ("<PYTHON_PATH>", sys.executable),
        ):
            text = text.replace(placeholder, value)
        return text

    def data_folder(self, settings: Settings) -> Path:
        """Where the unit lets the broker keep its records, made as systemd makes it."""
        state = _one(settings, "Service", "StateDirectory")
        if state is None:
            return self.home / ".local" / "share" / "bastion"
        folder = self.root / "var-lib" / state
        folder.mkdir(parents=True, mode=0o700)
        return folder

    def start_and_stop(self, unit: Path) -> Path:
        """Start the unit's command, wait for an answer, stop it. Returns the data folder."""
        settings = _settings(self.filled_in(unit))
        data = self.data_folder(settings)
        port = _free_port()
        env = {
            "HOME": str(self.home),
            "PATH": str(self.root / "bin"),  # no nvidia-smi: never the machine's own card
            "BASTION_PORT": str(port),
            "BASTION_OLLAMA_PORT": str(_free_port()),
            "BASTION_PERSISTENCE_ENABLED": "true" if _HAS_SQLITE else "false",
        }
        for key, value in settings["Service"]:
            if key == "Environment":
                for assignment in shlex.split(value):
                    name, _, setting = assignment.partition("=")
                    env[name] = setting.replace(f"/var/lib/{data.name}", str(data))
        read_only_home = _one(settings, "Service", "ProtectHome") == "read-only"
        command = _one(settings, "Service", "ExecStart")
        folder = _one(settings, "Service", "WorkingDirectory")
        assert command and folder
        log = self.root / "broker.log"
        with log.open("wb") as out:
            if read_only_home:
                _set_home_mode(self.home, 0o500)
            broker = subprocess.Popen(
                shlex.split(command), cwd=folder, env=env, stdout=out, stderr=out,
            )
            try:
                deadline = time.monotonic() + 60
                while not (up := _alive(port)) and time.monotonic() < deadline:
                    if broker.poll() is not None:
                        break
                    time.sleep(0.1)
                assert up, f"exit {broker.poll()}:\n{log.read_text()[-3000:]}"
                broker.send_signal(signal.SIGTERM)
                assert broker.wait(timeout=30) == 0, log.read_text()[-3000:]
            finally:
                if broker.poll() is None:
                    broker.kill()
                    broker.wait()
                _set_home_mode(self.home, 0o700)
        self.log = log.read_text()
        return data


def _set_home_mode(home: Path, mode: int) -> None:
    """Open or close every folder in *home*. Opening goes from the top down."""
    folders = [home]
    for folder in folders:
        folder.chmod(0o700)
        folders += [f for f in folder.iterdir() if f.is_dir()]
    for folder in folders:
        folder.chmod(mode)


_HAS_SQLITE = importlib.util.find_spec("aiosqlite") is not None


@pytest.fixture
def machine(tmp_path: Path) -> Iterator[Machine]:
    if os.geteuid() == 0:
        pytest.skip("root may write to a read-only folder, so the test would prove nothing")
    yield Machine(tmp_path)


# ── The first start ──────────────────────────────────────────────────


@BOTH_UNITS
def test_the_service_starts_after_the_documented_steps(machine: Machine, unit: Path) -> None:
    """`bastion --init-config`, then the unit: it finds that config and keeps its records."""
    machine.bastion("--init-config")
    data = machine.start_and_stop(unit)
    assert "Loading config from" in machine.log
    assert (data / "bastion-audit.jsonl").exists()
    assert "Using fallback audit path" not in machine.log
    if _HAS_SQLITE:
        assert (data / "bastion.db").exists()
        assert "falling back to in-memory" not in machine.log


def test_the_system_service_starts_for_a_user_who_never_ran_bastion(machine: Machine) -> None:
    """The config lies in the checkout, and the read-only home holds no folder of ours."""
    shutil.copyfile(
        REPO / "config" / "broker.example.yaml", machine.checkout / "config" / "broker.yaml",
    )
    data = machine.start_and_stop(SYSTEM_UNIT)
    assert "Loading config from config/broker.yaml" in machine.log
    assert (data / "bastion-audit.jsonl").exists()
    assert list(machine.home.iterdir()) == []


def test_the_records_of_the_system_service_are_private_to_its_user() -> None:
    """The audit log can hold prompts. systemd makes the folder readable by all, unless told."""
    settings = _settings(SYSTEM_UNIT.read_text())
    assert _one(settings, "Service", "StateDirectory") == "bastion"
    assert _one(settings, "Service", "StateDirectoryMode") == "0700"
    assert ("Environment", "BASTION_DATA_DIR=/var/lib/bastion") in settings["Service"]


def test_the_system_service_needs_no_group_that_nobody_made() -> None:
    """systemd refuses to start a service whose Group= does not exist."""
    assert _one(_settings(SYSTEM_UNIT.read_text()), "Service", "Group") is None


# ── A start that keeps failing ───────────────────────────────────────


@BOTH_UNITS
def test_systemd_gives_up_on_a_broker_that_cannot_start(unit: Path) -> None:
    """The limit counts only from [Unit], and only if the starts fit into the interval."""
    settings = _settings(unit.read_text())
    assert not [k for k, _ in settings["Service"] if k.startswith("StartLimit")]
    burst = int(_one(settings, "Unit", "StartLimitBurst") or 0)
    interval = int(_one(settings, "Unit", "StartLimitIntervalSec") or 0)
    pause = int(_one(settings, "Service", "RestartSec") or 0)
    assert burst > 0
    assert burst * (pause + 5) < interval, "slow starts would never reach the limit"


def test_the_user_service_outlasts_a_slow_network_at_boot() -> None:
    """It can't wait for the network, so an address of the LAN may not be there yet."""
    settings = _settings(USER_UNIT.read_text())
    burst = int(_one(settings, "Unit", "StartLimitBurst") or 0)
    pause = int(_one(settings, "Service", "RestartSec") or 0)
    assert (burst - 1) * pause >= 45, "even if every start fails at once"


@pytest.mark.parametrize(("guide", "unit"), [
    ("systemd/README.md", USER_UNIT),
    ("systemd/README.md", SYSTEM_UNIT),
    ("docs/deployment.md", SYSTEM_UNIT),
], ids=["readme-user", "readme-system", "deployment-system"])
def test_the_guides_say_when_systemd_gives_up_and_how_to_go_on(guide: str, unit: Path) -> None:
    """Until the interval is over, systemd refuses a start by hand as well."""
    text = " ".join((REPO / guide).read_text().split())
    settings = _settings(unit.read_text())
    burst = _one(settings, "Unit", "StartLimitBurst")
    minutes = int(_one(settings, "Unit", "StartLimitIntervalSec") or 0) // 60
    assert re.search(rf"\b{burst} failed starts within {minutes} minute", text)
    systemctl = "systemctl --user" if unit is USER_UNIT else "sudo systemctl"
    assert f"{systemctl} reset-failed bastion" in text


@BOTH_UNITS
def test_systemd_knows_every_line(tmp_path: Path, unit: Path) -> None:
    """systemd ignores a setting it finds in the wrong section, and only its log says so."""
    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze is not installed")
    installed = tmp_path / "bastion.service"
    installed.write_text(
        unit.read_text().replace("<RUN_USER>", "daemon").replace("<BASTION_DIR>", str(REPO))
        .replace("<PYTHON_PATH>", sys.executable)
    )
    scope = ["--user"] if unit is USER_UNIT else []
    run = subprocess.run(
        ["systemd-analyze", *scope, "verify", str(installed)], capture_output=True, text=True,
    )
    told = run.stdout + run.stderr
    if re.search(r"^Failed to (setup|initialize)", told, re.MULTILINE):
        pytest.skip(f"systemd-analyze can't run here: {told.strip()}")
    assert not [line for line in told.splitlines() if line.startswith(f"{installed}:")]


# ── What the guides and the files promise each other ─────────────────


@pytest.mark.parametrize("guide", ["docs/deployment.md", "systemd/README.md"])
def test_the_guides_name_the_placeholders_the_files_have(guide: str) -> None:
    text = (REPO / guide).read_text()
    named = set(re.findall(r"^\s*\| `(<[A-Z_]+>)`", text, re.MULTILINE))
    in_files = {
        p for f in SYSTEMD.glob("*.example") for p in re.findall(r"<[A-Z_]+>", f.read_text())
    }
    assert named, f"{guide} has no table of placeholders"
    assert named <= in_files
    in_unit = set(re.findall(r"<[A-Z_]+>", SYSTEM_UNIT.read_text())) - {"<PLACEHOLDERS>"}
    assert in_unit <= named


def _part(page: str, start: str, end: str) -> str:
    return (REPO / page).read_text().split(start, 1)[1].split(end, 1)[0]


@pytest.mark.parametrize(("page", "start", "end"), [
    ("systemd/README.md", "\n## Setup — user service", "\n## "),
    ("systemd/README.md", "\n## Setup — system service", "\n## "),
    ("docs/deployment.md", "\n## Systemd Services", "\n## "),
    ("systemd/bastion-user.service.example", "# SETUP", "\n[Unit]"),
    ("systemd/bastion.service.example", "# SETUP", "\n[Unit]"),
], ids=["readme-user", "readme-system", "deployment", "user-unit", "system-unit"])
def test_ollama_has_left_the_port_before_bastion_first_starts(
    page: str, start: str, end: str,
) -> None:
    """BASTION can't start while Ollama has its port, and after some tries systemd gives up."""
    before, found, _ = _part(page, start, end).partition("enable --now bastion")
    assert found
    assert "11435" in before
    if page.endswith(".md"):
        assert "sudo systemctl restart ollama" in before
    else:
        assert OVERRIDE.name in before, "that file has the commands"


def test_the_deployment_guide_installs_into_an_environment_of_its_own() -> None:
    """Ubuntu and Debian refuse `pip install` into the system's own Python."""
    text = (REPO / "docs" / "deployment.md").read_text()
    made = re.search(r'python3 -m venv "\$HOME/([\w.-]+)"', text.split("pip install -e", 1)[0])
    assert made, "no environment before the install"
    assert f'source "$HOME/{made[1]}/bin/activate"\npip install -e' in text
    row = next(line for line in text.splitlines() if "| `<PYTHON_PATH>` |" in line)
    assert f"/home/john/{made[1]}/bin/python" in row, "the example is some other Python"


def test_moving_the_port_changes_nothing_else_about_ollama() -> None:
    assert _settings(OVERRIDE.read_text()) == {
        "Service": [("Environment", '"OLLAMA_HOST=127.0.0.1:11435"')],
    }


def test_no_guide_or_unit_uses_a_fixed_group_number() -> None:
    """A number is some other program's group on the next machine."""
    fixed = re.compile(r"groupadd\s.*-g\s*\d|skgid\s*!?=*\s*\d|\bGID\s+\d", re.IGNORECASE)
    pages = [*(REPO / "docs").glob("*.md"), *SYSTEMD.iterdir(), *(REPO / "scripts").glob("*.sh")]
    found = [
        f"{page.name}: {line.strip()}"
        for page in pages for line in page.read_text().splitlines() if fixed.search(line)
    ]
    assert found == []
