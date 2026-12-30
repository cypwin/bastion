"""Many clients at once, some of whom leave, an Ollama that goes and comes back, a restart.

Each guarantee has tests of its own. Here all of them have to hold at the same time: at the
end nothing runs, nothing is booked, and everybody who stayed has an answer.
"""

from __future__ import annotations

import json
import random
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.live_run_b import BrokerProcess, wait_until

MODELS = ("a:1b", "b:1b", "c:1b")  # two of them fit side by side
CLIENTS = 20


class _Client(threading.Thread):
    """One request, either left alone after a moment or waited for."""

    def __init__(self, broker: BrokerProcess, number: int, wave: str, dice: random.Random) -> None:
        super().__init__(daemon=True)
        self.broker = broker
        self.name = f"{wave}-{number}"
        self.leaves_after = dice.uniform(0.0, 1.5) if number % 3 == 0 else None
        self.starts_after = dice.uniform(0.0, 0.6)
        self.body = broker.generate(
            MODELS[number % 3], self.name, stream=dice.random() < 0.5,
            take_s=dice.uniform(0.05, 0.5), chunks=5,
        )
        self.path = "/v1/completions" if number % 5 == 0 else "/api/generate"
        self.sent = threading.Event()
        self.status = 0
        self.answer: Any = None

    def run(self) -> None:
        time.sleep(self.starts_after)
        if self.leaves_after is not None:
            sock = self.broker.open(self.path, self.body)
            self.sent.set()
            time.sleep(self.leaves_after)
            sock.close()
            return
        self.sent.set()
        self.status, self.answer = self.broker.post(self.path, self.body, timeout=40)

    def said(self) -> str:
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


def _let_the_card_follow(broker: BrokerProcess) -> None:
    """From now on its nvidia-smi counts what the stand-in Ollama has loaded."""
    folder = broker.log_path.parent / "empty"

    def show() -> None:
        used = 1.0 + broker.ollama.vram_gb * len(broker.ollama.resident)
        line = (
            f"40, {used * 1024:.0f}, {(24 - used) * 1024:.0f}, 24576, 50,"
            " 0, 0, 300, 300, 400, 30, 40, 4, 4, 16, 16, 450"
        )
        (folder / "new").write_text(line + "\n")
        (folder / "new").replace(folder / "card")

    def follow() -> None:
        while broker.process.poll() is None:
            show()
            time.sleep(0.02)

    show()
    script = folder / "nvidia-smi"
    text = script.read_text()
    old = text[text.index('    echo "40,'):text.index(";;\nesac")]
    # Beside it and then in its place: the broker may be running the old one just now, and
    # a file that runs can't be written.
    new = folder / "nvidia-smi.new"
    new.write_text(text.replace(old, f'    read -r l < "{folder / "card"}"; echo "$l" '))
    new.chmod(0o755)
    new.replace(script)
    threading.Thread(target=follow, daemon=True).start()


def _wave(broker: BrokerProcess, name: str, dice: random.Random) -> list[_Client]:
    clients = [_Client(broker, number, name, dice) for number in range(CLIENTS)]
    for client in clients:
        client.start()
    return clients


def _everybody_who_stayed_has_an_answer(clients: list[_Client]) -> list[int]:
    for client in clients:
        client.join(30)
        assert not client.is_alive(), f"{client.name} still waits"
        if client.leaves_after is not None:
            continue
        said = client.said()
        # The stand-in answers 500 by itself when it is killed, and that is passed on.
        assert client.status in (200, 500, 502, 503), (client.name, client.status, said)
        if client.status != 500:
            ends = ('"done": true', "answer to", "[DONE]", '"error"')
            assert any(end in said for end in ends), (client.name, client.status, said)
    return [client.status for client in clients if client.leaves_after is None]


def _nothing_is_left(broker: BrokerProcess) -> None:
    wait_until(lambda: not broker.inflight(), 10, "the last slot to come back")
    assert broker.get("/broker/queue")["total"] == 0
    ledger = broker.get("/broker/vram")
    assert (ledger["reserved_bytes"], ledger["active_reservations"]) == (0, 0)
    assert not any(broker.ollama.busy.values()), broker.ollama.busy
    # What is booked is what Ollama has loaded. When that goes, so does the booking.
    broker.ollama.resident.clear()
    wait_until(
        lambda: not broker.get("/broker/vram")["model_allocations"], 10, "the bookings to go",
    )


@pytest.mark.parametrize("seed", [4])
def test_nobody_is_forgotten_and_nothing_is_left_behind(tmp_path: Path, seed: int) -> None:
    dice = random.Random(seed)
    broker = BrokerProcess(
        tmp_path / "broker", models={name: {"vram_gb": 8.0} for name in MODELS},
        card_answers_after=0.0,
    )
    broker.ollama.vram_gb = 8.0
    broker.ollama.load_s = 0.1
    _let_the_card_follow(broker)
    try:
        first = _wave(broker, "first", dice)
        time.sleep(1.5)
        broker.ollama_goes()
        time.sleep(1.5)
        broker.ollama_comes_back()
        first_answers = _everybody_who_stayed_has_an_answer(first)
        _nothing_is_left(broker)

        runs = broker.later("/api/generate", broker.generate("a:1b", "runs", take_s=2.5))
        wait_until(lambda: "runs" in broker.ollama.names("start"))
        second = _wave(broker, "second", dice)
        for client in second:
            assert client.sent.wait(5)
        time.sleep(0.3)
        booted = broker.get("/broker/version")["boot_time_unix"]
        assert broker.post("/broker/control/restart")[0] == 202
        second_answers = _everybody_who_stayed_has_an_answer(second)
        wait_until(
            lambda: broker.is_up() and broker.get("/broker/version")["boot_time_unix"] > booted,
            15, "the broker to come back",
        )
        _nothing_is_left(broker)
        for model in MODELS:
            assert broker.post("/api/generate", broker.generate(model, "after"))[0] == 200

        assert 200 in first_answers
        assert runs.result()[0] == 200, "what runs may finish"
        assert 503 in second_answers, "and what waits is told at once"
        assert broker.ollama.names("unload while busy") == []
        ran = broker.ollama.names("start")
        over = broker.ollama.names("end") + broker.ollama.names("dropped")
        assert sorted(ran) == sorted(over)
        assert "Traceback" not in broker.log
    finally:
        broker.close()
