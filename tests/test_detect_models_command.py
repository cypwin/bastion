"""``bastion --detect-models``: what it prints can be pasted without losing anything.

The command runs in its own process against a stand-in Ollama on a real socket, and the
printed section goes into the config of a real broker.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from tests.standins import LLAMA_8B, NOMIC, QWEN_8B, ask, broker, card, free_port, ollama, run

REPO = Path(__file__).resolve().parents[1]
SMALL_CHAT = 522_653_767  # qwen3:0.6b, 0.5 GB
TINY = 45_960_996  # all-minilm, 46 MB: 0.0 GB when rounded

MODELS = {
    "llama3.1:8b": LLAMA_8B, "qwen3:0.6b": SMALL_CHAT, "nomic-embed-text:latest": NOMIC,
    "all-minilm:latest": TINY, "my-vectors:latest": NOMIC,
    "gpt-oss:120b-cloud": {
        "size": 384, "remote_host": "https://ollama.com:443", "remote_model": "gpt-oss:120b",
    },
}
ABLE = {
    "llama3.1:8b": {"capabilities": ["completion", "tools"]},
    "qwen3:0.6b": {"capabilities": ["completion", "thinking"]},
    "nomic-embed-text:latest": {"capabilities": ["embedding"]},
    "my-vectors:latest": {"capabilities": ["embedding"]},
}


def _write_config(home: Path, ollama_port: int, port: int, more: str = "") -> Path:
    path = home / "config" / "broker.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"ollama:\n  port: {ollama_port}\nserver:\n  port: {port}\n"
        f"scheduler:\n  swap_brake:\n    enabled: false\n{more}",
    )
    return path


def test_the_printed_section_describes_each_model(tmp_path: Path) -> None:
    with ollama(MODELS) as state:
        state.show = ABLE
        _write_config(tmp_path, state.port, free_port())
        ended = run(tmp_path, "--detect-models")
    assert ended.returncode == 0
    models = yaml.safe_load(ended.stdout)["models"]
    chat, embedder = models["qwen3:0.6b"], models["nomic-embed-text:latest"]
    assert chat == {"vram_gb": 0.7, "default_num_ctx": 4096, "tags": ["general"]}
    assert embedder == {"vram_gb": 0.4, "tags": ["embedding"]}
    assert models["my-vectors:latest"]["tags"] == ["embedding"], "Ollama says so, the name does not"
    assert models["all-minilm:latest"]["tags"] == ["embedding"], "an old Ollama says nothing"
    assert models["all-minilm:latest"]["vram_gb"] == 0.1, "0.0 would book nothing"
    assert "gpt-oss:120b-cloud" not in models
    assert "cloud: gpt-oss:120b-cloud" in ended.stdout
    assert "`always_allowed: true`" in ended.stdout


@pytest.mark.parametrize(
    ("total_mb", "gpu"),
    [(8188, "  headroom_gb: 2\n  hardware_margin_gb: 1\n"), (12282, "  headroom_gb: 6\n")],
    ids=["8 GB, as advised", "12 GB, as generated"],
)
def test_a_pasted_embedding_model_makes_room_for_the_chat_model(
    tmp_path: Path, total_mb: int, gpu: str,
) -> None:
    """Either fits, but not both at once. One has to go, as it does without the paste."""
    port = free_port()
    with ollama(MODELS) as state:
        state.show, state.keeps_models_loaded = ABLE, True
        config = _write_config(
            tmp_path, state.port, port,
            # Without the 0 it could go by what Ollama held a second ago.
            "  residency_cache_ttl_seconds: 0\n"
            f"gpu:\n{gpu}proxy:\n  queue_timeout_seconds: 10\n",
        )
        screen = card(tmp_path, total_mb=total_mb)
        printed = run(tmp_path, "--detect-models", path=screen).stdout
        config.write_text(config.read_text() + printed)
        with broker(tmp_path, port, path=screen):
            for path, body in (
                ("/api/embed", {"model": "nomic-embed-text", "input": "a text"}),
                ("/api/chat", {"model": "llama3.1:8b", "messages": [], "stream": False}),
            ):
                status, answer = ask(port, path, body)
                assert status == 200, answer


def test_pasting_changes_nothing_about_context_and_booking(tmp_path: Path) -> None:
    """The same requests, with and without the paste, reach Ollama alike."""
    seen, booked = [], []
    asked = [
        ("/api/chat", {"model": "qwen3:0.6b", "messages": [{"role": "user", "content": "hi"}]}),
        ("/api/embed", {"model": "nomic-embed-text", "input": "a long text"}),
        ("/api/generate", {"model": "llama3.1:8b", "prompt": "hi"}),
    ]
    with ollama(MODELS) as state:
        state.show = ABLE
        for paste in (False, True):
            home = tmp_path / str(paste)
            port = free_port()
            config = _write_config(home, state.port, port)
            screen = card(home, total_mb=24564, used_mb=600)
            if paste:
                printed = run(home, "--detect-models", path=screen).stdout
                config.write_text(config.read_text() + printed)
            state.received.clear()
            with broker(home, port, path=screen):
                for path, body in asked:
                    assert ask(port, path, {**body, "stream": False})[0] == 200
            seen.append([state.sent_to(path)[-1]["options"]["num_ctx"] for path, _ in asked])
            log = (home / "broker.log").read_text()
            line = next(x for x in log.splitlines() if "VRAM reserved" in x and "llama3.1" in x)
            booked.append(int(line.split("bytes=")[1].split("MB")[0]))
    assert seen[0] == seen[1] == [4096, 4096, 4096]
    assert 0 <= booked[1] - booked[0] < 103, "rounded up by less than 0.1 GB, never down"


def test_the_context_the_config_sets_for_every_model_survives_the_paste(tmp_path: Path) -> None:
    with ollama({"llama3.1:8b": LLAMA_8B}) as state:
        _write_config(
            tmp_path, state.port, free_port(), "request_overrides:\n  default_num_ctx: 8192\n",
        )
        printed = run(tmp_path, "--detect-models").stdout
    assert yaml.safe_load(printed)["models"]["llama3.1:8b"]["default_num_ctx"] == 8192


def test_it_asks_the_ollama_that_the_config_names(tmp_path: Path) -> None:
    with ollama({"only-here:8b": QWEN_8B}) as state:
        elsewhere = _write_config(tmp_path / "a", state.port, free_port())
        for arguments, more in (
            (["--config", str(elsewhere)], {}),
            ([], {"BASTION_OLLAMA_PORT": str(state.port)}),
            (["--ollama-port", str(state.port)], {}),
        ):
            ended = run(tmp_path, "--detect-models", *arguments, **more)
            assert ended.returncode == 0
            assert "only-here:8b" in ended.stdout


def test_an_ollama_that_does_not_answer_is_not_an_ollama_without_models(tmp_path: Path) -> None:
    nobody = free_port()
    _write_config(tmp_path, nobody, free_port())
    ended = run(tmp_path, "--detect-models")
    assert ended.returncode == 1
    assert f"does not answer at 127.0.0.1:{nobody}" in ended.stderr
    assert "ollama.port" in ended.stderr
    assert "ollama pull" not in ended.stdout + ended.stderr


def test_an_ollama_without_models_is_told_how_to_get_one(tmp_path: Path) -> None:
    with ollama() as state:
        _write_config(tmp_path, state.port, free_port())
        ended = run(tmp_path, "--detect-models")
    assert ended.returncode == 0
    assert "No Ollama models found" in ended.stdout
    assert f"OLLAMA_HOST=127.0.0.1:{state.port}" in ended.stdout


def test_a_list_from_the_ollama_command_says_where_it_comes_from(tmp_path: Path) -> None:
    """Ollama was not moved yet: the command finds it on its old port."""
    programs = tmp_path / "programs"
    programs.mkdir()
    shutil.copy(card(tmp_path) / "nvidia-smi", programs / "nvidia-smi")
    (programs / "ollama").write_text(
        "#!/bin/sh\necho 'NAME ID SIZE MODIFIED'\necho 'llama3.1:8b abc 4.9 GB 2 days ago'\n"
        "echo 'all-minilm:latest def 45 MB 2 days ago'\n",
    )
    (programs / "ollama").chmod(0o755)
    nobody = free_port()
    _write_config(tmp_path, nobody, free_port())
    ended = run(tmp_path, "--detect-models", path=programs)
    assert ended.returncode == 0
    assert f"does not answer at 127.0.0.1:{nobody}" in ended.stdout
    models = yaml.safe_load(ended.stdout)["models"]
    sizes = {name: about["vram_gb"] for name, about in models.items()}
    # What it prints for the same two when Ollama itself gives the sizes in bytes.
    assert sizes == {"llama3.1:8b": 5.8, "all-minilm:latest": 0.1}


def test_a_broken_config_is_named_here_too(tmp_path: Path) -> None:
    config = tmp_path / "my.yaml"
    config.write_text("gpu:\n  headroom_gb: 2GB\n")
    ended = run(tmp_path, "--config", str(config), "--detect-models")
    assert ended.returncode == 1
    assert "gpu.headroom_gb" in ended.stderr and "Traceback" not in ended.stderr
