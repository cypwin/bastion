"""The broker's key reaches the dashboard and ``bastion diagnose`` without the command line.

A program's arguments can be read by every user of the machine. Its environment and a file
with the right mode can't.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.standins import SOURCE, broker, free_port, run

KEY = "a-key-for-tests"


@pytest.fixture(scope="module")
def locked(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A real broker that wants a key from this machine, too."""
    home = tmp_path_factory.mktemp("locked")
    config = home / "my.yaml"
    config.write_text(
        f"ollama:\n  port: {free_port()}\n"
        f"auth:\n  enabled: true\n  require_auth_loopback: true\n  api_keys: [{KEY}]\n"
        "  lockout:\n    enabled: false\n",
    )
    port = free_port()
    with broker(home, port, "--config", str(config)):
        yield f"http://127.0.0.1:{port}"


def test_without_a_key_it_says_how_to_give_one(locked: str, tmp_path: Path) -> None:
    said = run(tmp_path, "diagnose", "--url", locked).stdout
    assert "wants a key" in said
    assert "--api-key-file" in said and "BASTION_API_KEY" in said


@pytest.mark.parametrize("way", ["variable", "file", "argument"])
def test_the_key_gets_in(way: str, locked: str, tmp_path: Path) -> None:
    file = tmp_path / "token"
    file.write_text(f"{KEY}\n")
    arguments, more = {
        "variable": ([], {"BASTION_API_KEY": KEY}),
        "file": (["--api-key-file", str(file)], {"BASTION_API_KEY": "an-old-one"}),
        "argument": (["--api-key", KEY], {"BASTION_API_KEY": "an-old-one"}),
    }[way]
    ended = run(tmp_path, "diagnose", "--url", locked, *arguments, **more)
    assert ended.returncode == 0
    assert "wants a key" not in ended.stdout


def test_a_broker_that_wants_a_key_is_still_known_for_one(locked: str, tmp_path: Path) -> None:
    port = locked.rsplit(":", 1)[1]
    report = run(tmp_path, "--validate", "--port", port, "--ollama-port", str(free_port())).stdout
    assert f"[PASS] Port: {port}: BASTION already running" in report


@pytest.mark.parametrize("module", ["bastion", "bastion.dashboard"])
def test_a_key_file_that_gives_no_key_is_named(module: str, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.write_text("\n")
    command = ["diagnose"] if module == "bastion" else []
    for file, why in ((empty, "no key in"), (tmp_path / "nowhere", "No such file")):
        ended = run(tmp_path, *command, "--api-key-file", str(file), module=module)
        assert ended.returncode == 2
        assert why in ended.stderr and str(file) in ended.stderr
        assert "Traceback" not in ended.stderr


@pytest.mark.parametrize("way", ["variable", "file"])
def test_the_dashboard_takes_the_key_the_same_way(
    way: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bastion.dashboard as dashboard
    import bastion.dashboard.app as app

    keys = []

    class Shown:
        def __init__(self, **options: object) -> None:
            keys.append(options["api_key"])

        def run(self) -> None: ...

        def release_fan(self) -> None: ...

    monkeypatch.setattr(app, "BastionDashboard", Shown)
    arguments = ["--admin-url", f"http://127.0.0.1:{free_port()}"]
    if way == "file":
        (tmp_path / "token").write_text(f"{KEY}\n")
        arguments += ["--api-key-file", str(tmp_path / "token")]
    else:
        monkeypatch.setenv("BASTION_API_KEY", KEY)
    dashboard.main(arguments)
    assert keys == [KEY]


def test_the_help_warns_about_the_key_on_the_command_line(tmp_path: Path) -> None:
    for module, command in (("bastion", ["diagnose"]), ("bastion.dashboard", [])):
        told = " ".join(run(tmp_path, *command, "--help", module=module).stdout.split())
        assert "Every user of this machine can read it" in told
        assert "BASTION_API_KEY" in told


def test_without_the_extra_the_dashboard_names_it(tmp_path: Path) -> None:
    """`pip install bastion-broker` installs the command, but not what it needs."""
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "sitecustomize.py").write_text(
        "import sys\nsys.modules['textual'] = sys.modules['rich'] = None\n",
    )
    for more in ([], ["--sparkline-width", "10"]):
        ended = run(
            tmp_path, *more, module="bastion.dashboard", PYTHONPATH=f"{hidden}:{SOURCE}",
        )
        assert ended.returncode == 1
        assert 'pip install "bastion-broker[dashboard]"' in ended.stderr
        assert "Traceback" not in ended.stderr
