"""A stranger's first ten minutes: install, --init-config, --validate, start.

From the UX review of 2026-11-28 (rows a5, a6, a7, a10, b5) and the health audit
of 2026-11-11: the generated config made the broker refuse to start, --validate
passed anyway, and a misspelled limit fell back to its default without a word.
"""

from __future__ import annotations

import fnmatch
import logging
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

import bastion
import bastion.__main__ as cli
import bastion.config as config_module
from bastion.auth import public_bind_auth_error
from bastion.config import load_config, unknown_config_keys
from bastion.models import AuthConfig, BrokerConfig, ServerConfig
from bastion.validate import (
    CheckStatus,
    check_config_keys,
    check_ollama,
    check_port,
    check_start,
    run_all_checks,
)

REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "config" / "broker.example.yaml"


@contextmanager
def _listener(answers: dict[str, tuple[int, str]], server: str = "") -> Iterator[int]:
    """A real HTTP server on a free loopback port; unknown paths answer 404."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 — the base class names it
            status, body = answers.get(self.path, (404, "404 page not found"))
            self.send_response_only(status)
            if server:
                self.send_header("Server", server)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


OLLAMA = {"/": (200, "Ollama is running"), "/api/tags": (200, '{"models": []}')}
BASTION = {**OLLAMA, "/broker/livez": (200, "ok"), "/broker/status": (200, "{}")}
# Two-port mode: this port only proxies, so /broker/* is Ollama's own 404.
BASTION_PROXY_ONLY = OLLAMA


def _free_port() -> int:
    with _listener({}) as port:
        return port


# ── --init-config writes a config the broker starts with ────────────────


@pytest.mark.parametrize("installed_as", ["checkout", "wheel"])
def test_the_generated_config_starts_a_broker(
    installed_as: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "cfg"))
    if installed_as == "wheel":
        # In a wheel the example sits inside the package, and there is no repo.
        packaged = tmp_path / "site-packages" / "bastion" / "broker.example.yaml"
        packaged.parent.mkdir(parents=True)
        packaged.write_text(EXAMPLE.read_text())
        monkeypatch.setattr(cli, "_EXAMPLE_CONFIG_PLACES", (packaged,))
    cli._generate_config()
    written = tmp_path / "cfg" / "broker.yaml"
    assert written.read_text() == EXAMPLE.read_text()
    config = load_config(written)
    assert config.server.host == "127.0.0.1"
    assert public_bind_auth_error(config.auth, config.server.host) is None


def test_the_help_does_not_promise_figures_the_file_lacks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A reader who looks for the size of the card doesn't find it: BASTION asks the card."""
    assert "total_vram_gb" not in EXAMPLE.read_text()
    monkeypatch.setattr(sys, "argv", ["bastion", "--help"])
    with pytest.raises(SystemExit):
        cli.main()
    said = " ".join(capsys.readouterr().out.split("--init-config")[-1].split("--")[0].split())
    assert "size of the card is not in it" in said
    assert "detected" not in said


def test_a_missing_example_is_an_error_not_a_different_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(cli, "_EXAMPLE_CONFIG_PLACES", (tmp_path / "nowhere.yaml",))
    with pytest.raises(SystemExit) as stop:
        cli._generate_config()
    assert stop.value.code == 1
    assert not (tmp_path / "cfg" / "broker.yaml").exists()


def test_the_wheel_carries_the_example() -> None:
    import tomllib

    build = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["hatch"]["build"]
    included = build["targets"]["wheel"]["force-include"]
    target = included["config/broker.example.yaml"]
    # Where the wheel puts it must be the first place --init-config looks.
    installed_beside = Path(cli.__file__).resolve().parents[1]
    assert installed_beside / target == cli._EXAMPLE_CONFIG_PLACES[0]


def test_the_docker_build_has_every_file_the_wheel_needs() -> None:
    """The image builds the wheel from the files its first stage copies in."""
    import tomllib

    project = tomllib.loads((REPO / "pyproject.toml").read_text())
    needed = {project["project"]["readme"], "pyproject.toml", "src/bastion"}
    needed |= set(project["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"])
    stage = (REPO / "Dockerfile").read_text().split(" AS builder", 1)[1].split("\nFROM ", 1)[0]
    copied = [
        source.rstrip("/")
        for line in stage.splitlines() if line.startswith("COPY ")
        for source in line.split()[1:-1]
    ]
    missing = [n for n in needed if not any(n == c or n.startswith(f"{c}/") for c in copied)]
    assert missing == []
    patterns = (REPO / ".dockerignore").read_text().split()
    assert [n for n in needed if _docker_ignores(patterns, n)] == []


