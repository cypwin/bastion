"""Two models that don't fit on the card together are never both loaded there.

What BASTION has booked is compared with Ollama's list of loaded models, and that list is
kept for a while. One from before a load doesn't name the new model, and its booking then
looks like a leftover. So these run a real broker, with a stand-in for Ollama.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.live_broker import (
    LiveBroker,
    StandInOllama,
    ask,
    free_port,
    made_up_card,
    running,
    stand_in_ollama,
)

FIRST, SECOND = "first:9b", "second:9b"

# Room for one of them. The list is kept for a minute and not for a second, so that the
# second model always comes while the list from before the first load would still count.
CONFIG = """
gpu: {total_vram_gb: 24, headroom_gb: 6}
scheduler:
  cooldown_seconds: 0.1
  residency_cache_ttl_seconds: 60
  swap_brake: {min_spacing_seconds: 0.1}
"""


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    with stand_in_ollama({FIRST: 9.0, SECOND: 9.0}) as server:
        yield server


@pytest.fixture
def live(tmp_path: Path, ollama: StandInOllama) -> Iterator[LiveBroker]:
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "broker.yaml"
    config.write_text(CONFIG)
    port = free_port()
    command = [sys.executable, "-m", "bastion", "--config", str(config),
               "--port", str(port), "--ollama-port", str(ollama.port)]
    with running(command, port=port, home=home, card=made_up_card(tmp_path / "card")) as broker:
        time.sleep(0.5)  # the pause between two loads, which a start begins too
        yield broker


@pytest.mark.parametrize("first_load", ["/broker/preload", "/api/generate"])
def test_a_model_just_loaded_keeps_its_booking(
    live: LiveBroker, ollama: StandInOllama, first_load: str,
) -> None:
    def load(route: str, model: str) -> tuple[int, str]:
        return ask(f"{live.url}{route}", {"model": model, "prompt": "Hello", "stream": False})

    status, answer = load(first_load, FIRST)
    assert status == 200, answer
    time.sleep(0.5)  # a few rounds of the scheduler, each of which compares
    status, answer = load("/api/generate", SECOND)
    assert status == 200, answer
    assert ollama.loaded == {SECOND}, live.last_words()
