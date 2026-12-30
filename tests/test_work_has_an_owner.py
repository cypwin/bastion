"""No work runs for a client that is gone, and no slot goes back while its answer runs.

Every test here talks to a listening broker: a client that hangs up is a closed socket,
and a client that stops reading is a socket nobody reads from.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import bastion.proxy as proxy_mod
import bastion.server as server_mod
from tests.live_run_b import LiveBroker, wait_until


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[LiveBroker]:
    live = LiveBroker(monkeypatch, tmp_path)
    yield live
    live.close()


def _started(broker: LiveBroker, name: str) -> bool:
    return name in broker.ollama.names("start")


# ---------------------------------------------------------------------------
# The client hangs up
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/api/generate", "/v1/completions"])
def test_a_client_that_leaves_the_queue_takes_its_requests_along(
    broker: LiveBroker, path: str,
) -> None:
    first = broker.later("/api/generate", broker.generate("a:1b", "first", take_s=1.0))
    wait_until(lambda: _started(broker, "first"))
    script = [
        broker.open(path, broker.generate("a:1b", f"job-{i}", take_s=5.0)) for i in range(3)
    ]
    wait_until(lambda: broker.status()["queue_depth"] == 3)
    for sock in script:
        sock.close()
    wait_until(lambda: broker.status()["queue_depth"] == 0, what="the queue to empty")

    assert first.result()[0] == 200
    status, answer = broker.post("/api/generate", broker.generate("a:1b", "second person"))
    assert (status, answer["response"]) == (200, "answer to second person")
    assert broker.ollama.names("start") == ["first", "second person"]


@pytest.mark.parametrize("stream", [False, True], ids=["whole answer", "stream not begun"])
def test_a_client_that_leaves_stops_its_answer(broker: LiveBroker, stream: bool) -> None:
    """A stream sends nothing until Ollama does, which can be a whole load later."""
    broker.ollama.load_s = 5.0 if stream else 0.0
    sock = broker.open(
        "/api/generate", broker.generate("a:1b", "nobody", stream=stream, take_s=5.0),
    )
    wait_until(lambda: _started(broker, "nobody"))
    sock.close()

    wait_until(lambda: broker.ollama.names("dropped") == ["nobody"], 3, "Ollama to be told")
    wait_until(lambda: not broker.inflight(), 3, "the slot to come back")
    seen = broker.get("/broker/recent")[0]
    assert seen["status_code"] == 499
    assert broker.status()["circuit_breaker"]["consecutive_failures"] == 0


@pytest.mark.parametrize("path", ["/v1/messages", "/api/pull"])
def test_a_client_that_leaves_an_unscheduled_route_stops_its_answer(
    broker: LiveBroker, path: str,
) -> None:
    broker.ollama.app.post(path)(broker.ollama._generate)
    sock = broker.open(path, broker.generate("a:1b", "nobody", take_s=5.0))
    wait_until(lambda: _started(broker, "nobody"))
    sock.close()
    wait_until(lambda: broker.ollama.names("dropped") == ["nobody"], 3, "Ollama to be told")
    assert broker.status()["circuit_breaker"]["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# The client stays and stops reading
# ---------------------------------------------------------------------------


def test_a_client_that_stops_reading_loses_its_slot_and_not_the_others(
    broker: LiveBroker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(proxy_mod, "_STALLED_SEND_SECONDS", 1.0)
    paused = broker.open("/api/generate", broker.generate(
        "a:1b", "paused", stream=True, take_s=2.0, chunks=200, pad=200_000,
    ))
    assert paused.recv(100)
    wait_until(lambda: _started(broker, "paused"))

    other = broker.later("/api/generate", broker.generate("a:1b", "other"))
    assert other.result(15)[0] == 200
    time.sleep(1.2)  # it still doesn't read, which is not worth a second line
    assert caplog.text.count("stopped reading for") == 1

    # When it reads on, it is told that the answer is not whole.
    tail = b""
    while piece := paused.recv(1 << 16):
        tail = (tail + piece)[-2000:]
        if tail.endswith(b"0\r\n\r\n"):
            break
    paused.close()
    assert b"stopped reading" in tail
    assert broker.status()["circuit_breaker"]["consecutive_failures"] == 0


def test_a_client_that_reads_in_bursts_keeps_its_answer(
    broker: LiveBroker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit is on one piece: together these pauses are well past it."""
    monkeypatch.setattr(proxy_mod, "_STALLED_SEND_SECONDS", 1.0)
    reader = broker.open("/api/generate", broker.generate(
        "a:1b", "slow", stream=True, take_s=0.1, chunks=400, pad=20_000,
    ), buffer=1 << 16)
    began = time.monotonic()
    tail, since_pause = b"", 0
    while not tail.endswith(b"0\r\n\r\n"):
        piece = reader.recv(1 << 16)
        assert piece, "cut off"
        tail, since_pause = (tail + piece)[-2000:], since_pause + len(piece)
        if since_pause > 800_000:
            time.sleep(0.25)
            since_pause = 0
    reader.close()
    assert time.monotonic() - began > 2, "too quick to prove anything"
    assert b'"done": true' in tail


