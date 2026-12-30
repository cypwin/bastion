"""When ``bastion`` can't start it says why and what to do, and ``--validate`` agrees."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from tests.standins import ask, broker, free_port, ollama, run


def _start(home: Path, *arguments: str, **more: str) -> str:
    """Start the broker, expect it to give up at once, and return what it told."""
    ended = run(home, *arguments, timeout=30, **more)
    assert ended.returncode == 1, ended.stderr
    assert "Traceback" not in ended.stderr
    assert "BASTION started" not in ended.stderr
    return ended.stderr.strip().splitlines()[-1]


def test_an_ollama_that_was_never_moved_is_named(tmp_path: Path) -> None:
    with ollama({"a:1b": 1}) as state:
        told = _start(tmp_path, "--port", str(state.port), "--ollama-port", str(free_port()))
    assert f"Ollama itself listens on port {state.port}" in told
    assert "OLLAMA_HOST=127.0.0.1:11435" in told


def test_another_program_on_the_port_is_no_mystery(tmp_path: Path) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        taken = other.getsockname()[1]
        for arguments in (
            ["--port", str(taken)], ["--port", str(free_port()), "--admin-port", str(taken)],
        ):
            told = _start(tmp_path, *arguments, "--ollama-port", str(free_port()))
            assert f"port {taken} is in use by another program" in told
            assert "ss -tlnp" in told


def test_a_second_broker_is_told_about_the_first(tmp_path: Path) -> None:
    port = free_port()
    with broker(tmp_path, port, "--ollama-port", str(free_port())):
        told = _start(tmp_path, "--port", str(port), "--ollama-port", str(free_port()))
        assert f"already running on port {port}" in told
        assert ask(port, "/broker/livez")[0] == 200


def test_a_broker_that_would_send_requests_to_itself_does_not_start(tmp_path: Path) -> None:
    port = str(free_port())
    told = _start(tmp_path, "--port", port, "--ollama-port", port)
    assert "to itself" in told and "ollama.port" in told
    report = run(tmp_path, "--validate", "--port", port, "--ollama-port", port)
    assert report.returncode == 1
    assert "[FAIL] Start:" in report.stdout and "to itself" in report.stdout


def test_missing_persistence_package_is_found_before_the_start(tmp_path: Path) -> None:
    """Without it the broker began to start, and ended in a traceback."""
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "sitecustomize.py").write_text("import sys\nsys.modules['aiosqlite'] = None\n")
    from tests.standins import SOURCE

    more = {"BASTION_PERSISTENCE_ENABLED": "true", "PYTHONPATH": f"{hidden}:{SOURCE}"}
    ports = ["--port", str(free_port()), "--ollama-port", str(free_port())]
    told = _start(tmp_path, *ports, **more)
    assert 'pip install "bastion-broker[persistence]"' in told
    report = run(tmp_path, "--validate", *ports, **more).stdout
    assert "[FAIL] Start:" in report and "bastion-broker[persistence]" in report


# ── the command line says what it does not take ─────────────────────────


@pytest.mark.parametrize("option", ["--port", "--ollama-port", "--admin-port"])
@pytest.mark.parametrize("value", ["99999", "-1", "http", "1.5"])
def test_a_number_that_is_no_port_is_refused(option: str, value: str, tmp_path: Path) -> None:
    ended = run(tmp_path, option, value)
    assert ended.returncode == 2
    assert option in ended.stderr
    assert "is not a port" in ended.stderr or "expected one argument" in ended.stderr


@pytest.mark.parametrize("option", ["--port", "--ollama-port"])
def test_port_zero_is_refused(option: str, tmp_path: Path) -> None:
    assert run(tmp_path, option, "0").returncode == 2


def test_a_port_from_the_config_is_held_to_the_same_range(tmp_path: Path) -> None:
    told = _start(tmp_path, BASTION_PORT="99999")
    assert "server.port is 99999" in told and "65535" in told


def test_control_admin_port_zero_turns_two_port_mode_off(tmp_path: Path) -> None:
    port = free_port()
    config = tmp_path / "my.yaml"
    config.write_text(f"server:\n  admin_port: {free_port()}\nollama:\n  port: {free_port()}\n")
    with broker(tmp_path, port, "--config", str(config), "--admin-port", "0"):
        assert ask(port, "/broker/status")[0] == 200


def test_help_for_init_creates_no_token(tmp_path: Path) -> None:
    token = tmp_path / "config" / "token"
    ended = run(tmp_path, "init", "--help")
    assert ended.returncode == 0 and "--rotate" in ended.stdout
    assert not token.exists()

    assert run(tmp_path, "init").returncode == 0
    first = token.read_text()
    typo = run(tmp_path, "init", "--rotat")
    assert typo.returncode == 2 and "--rotat" in typo.stderr
    assert token.read_text() == first
    assert run(tmp_path, "init", "--rotate").returncode == 0
    assert token.read_text() != first