def test_the_docker_pages_name_the_users_number_the_image_has() -> None:
    """Whoever mounts a private config has to give the file to that number."""
    made = re.search(
        r"groupadd -r -g (\d+) bastion && useradd -r -u (\d+) ", (REPO / "Dockerfile").read_text(),
    )
    assert made is not None, "without a fixed number no page could name it"
    for page in ("docs/deployment.md", "examples/docker-compose/README.md"):
        assert f"sudo chown {made[2]} my-broker.yaml" in (REPO / page).read_text(), page


def _docker_ignores(patterns: list[str], path: str) -> bool:
    """Docker's own rule: a pattern hits the path or a folder above it, from the root."""
    parts = path.split("/")
    above = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    for pattern in patterns:
        assert not pattern.startswith("!"), "an exception needs a fuller check than this"
        plain = pattern.strip("/")
        tails = [plain, plain.removeprefix("**/")] if plain.startswith("**/") else [plain]
        for place in above:
            # A * stays inside one folder, so both sides must have as many parts.
            if any(
                tail.count("/") == place.count("/") and fnmatch.fnmatchcase(place, tail)
                for tail in tails
            ):
                return True
            if plain.startswith("**/") and fnmatch.fnmatchcase(place.split("/")[-1], tails[-1]):
                return True
    return False


@pytest.mark.parametrize(
    ("pattern", "ignored"),
    [("config/", True), ("config", True), ("**/*.yaml", True), ("config/*.yaml", True),
     ("*.yaml", False), ("docs/", False)],
)
def test_control_the_docker_rule_is_read_as_docker_reads_it(pattern: str, ignored: bool) -> None:
    assert _docker_ignores([pattern], "config/broker.example.yaml") is ignored


# ── the config folder is honoured when reading, too ─────────────────────


def test_the_config_folder_variable_works_both_ways(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "elsewhere"
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(folder))
    assert config_module._find_config(None) is None or "elsewhere" not in str(
        config_module._find_config(None))
    cli._generate_config()
    assert config_module._find_config(None) == folder / "broker.yaml"


def test_a_home_that_cannot_be_read_does_not_stop_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A service user often has no right to the home folder it is given."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "empty"))
    monkeypatch.setenv("HOME", str(tmp_path / "locked"))
    monkeypatch.setattr(config_module, "_CONFIG_SEARCH_PATHS", [])
    exists = Path.exists

    def locked(path: Path, **kwargs: Any) -> bool:
        if "locked" in path.parts:
            raise PermissionError(13, "Permission denied", str(path))
        return exists(path, **kwargs)

    monkeypatch.setattr(Path, "exists", locked)
    assert config_module._find_config(None) is None
    assert "Permission denied" in caplog.text, "it may hold limits, so say it was not read"


def test_a_user_without_a_home_starts_when_both_folders_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As in a container that runs under a number with no entry in /etc/passwd."""
    from bastion import paths

    monkeypatch.setattr(config_module, "_CONFIG_SEARCH_PATHS", [])
    monkeypatch.setattr(Path, "home", MagicMock(side_effect=RuntimeError("no home directory")))
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path / "d"))
    assert paths.data_dir() == tmp_path / "d"
    assert paths.config_dir() == tmp_path / "c"
    assert paths.token_path() == tmp_path / "c" / "token"
    assert config_module._find_config(None) is None


def test_loading_a_config_makes_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hardened service may not write to the home folder, so looking must be enough."""
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "none-yet"))
    config = tmp_path / "broker.yaml"
    config.write_text("server:\n  port: 1\n")
    assert load_config(config).server.port == 1
    assert not (tmp_path / "none-yet").exists()


def test_the_calibration_is_read_from_where_the_stress_test_writes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bastion.stress import CalibrationResult, write_profile

    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "c"))
    written = write_profile(CalibrationResult(gpu_name="a card"))
    assert written.parent == tmp_path / "c"
    profile = config_module._load_gpu_profile()
    assert profile is not None and profile["gpu"]["name"] == "a card"


def test_the_xdg_folder_is_searched_when_both_variables_are_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_module, "_CONFIG_SEARCH_PATHS", [])
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "empty"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    config = tmp_path / "xdg" / "bastion" / "broker.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("server:\n  port: 1\n")
    assert config_module._find_config(None) == config


def test_a_chosen_folder_that_cannot_be_read_stops_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path / "chosen"))
    monkeypatch.setattr(Path, "exists", MagicMock(side_effect=PermissionError(13, "no")))
    with pytest.raises(PermissionError):
        config_module._find_config(None)


def test_a_folder_set_by_hand_wins_over_a_file_that_happens_to_be_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "broker.yaml").write_text("server:\n  port: 1\n")
    folder = tmp_path / "chosen"
    folder.mkdir()
    (folder / "broker.yaml").write_text("server:\n  port: 2\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BASTION_CONFIG_DIR", str(folder))
    assert load_config().server.port == 2


