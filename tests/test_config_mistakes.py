"""A mistake in broker.yaml gets a sentence that names it, not a Python traceback."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from bastion.config import load_config
from bastion.models import BrokerConfig
from tests.standins import LLAMA_8B, card, free_port, ollama, run

REPO = Path(__file__).resolve().parents[1]

# What someone wrote, and the words the answer needs: where it is, and what was expected.
MISTAKES = {
    "a unit in a number": ("gpu:\n  headroom_gb: 2GB\n", ["gpu.headroom_gb", "number", "2GB"]),
    "a tab": ("gpu:\n\theadroom_gb: 2\n", ["line 2", "tab"]),
    "a line out of step": ("gpu:\n  headroom_gb: 2\n total_vram_gb: 8\n", ["line 3", "indent"]),
    "two colons": ("gpu:\n  headroom_gb: 2: 3\n", ["line 2", "colon"]),
    "an open bracket": ("server: [unclosed\n", ["line 1"]),
    "a setting without a value": ("gpu:\n  headroom_gb:\n", ["gpu.headroom_gb", "no value"]),
    "a model without its size": (
        'models:\n  "llama3.1:8b":\n    tags: ["x"]\n', ["models.llama3.1:8b.vram_gb", "missing"],
    ),
    "a model with nothing": ('models:\n  "llama3.1:8b":\n', ["models.llama3.1:8b"]),
    "a word that is not one of the two": (
        "gpu:\n  hardware_gate_fail_mode: maybe\n", ["hardware_gate_fail_mode", "closed_on_swap"],
    ),
    "a number for a section": ("gpu: 8\n", ["`gpu`", "section"]),
    "a list": ("- gpu\n- server\n", ["no settings"]),
    "a sentence": ("just a sentence\n", ["no settings"]),
    "a date that does not exist": ("server: 2024-13-45\n", ["month"]),
}


@pytest.mark.parametrize("mistake", MISTAKES)
def test_the_command_names_the_mistake_and_the_file(mistake: str, tmp_path: Path) -> None:
    text, words = MISTAKES[mistake]
    config = tmp_path / "my.yaml"
    config.write_text(text)
    ended = run(tmp_path, "--config", str(config))
    assert ended.returncode == 1
    assert "Traceback" not in ended.stderr
    told = ended.stderr.strip().splitlines()[-1]
    for word in [str(config), "bastion --config", "--validate", *words]:
        assert word in told


def _validate(home: Path, config: Path) -> tuple[int, str]:
    """``--validate`` with this config. The ports are free ones, so no real server is asked."""
    ports = ["--port", str(free_port()), "--ollama-port", str(free_port())]
    ended = run(home, "--config", str(config), "--validate", *ports)
    return ended.returncode, ended.stdout


def test_a_config_that_does_not_load_says_nothing_about_the_card(tmp_path: Path) -> None:
    """The defaults that stand in for it know no card, and that is no fault of the card."""
    config = tmp_path / "my.yaml"
    config.write_text("gpu:\n  headroom_gb: 2GB\n")
    with ollama({"llama3.1:8b": LLAMA_8B}) as state:
        ports = ["--port", str(free_port()), "--ollama-port", str(state.port)]
        ended = run(
            tmp_path, "--config", str(config), "--validate", *ports,
            path=card(tmp_path, name="NVIDIA GeForce RTX 4090", total_mb=24564),
        )
    assert ended.returncode == 1
    for name in ("Limits", "Model sizes"):
        assert f"[WARN] {name}: not checked, because the config does not load" in ended.stdout
    assert "0.0 GB" not in ended.stdout and "Lower gpu.headroom_gb" not in ended.stdout


def test_a_file_that_is_not_text_and_a_folder_are_named_too(tmp_path: Path) -> None:
    config = tmp_path / "my.yaml"
    config.write_bytes(b"\xff\xfe\x00\x01")
    for given in (config, tmp_path):
        ended = run(tmp_path, "--config", str(given))
        assert ended.returncode == 1
        assert "Traceback" not in ended.stderr
        assert str(given) in ended.stderr


def test_a_key_or_token_is_never_quoted(tmp_path: Path) -> None:
    config = tmp_path / "my.yaml"
    config.write_text(
        "auth:\n  api_keys: KEYSECRET\n  management_token_sha256: 73570\na2a:\n  tokens: [73570]\n",
    )
    said = run(tmp_path, "--config", str(config)).stderr + _validate(tmp_path, config)[1]
    assert "auth.api_keys" in said and "a2a.tokens" in said
    assert "KEYSECRET" not in said and "73570" not in said


@pytest.mark.parametrize(
    "text",
    [
        "gpu:\n  # headroom_gb: 2\n",
        'models:\n  # "llama3.1:8b":\n  #   vram_gb: 5\n',
        "scheduler:\n  swap_brake:\n",
        "auth:\n  api_keys:\n",
        "gpu:\nmodels:\nauth:\n",
    ],
)
def test_a_section_with_every_line_commented_out_keeps_its_defaults(
    text: str, tmp_path: Path,
) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text(text)
    config, defaults = load_config(path), BrokerConfig()
    assert config.gpu.headroom_gb == defaults.gpu.headroom_gb
    assert config.models == {} and config.auth == defaults.auth
    assert config.scheduler == defaults.scheduler


def test_control_null_still_means_something_where_it_is_a_value(tmp_path: Path) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text("request_overrides:\n  default_num_ctx: null\n")
    assert load_config(path).request_overrides.default_num_ctx is None


# ── the same key twice: YAML keeps the last one and drops the other ─────


PASTED = 'models:\n  "llama3.1:8b":\n    vram_gb: 5.8\n    vram_gigabyte: 6\n'


@pytest.mark.parametrize("empty", ["models: {}\n", "models:\n", "models: []\n"])
@pytest.mark.parametrize("pasted_first", [True, False])
def test_an_empty_section_gives_way_to_the_one_with_something_in_it(
    empty: str, pasted_first: bool, tmp_path: Path,
) -> None:
    """An older config ends with ``models: {}``, and the models were pasted beside it."""
    config = tmp_path / "my.yaml"
    config.write_text(PASTED + empty if pasted_first else empty + PASTED)
    assert load_config(config).models["llama3.1:8b"].vram_gb == 5.8
    ports = ["--port", str(free_port()), "--ollama-port", str(free_port())]
    ended = run(tmp_path, "--config", str(config), "--validate", *ports)
    assert f"[PASS] Config: {config} valid" in ended.stdout
    assert "vram_gigabyte" in ended.stdout, "the section that counts is the one it looks at"
    lines, spare = ("1 and 5", 5) if pasted_first else ("1 and 2", 1)
    assert ended.stderr.count(f"`models` stands there twice, on lines {lines}") == 1
    assert f"Line {spare} is empty" in ended.stderr


def test_two_sections_with_something_in_both_are_refused(tmp_path: Path) -> None:
    config = tmp_path / "my.yaml"
    config.write_text(PASTED + PASTED)
    ended = run(tmp_path, "--config", str(config))
    assert ended.returncode == 1
    assert "`models` stands there twice, on lines 1 and 5" in ended.stderr
    code, report = _validate(tmp_path, config)
    assert code == 1
    assert "[FAIL] Config:" in report and "lines 1 and 5" in report


def test_a_written_null_is_a_value_and_does_not_give_way(tmp_path: Path) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text("request_overrides:\n  default_num_ctx: null\n  default_num_ctx: 8192\n")
    with pytest.raises(ValueError, match="Put both into one"):
        load_config(path)


@pytest.mark.parametrize("empty_first", [True, False])
@pytest.mark.parametrize(
    ("section", "setting", "full", "empty"),
    [
        ("server", "trusted_hosts", "[old-nas.local]", "[]"),
        ("server", "public_url", "http://old-nas.local", '""'),
        ("proxy", "passthrough_endpoints", "[/api/embed]", "[]"),
        ("request_overrides", "default_num_ctx", "8192", ""),
    ],
)
def test_only_a_section_makes_an_empty_one_give_way(
    section: str, setting: str, full: str, empty: str, empty_first: bool, tmp_path: Path,
) -> None:
    """``trusted_hosts: []`` is a value: it trusts no host. The file must not say both."""
    values = (empty, full) if empty_first else (full, empty)
    path = tmp_path / "broker.yaml"
    path.write_text(f"{section}:\n" + "".join(f"  {setting}: {value}\n" for value in values))
    with pytest.raises(ValueError, match=f"`{setting}` stands there twice, on lines 2 and 3"):
        load_config(path)


@pytest.mark.parametrize("both", [("[]", ""), ("", "[]"), ("[]", "[]")])
def test_of_two_empty_ones_a_written_value_counts(both: tuple[str, str], tmp_path: Path) -> None:
    """The default is a list of routes, and ``[]`` allows none of them."""
    path = tmp_path / "broker.yaml"
    path.write_text("proxy:\n" + "".join(f"  passthrough_endpoints: {one}\n" for one in both))
    assert BrokerConfig().proxy.passthrough_endpoints
    assert load_config(path).proxy.passthrough_endpoints == set()


def test_a_section_that_is_empty_twice_keeps_its_defaults(tmp_path: Path) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text("gpu:\nmodels: {}\ngpu:\nmodels:\n")
    config = load_config(path)
    assert (config.gpu.headroom_gb, config.models) == (BrokerConfig().gpu.headroom_gb, {})


def test_a_setting_given_twice_is_refused_at_every_depth(tmp_path: Path) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text("gpu:\n  max_temperature_c: 70\n  headroom_gb: 2\n  max_temperature_c: 90\n")
    with pytest.raises(ValueError, match="`max_temperature_c` stands there twice, on lines 2 a"):
        load_config(path)


def test_control_the_same_name_in_two_sections_is_no_repeat(tmp_path: Path) -> None:
    path = tmp_path / "broker.yaml"
    path.write_text(
        "defaults: &small {vram_gb: 1, tags: [a]}\n"
        "ollama: {port: 1234}\nserver: {port: 1235}\n"
        'models:\n  "a:1b": {<<: *small, vram_gb: 2}\n  "b:1b": {<<: *small}\n',
    )
    config = load_config(path)
    assert (config.ollama.port, config.server.port) == (1234, 1235)
    assert {name: info.vram_gb for name, info in config.models.items()} == {"a:1b": 2, "b:1b": 1}


def test_the_example_leaves_the_place_for_the_models_free() -> None:
    """Pasted anywhere at the top level, the printed section must count."""
    text = (REPO / "config" / "broker.example.yaml").read_text()
    assert "models" not in yaml.safe_load(text)
