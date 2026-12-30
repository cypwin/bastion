"""What a scrape reads about the queue and the card's memory while models come and go.

A gauge that nobody sets reads 0 or is missing, and an alert built on it never fires.
Only a running broker shows that, so these start one, with a stand-in for Ollama.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.live_broker import (
    GIB,
    LiveBroker,
    StandInOllama,
    ask,
    free_port,
    made_up_card,
    running,
    stand_in_ollama,
)

pytest.importorskip("prometheus_client")

FIRST, SECOND = "first:1b", "second:2b"

# The second model has to wait for the pause between two loads, long enough to be seen.
CONFIG = """
gpu: {total_vram_gb: 24}
scheduler: {cooldown_seconds: 0.1, swap_brake: {min_spacing_seconds: 3}}
observability: {snapshot_interval_s: 0.25}
a2a: {enabled: true}
"""


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    with stand_in_ollama({FIRST: 1.0, SECOND: 2.0}) as server:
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
        yield broker


def _gauge(live: LiveBroker, series: str) -> float | None:
    text = ask(f"{live.url}/broker/metrics")[1]
    found = re.search(rf"^{re.escape(series)} (\S+)$", text, re.M)
    return float(found[1]) if found else None


def _soon(read: Callable[[], float | None], wanted: float) -> float | None:
    """Read until it says *wanted*, for ten seconds at most; the last value."""
    deadline = time.monotonic() + 10
    while (value := read()) != wanted and time.monotonic() < deadline:
        time.sleep(0.1)
    return value


def _generate(live: LiveBroker, model: str, **fields: object) -> int:
    return ask(f"{live.url}/api/generate",
               {"model": model, "prompt": "Hello", "stream": False, **fields})[0]


def test_the_memory_gauges_follow_what_is_loaded(live: LiveBroker) -> None:
    def used() -> float | None:
        return _gauge(live, "bastion_vram_used_bytes")

    def used_mb() -> float | None:
        return _gauge(live, 'bastion_vram_used_mb{gpu_index="0"}')

    assert _generate(live, FIRST) == 200
    assert _soon(used, GIB) == GIB
    assert _soon(used_mb, 1024) == 1024

    assert ask(f"{live.url}/broker/unload", {"model": FIRST})[0] == 200
    assert _soon(used, 0) == 0
    assert _soon(used_mb, 0) == 0, "nothing is loaded, and no new load came to say so"


def _kept(live: LiveBroker) -> float | None:
    return _gauge(live, 'bastion_pinned_vram_gb{gpu_index="0"}')


def test_the_gauge_for_kept_models_follows_them(live: LiveBroker, ollama: StandInOllama) -> None:
    assert _generate(live, FIRST, keep_alive=-1) == 200
    assert _soon(lambda: _kept(live), 1) == 1, "it is loaded and kept, and nothing waits"

    ollama.loaded.clear()
    assert _soon(lambda: _kept(live), 0) == 0, "it is gone, and no new request came to say so"


def test_a_kept_model_that_runs_from_ram_holds_nothing_on_the_card(
    live: LiveBroker, ollama: StandInOllama,
) -> None:
    """What the kept models hold is a part of what all hold, so it can't be more."""
    ollama.in_ram.add(FIRST)
    assert _generate(live, FIRST, keep_alive=-1) == 200
    assert _generate(live, SECOND, keep_alive=-1) == 200
    assert _soon(lambda: _gauge(live, "bastion_vram_used_bytes"), 2 * GIB) == 2 * GIB
    assert _soon(lambda: _kept(live), 2) == 2
    status = json.loads(ask(f"{live.url}/broker/status")[1])
    assert status["pinned_models"] == [FIRST, SECOND]
    assert status["pinned_vram_gb"] == 2


def test_the_gauge_for_kept_models_says_the_same_while_a_request_waits(live: LiveBroker) -> None:
    """The size BASTION books is a guess before the load. The gauge is about what is loaded."""
    assert _generate(live, FIRST, keep_alive=-1) == 200
    assert _soon(lambda: _kept(live), 1) == 1
    client = threading.Thread(target=_generate, args=(live, SECOND))
    client.start()
    seen = set()
    while client.is_alive():
        seen.add(_kept(live))
        time.sleep(0.05)
    assert seen == {1}


def test_the_memory_gauges_keep_their_figure_while_ollama_is_away(
    live: LiveBroker, ollama: StandInOllama,
) -> None:
    """A 0 would say that the card is empty, and nobody knows that then."""
    def used() -> float | None:
        return _gauge(live, "bastion_vram_used_bytes")

    assert _generate(live, FIRST, keep_alive=-1) == 200
    assert _soon(used, GIB) == GIB
    ollama.shutdown()
    ollama.server_close()
    time.sleep(2)  # the list of loaded models is asked for again every second
    assert '"vram_state":"unknown"' in ask(f"{live.url}/broker/status")[1]
    assert (used(), _kept(live)) == (GIB, 1)


def test_the_queue_gauge_counts_who_waits_and_goes_back_to_zero(live: LiveBroker) -> None:
    def waiting() -> float | None:
        return _gauge(live, 'bastion_queue_depth{model="second:2b"}')

    assert _generate(live, FIRST) == 200
    answers: list[int] = []
    client = threading.Thread(target=lambda: answers.append(_generate(live, SECOND)))
    client.start()
    try:
        assert _soon(waiting, 1) == 1
    finally:
        client.join(20)
    assert answers == [200]
    assert _soon(waiting, 0) == 0


def test_the_running_gauge_goes_back_to_zero(live: LiveBroker) -> None:
    def running_now() -> float | None:
        return _gauge(live, "bastion_concurrent_requests_active")

    # The second one finds the model loaded, so it is counted the moment it starts.
    assert [_generate(live, FIRST), _generate(live, FIRST)] == [200, 200]
    assert _soon(running_now, 0) == 0, "both are over, and no other one came"


def test_the_agent_task_gauge_follows_the_tasks(live: LiveBroker) -> None:
    def tasks(state: str) -> float | None:
        return _gauge(live, f'bastion_a2a_tasks_active{{state="{state}"}}')

    assert _generate(live, FIRST) == 200
    status, _ = ask(f"{live.url}/a2a/tasks", {
        "skill_id": "infer", "params": {"model": SECOND, "prompt": "Hello"},
    })
    assert status == 201
    assert _soon(lambda: tasks("working"), 1) == 1, "it waits for the pause between two loads"
    assert _soon(lambda: tasks("working"), 0) == 0
    assert tasks("submitted") == 0