def test_without_the_variable_the_order_is_as_documented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BASTION_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "xdg" / "bastion").mkdir(parents=True)
    (tmp_path / "xdg" / "bastion" / "broker.yaml").write_text("server:\n  port: 3\n")
    monkeypatch.chdir(tmp_path)
    if not Path("/etc/bastion/broker.yaml").exists():
        assert load_config().server.port == 3
    (tmp_path / "broker.yaml").write_text("server:\n  port: 1\n")
    assert load_config().server.port == 1


@pytest.mark.parametrize("variable", ["BASTION_CONFIG_DIR", "XDG_CONFIG_HOME"])
def test_a_config_in_the_documented_home_folder_is_still_found(
    variable: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pointing the variable at a folder without a config must not drop your limits."""
    if Path("/etc/bastion/broker.yaml").exists():
        pytest.skip("this host has a system-wide config, which comes first")
    home = tmp_path / "home"
    (home / ".config" / "bastion").mkdir(parents=True)
    (home / ".config" / "bastion" / "broker.yaml").write_text("gpu:\n  max_temperature_c: 70\n")
    (tmp_path / "empty").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BASTION_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(variable, str(tmp_path / "empty"))
    assert load_config().gpu.max_temperature_c == 70


@pytest.mark.parametrize("empty", ["XDG_CONFIG_HOME", "BASTION_CONFIG_DIR"])
def test_an_empty_folder_variable_counts_as_unset(empty: str, tmp_path: Path) -> None:
    """Taken as a path it is the current folder, and the config landed there."""
    here = tmp_path / "here"
    here.mkdir()
    home = tmp_path / "home"
    env = {
        "PATH": "", "PYTHONPATH": str(REPO / "src"), "HOME": str(home),
        "XDG_DATA_HOME": "", empty: "",
    }
    subprocess.run(
        [sys.executable, "-m", "bastion", "--init-config"], env=env, cwd=here, check=True,
        capture_output=True,
    )
    assert list(here.iterdir()) == []
    written = home / ".config" / "bastion" / "broker.yaml"
    assert written.is_file()
    where = subprocess.run(
        [sys.executable, "-c",
         "from bastion import config, paths; print(config._find_config(None), paths.data_dir())"],
        env=env, cwd=here, check=True, capture_output=True, text=True,
    ).stdout.split()
    if not Path("/etc/bastion/broker.yaml").exists():
        assert where[0] == str(written), "written and read in the same place"
    assert where[1] == str(home / ".local" / "share" / "bastion")
    assert list(here.iterdir()) == []


# ── keys the broker ignores ─────────────────────────────────────────────


def test_unknown_keys_are_found_at_every_depth() -> None:
    raw = yaml.safe_load("""
gpu: {max_temprature_c: 70, headroom_gb: 4}
schedular: {cooldown_seconds: 9}
scheduler: {swap_brake: {min_spacing: 3}}
models:
  "qwen3:14b": {vram_gb: 9, num_ctx: 8192}
""")
    found = dict(unknown_config_keys(raw))
    assert found == {
        "gpu.max_temprature_c": "gpu.max_temperature_c",
        "schedular": "scheduler",
        "scheduler.swap_brake.min_spacing": "scheduler.swap_brake.min_spacing_seconds",
        "models.qwen3:14b.num_ctx": "models.qwen3:14b.default_num_ctx",
    }


def test_a_key_like_nothing_known_gets_no_guess() -> None:
    assert unknown_config_keys({"zebra": 1}) == [("zebra", None)]


def test_free_form_names_are_not_keys() -> None:
    raw = {"models": {"anything:7b": {"vram_gb": 1.0}}, "server": None, "gpu": {}}
    assert unknown_config_keys(raw) == []


def test_loading_says_which_keys_do_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text("gpu:\n  max_temprature_c: 70\n")
    with caplog.at_level(logging.WARNING, logger="bastion.config"):
        config = load_config(path)
    assert config.gpu.max_temperature_c == BrokerConfig().gpu.max_temperature_c
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "gpu.max_temprature_c" in text
    assert "gpu.max_temperature_c" in text


def test_the_shipped_example_has_no_dead_keys() -> None:
    assert unknown_config_keys(yaml.safe_load(EXAMPLE.read_text())) == []


def test_validate_warns_about_dead_keys(tmp_path: Path) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text("gpu:\n  max_temprature_c: 70\n")
    result = check_config_keys(path)
    assert result is not None
    assert result.status == CheckStatus.WARN
    assert "gpu.max_temprature_c" in result.message
    path.write_text("gpu:\n  max_temperature_c: 70\n")
    assert check_config_keys(path) is None


# ── --validate predicts the start ───────────────────────────────────────


@pytest.mark.parametrize(
    ("host", "auth", "status"),
    [
        ("127.0.0.1", AuthConfig(), CheckStatus.PASS),
        ("0.0.0.0", AuthConfig(), CheckStatus.FAIL),
        ("0.0.0.0", AuthConfig(enabled=True, api_keys=["k"]), CheckStatus.PASS),
        ("0.0.0.0", AuthConfig(enabled=True), CheckStatus.FAIL),
    ],
)
def test_validate_predicts_the_refusal_to_start(
    host: str, auth: AuthConfig, status: CheckStatus,
) -> None:
    config = BrokerConfig(server=ServerConfig(host=host), auth=auth)
    result = check_start(config)
    assert result.status == status
    refused = public_bind_auth_error(auth, host) is not None
    assert (result.status == CheckStatus.FAIL) == refused, "must match what main() does"


def test_a_host_given_on_the_command_line_is_the_one_checked() -> None:
    assert check_start(BrokerConfig(), host="0.0.0.0").status == CheckStatus.FAIL


# ── who really listens on 11434 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_ollama_that_was_never_moved_is_named() -> None:
    """It used to read "likely nftables lockdown (normal)"."""
    with _listener(OLLAMA) as port:
        ollama = await check_ollama(port=_free_port(), proxy_port=port)
        taken = await check_port(port=port)
    for result in (ollama, taken):
        assert result.status == CheckStatus.FAIL
        assert "Ollama itself" in result.message
        assert "11435" in result.message
        assert "nftables" not in result.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "server"), [(BASTION, "uvicorn"), (BASTION_PROXY_ONLY, "uvicorn")],
    ids=["one port", "two ports"],
)
async def test_control_a_running_broker_is_recognised(
    answers: dict[str, tuple[int, str]], server: str,
) -> None:
    with _listener(answers, server) as port:
        ollama = await check_ollama(port=_free_port(), proxy_port=port)
        taken = await check_port(port=port)
    assert ollama.status == CheckStatus.WARN
    assert "via BASTION proxy" in ollama.message
    assert taken.status == CheckStatus.PASS
    assert "already running" in taken.message


@pytest.mark.asyncio
async def test_control_a_stranger_on_the_port_is_a_stranger() -> None:
    with _listener({"/": (200, "hello")}) as port:
        result = await check_port(port=port)
    assert result.status == CheckStatus.FAIL
    assert "another" in result.message


@pytest.mark.asyncio
async def test_validate_checks_the_ports_the_config_names(tmp_path: Path) -> None:
    """It always looked at 11434 and 11435, whatever the config said."""
    path = tmp_path / "broker.yaml"
    with _listener(OLLAMA) as port:
        listen = _free_port()
        path.write_text(f"ollama:\n  port: {port}\nserver:\n  port: {listen}\n")
        results = {r.name: r for r in await run_all_checks(config_path=path)}
    assert results["Ollama"].status == CheckStatus.PASS
    assert str(port) in results["Ollama"].message
    assert str(listen) in results["Port"].message
    assert results["Start"].status == CheckStatus.PASS


@pytest.mark.asyncio
async def test_validate_judges_what_the_command_line_asks_for(tmp_path: Path) -> None:
    path = tmp_path / "my.yaml"
    path.write_text("gpu:\n  max_temprature_c: 70\n")
    port = _free_port()
    results = {
        r.name: r
        for r in await run_all_checks(config_path=path, host="0.0.0.0", bastion_port=port)
    }
    assert results["Start"].status == CheckStatus.FAIL, "main() refuses this address"
    assert "max_temprature_c" in results["Config keys"].message
    results = {r.name: r for r in await run_all_checks(config_path=path, bastion_port=port)}
    assert str(port) in results["Start"].message


# ── bastion --version, and the lines that sent people the wrong way ─────


def test_the_command_has_a_version() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "bastion", "--version"], capture_output=True, text=True,
        env={"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin"}, check=True,
    ).stdout
    assert out.strip() == f"bastion {bastion.__version__}"


def test_the_help_names_the_real_default_host() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "bastion", "--help"], capture_output=True, text=True,
        env={"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin"}, check=True,
    ).stdout
    listen = re.sub(r"\s+", " ", out).split("--host")[-1][:120]
    assert "127.0.0.1" in listen
    assert "0.0.0.0" not in out


def test_files_the_first_run_docs_tell_you_to_copy_exist() -> None:
    text = (REPO / "docs" / "getting-started.md").read_text()
    for source in re.findall(r"cp (systemd/\S+)", text):
        assert (REPO / source).exists(), f"getting-started.md copies {source}, which is not there"


def test_the_example_points_at_files_that_are_published() -> None:
    header = EXAMPLE.read_text().split("ollama:")[0]
    assert "config/broker.yaml (all options documented)" not in header
    for path in re.findall(r"\bdocs/\S+\.md", header):
        assert (REPO / path).exists()
