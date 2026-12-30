"""The Docker example: the image finds its config, and nothing starts without a key.

These tests read the Dockerfile and the compose files; they need no Docker daemon.
What only a built image can show is in scripts/check_docker_image.py, which CI runs.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from bastion.auth import public_bind_auth_error
from bastion.config import load_config, unknown_config_keys
from tests.test_first_run import _docker_ignores

REPO = Path(__file__).resolve().parents[1]
FROM_CHECKOUT = REPO / "docker-compose.yml"
FROM_REGISTRY = REPO / "examples" / "docker-compose" / "docker-compose.yml"
COMPOSE_FILES = [
    pytest.param(FROM_CHECKOUT, id="checkout"),
    pytest.param(FROM_REGISTRY, id="published image"),
]
KEY = "a-key-made-up-for-this-test"


# ── the image ───────────────────────────────────────────────────────────


def _runtime_stage() -> list[str]:
    """The instructions of the Dockerfile's last stage, one per line."""
    joined = (REPO / "Dockerfile").read_text().replace("\\\n", " ")
    lines = [line.strip() for line in joined.split("\nFROM ")[-1].splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def _start_arguments() -> list[str]:
    """What the image passes to `bastion` when the user names nothing else."""
    (command,) = [line for line in _runtime_stage() if line.startswith("CMD ")]
    arguments = json.loads(command.removeprefix("CMD "))
    assert all(isinstance(word, str) for word in arguments)
    return list(arguments)


def _after(flag: str) -> str:
    arguments = _start_arguments()
    return arguments[arguments.index(flag) + 1]


def _image_config() -> Path:
    """The file of this repository that the image holds where its start command looks."""
    wanted = _after("--config")
    sources = []
    for line in _runtime_stage():
        words = line.split()
        if words[0] == "COPY" and not any(word.startswith("--from=") for word in words):
            *copied, target = [word for word in words[1:] if not word.startswith("--")]
            sources += copied if target == wanted else []
    assert len(sources) == 1, f"nothing in the Dockerfile puts a file at {wanted}"
    return REPO / sources[0]


def test_the_image_holds_the_config_its_start_command_names() -> None:
    config = _image_config()
    assert config.is_file()
    name = str(config.relative_to(REPO))
    assert not _docker_ignores((REPO / ".dockerignore").read_text().split(), name)
    assert unknown_config_keys(yaml.safe_load(config.read_text())) == []


def test_the_image_config_is_where_the_broker_looks_by_itself() -> None:
    """`docker run IMAGE --validate` replaces the start command, `--config` included."""
    from bastion.config import _build_config_search_paths

    if sys.platform != "linux":
        pytest.skip("/etc/bastion is only searched on Linux, which the image is")
    assert Path(_after("--config")) in _build_config_search_paths()


def test_the_container_can_be_reached_from_outside_it() -> None:
    # Both: the start command, for a mounted config that says 127.0.0.1, and the config,
    # which `--validate` and the Host header check go by.
    assert _after("--host") == "0.0.0.0"
    assert load_config(_image_config()).server.host == "0.0.0.0"


def _start(**variables: str) -> subprocess.CompletedProcess[str]:
    """Run the image's start command on the config it holds. Only for starts that fail."""
    arguments = [
        str(_image_config()) if word == _after("--config") else word
        for word in _start_arguments()
    ]
    environment = {
        "PATH": "",  # no nvidia-smi: the real card is none of this test's business
        "PYTHONPATH": str(REPO / "src"),
        "BASTION_CONFIG_DIR": os.environ["BASTION_CONFIG_DIR"],
        "BASTION_DATA_DIR": os.environ["BASTION_DATA_DIR"],
        **variables,
    }
    return subprocess.run(
        [sys.executable, "-m", "bastion", *arguments],
        env=environment, capture_output=True, text=True, timeout=60, check=False,
    )


@pytest.mark.parametrize("key", [None, "", " , "], ids=["unset", "empty", "blank"])
def test_the_image_does_not_start_without_a_key(key: str | None) -> None:
    stopped = _start(**({} if key is None else {"BASTION_API_KEYS": key}))
    assert stopped.returncode == 1
    last = stopped.stderr.strip().splitlines()[-1]
    assert "Refusing to start" in last
    assert "BASTION_API_KEYS" in last, "say what to set; nobody edits a file inside an image"


def test_a_key_in_the_environment_is_all_the_image_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASTION_API_KEYS", KEY)
    config = load_config(_image_config())
    assert public_bind_auth_error(config.auth, _after("--host")) is None
    assert config.auth.api_keys == [KEY]


def test_no_key_is_in_the_image_config() -> None:
    raw = yaml.safe_load(_image_config().read_text())
    assert raw["auth"] == {"enabled": True}
    assert "a2a" not in raw


# ── the compose files ───────────────────────────────────────────────────


def _services(path: Path) -> dict[str, Any]:
    services = yaml.safe_load(path.read_text())["services"]
    assert set(services) == {"ollama", "bastion"}
    return dict(services)


@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_compose_insists_on_a_key_and_brings_none(path: Path) -> None:
    environment = _services(path)["bastion"]["environment"]
    assert environment["BASTION_AUTH_ENABLED"] == "true"
    asked = re.fullmatch(r"\$\{BASTION_API_KEYS:\?(.+)\}", environment["BASTION_API_KEYS"])
    assert asked, "`:?` stops for an unset key and for an empty one"
    assert "BASTION_API_KEYS" in asked[1]


@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_every_variable_in_the_example_is_one_the_broker_reads(path: Path) -> None:
    read = set(re.findall(r'"(BASTION_[A-Z_]+)"', (REPO / "src/bastion/config.py").read_text()))
    assert set(_services(path)["bastion"]["environment"]) <= read


@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_ollama_has_no_door_of_its_own(path: Path) -> None:
    """Ollama asks for no key, so a port of its own would go around BASTION's."""
    services = _services(path)
    assert "ports" not in services["ollama"]
    assert services["bastion"]["environment"]["BASTION_OLLAMA_HOST"] == "ollama"


@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_bastion_asks_ollama_on_the_port_its_container_has(path: Path) -> None:
    """BASTION's own default is 11435, for a host where Ollama had to make room."""
    services = _services(path)
    assert "environment" not in services["ollama"], "OLLAMA_HOST could move the port"
    assert services["bastion"]["environment"]["BASTION_OLLAMA_PORT"] == "11434"


@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_the_data_volume_is_where_the_broker_writes(
    path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anywhere else, the audit log is lost with the container and nothing says so."""
    from bastion.paths import _xdg_data_home

    (home,) = [line.split()[1] for line in _runtime_stage() if line.startswith("WORKDIR ")]
    monkeypatch.setenv("HOME", home)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    written = str(_xdg_data_home() / "bastion")

    volumes = dict(entry.split(":", 1) for entry in _services(path)["bastion"]["volumes"])
    assert volumes["bastion_data"] == written

    # A new volume takes its owner from the folder in the image.
    build = " ".join(_runtime_stage())
    assert f"mkdir -p {written} " in build
    owned = re.search(r"chown -R bastion:bastion (\S+)", build)
    assert owned and Path(written).is_relative_to(owned[1])


@pytest.mark.parametrize("service", ["ollama", "bastion"])
@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_both_containers_get_the_card(path: Path, service: str) -> None:
    """Ollama computes on it. BASTION reads its heat, power and memory."""
    devices = _services(path)[service]["deploy"]["resources"]["reservations"]["devices"]
    assert [d for d in devices if d["driver"] == "nvidia" and "gpu" in d["capabilities"]]


def test_the_two_files_differ_only_in_where_bastion_comes_from() -> None:
    """One builds the checkout, one works alone in a folder. The rest must not drift."""
    checkout, registry = (yaml.safe_load(p.read_text()) for p in (FROM_CHECKOUT, FROM_REGISTRY))
    assert checkout["services"]["bastion"].pop("build") == "."
    image = registry["services"]["bastion"].pop("image")
    assert checkout == registry

    import tomllib

    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    repository = project["urls"]["Repository"].removeprefix("https://github.com/")
    assert image == f"ghcr.io/{repository}:latest", "where the release workflow pushes it"


def _compose(path: Path, **variables: str) -> subprocess.CompletedProcess[str]:
    docker = shutil.which("docker")
    environment = {k: v for k, v in os.environ.items() if not k.startswith("BASTION_")}
    works = docker is not None and subprocess.run(
        [docker, "compose", "version"], env=environment, capture_output=True, check=False,
    ).returncode == 0
    if docker is None or not works:
        pytest.skip("needs the `docker compose` command (no daemon)")
    # The empty --env-file keeps a real .env beside the file out of this.
    return subprocess.run(
        [docker, "compose", "--env-file", os.devnull, "-f", str(path), "config"],
        env={**environment, **variables}, capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize("path", COMPOSE_FILES)
@pytest.mark.parametrize("variables", [{}, {"BASTION_API_KEYS": ""}], ids=["unset", "empty"])
def test_compose_stops_with_one_sentence_that_says_what_to_set(
    path: Path, variables: dict[str, str],
) -> None:
    stopped = _compose(path, **variables)
    assert stopped.returncode != 0
    assert len(stopped.stderr.strip().splitlines()) == 1
    assert "Set BASTION_API_KEYS to a key of your own" in stopped.stderr


@pytest.mark.parametrize("path", COMPOSE_FILES)
def test_compose_takes_the_file_once_a_key_is_set(path: Path) -> None:
    accepted = _compose(path, BASTION_API_KEYS=KEY)
    assert accepted.returncode == 0, accepted.stderr
    environment = yaml.safe_load(accepted.stdout)["services"]["bastion"]["environment"]
    assert environment["BASTION_API_KEYS"] == KEY


# ── the pages that go with it ───────────────────────────────────────────

PAGES = [
    REPO / "docs" / "getting-started.md",
    REPO / "docs" / "deployment.md",
    REPO / "examples" / "docker-compose" / "README.md",
]


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_the_page_makes_a_new_key_and_shows_none(page: Path) -> None:
    given = re.findall(r"BASTION_API_KEYS=(\S*)", page.read_text())
    assert given, f"{page.name} never says how to set the key"
    for value in given:
        # Either a command that makes a key, or the line that reads it back.
        assert value.startswith(("$(", "//")), f"{page.name} shows a key: {value}"


def test_getting_started_has_a_docker_section() -> None:
    text = (REPO / "docs" / "getting-started.md").read_text()
    section = text.split("\n## Run It in Docker Instead\n", 1)[1].split("\n## ", 1)[0]
    assert "docker compose up" in section
    assert "docs/" not in section, "links on this page start in docs/ already"