# ---------------------------------------------------------------------------
# An answer that takes long
# ---------------------------------------------------------------------------


@pytest.fixture
def impatient(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[LiveBroker]:
    """A broker that gives an answer up after a second and a half without a sign of it."""
    monkeypatch.setattr(server_mod, "_ANSWER_GRACE_SECONDS", 0.5)
    live = LiveBroker(
        monkeypatch, tmp_path, proxy={"inference_timeout_seconds": 1.0},
        gpu={"total_vram_gb": 24, "headroom_gb": 0, "hardware_margin_gb": 0},
        models={"a:1b": {"vram_gb": 15.0}, "b:1b": {"vram_gb": 15.0}},  # one at a time
    )
    live.ollama.vram_gb = 15.0
    yield live
    live.close()


def test_an_answer_without_a_sign_of_life_is_ended_before_its_slot_goes_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The HTTP client gives up first, unless it hangs. Here the broker is quicker."""
    monkeypatch.setattr(server_mod, "_ANSWER_GRACE_SECONDS", -19.0)
    broker = LiveBroker(monkeypatch, tmp_path, proxy={"inference_timeout_seconds": 20.0})
    try:
        status, answer = broker.post(
            "/api/generate", broker.generate("a:1b", "silent", take_s=15.0),
        )
        assert (status, answer["reason_code"]) == (503, "stopped")
        assert "without a sign of the answer" in answer["error"]
        wait_until(lambda: broker.ollama.names("dropped") == ["silent"], 3, "Ollama to be told")
        wait_until(lambda: not broker.inflight(), 3, "the slot to come back")
    finally:
        broker.close()


@pytest.mark.parametrize("resident", [False, True], ids=["loaded for it", "loaded before"])
def test_a_long_stream_keeps_its_slot_to_the_end(impatient: LiveBroker, resident: bool) -> None:
    """The limit counts from the last piece, not from the start.

    Counted from the start, the model was unloaded in the middle of its answer.
    """
    broker = impatient
    if resident:
        assert broker.post("/api/generate", broker.generate("a:1b", "before"))[0] == 200
    long_one = broker.later(
        "/api/generate", broker.generate("a:1b", "long", stream=True, take_s=4.0, chunks=40),
    )
    wait_until(lambda: _started(broker, "long"))
    other = broker.later("/api/generate", broker.generate("b:1b", "other"))
    time.sleep(2.5)  # past the limit, with more than a second of the answer to come
    assert broker.inflight() == {"a:1b": 1}

    assert long_one.result()[0] == 200
    assert other.result()[0] == 200
    assert broker.ollama.names("unload while busy") == []
    assert broker.ollama.when("start", "other") >= broker.ollama.when("end", "long")
