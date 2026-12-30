"""The log names the context size that BASTION chose for a program that named none.

Ollama cuts a longer prompt without an error, so the program only forgets things. Whoever
looks for the reason has the broker's log, and should find the size and the setting there.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.live_broker import (
    LiveBroker,
    ask,
    free_port,
    made_up_card,
    running,
    stand_in_ollama,
)

PLAIN, RAISED, OWN = "plain:1b", "raised:1b", "own:1b"
CONFIG = f"""
gpu: {{total_vram_gb: 24}}
scheduler: {{cooldown_seconds: 0.1, swap_brake: {{min_spacing_seconds: 0.1, bucket_capacity: 9}}}}
models: {{"{RAISED}": {{vram_gb: 1.0, default_num_ctx: 32768}}}}
"""


@pytest.fixture
def live(tmp_path: Path) -> Iterator[LiveBroker]:
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "broker.yaml"
    config.write_text(CONFIG)
    port = free_port()
    with stand_in_ollama({PLAIN: 1.0, RAISED: 1.0, OWN: 1.0}) as ollama:
        command = [sys.executable, "-m", "bastion", "--config", str(config),
                   "--port", str(port), "--ollama-port", str(ollama.port)]
        with running(command, port=port, home=home,
                     card=made_up_card(tmp_path / "card")) as broker:
            yield broker


def _said(live: LiveBroker, model: str) -> list[str]:
    return [line for line in live.log.read_text().splitlines()
            if model in line and "default_num_ctx" in line]


def test_the_size_is_said_once_for_each_model_that_was_given_one(live: LiveBroker) -> None:
    for model, options in ((PLAIN, {}), (PLAIN, {}), (RAISED, {}), (OWN, {"num_ctx": 8192})):
        assert ask(f"{live.url}/api/generate", {
            "model": model, "prompt": "Hello", "stream": False, "options": options,
        })[0] == 200

    [line] = _said(live, PLAIN)
    assert "4096" in line
    [line] = _said(live, RAISED)
    assert "32768" in line
    assert _said(live, OWN) == [], "this program chose for itself"
