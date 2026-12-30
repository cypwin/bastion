"""What a program is told when Ollama is not there, is slow, or answers with an error.

Every test sends real requests to a real broker process. The first question a new
user asks the broker is often asked with Ollama not running, and a fault of one
program's model must not become an outage for the others.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from bastion.a2a import A2AHandler
from bastion.circuitbreaker import CircuitBreaker, CircuitBreakerTransport
from bastion.models import BrokerConfig, CircuitBreakerConfig, ModelInfo, QueuedRequest
from bastion.proxy import OllamaProxy
from tests.live_run_a import LiveBroker, StandInOllama, free_port

ASK = {"model": "small:1b", "prompt": "hi", "stream": False}
CHAT = {"model": "small:1b", "messages": [{"role": "user", "content": "hi"}]}
AGENTS = {
    "a2a": {"enabled": True},
    # Always allowed, so that a preload gets as far as the queue without Ollama.
    "models": {"small:1b": {"vram_gb": 1.0, "always_allowed": True}},
}
SKILLS = {
    "infer": {"prompt": "hi"}, "stream": {"prompt": "hi", "stream": True},
    "batch_infer": {"prompts": ["hi", "ho"]}, "preload": {"num_requests": 1},
}


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    stand_in = StandInOllama("small:1b", "broken:1b").start()
    yield stand_in
    stand_in.stop()


def _text(answer: dict[str, Any]) -> str:
    """The message a client shows: the native error, or the one in OpenAI's envelope."""
    error = answer["error"]
    return error if isinstance(error, str) else error["message"]


# ── Nothing listens where Ollama should be ──────────────────────────────


@pytest.mark.parametrize(
    ("path", "body"), [("/api/generate", ASK), ("/v1/chat/completions", CHAT)],
    ids=["native", "openai"],
)
def test_the_first_request_without_ollama_is_told_so_within_seconds(
    tmp_path: Path, path: str, body: dict[str, Any],
) -> None:
    with LiveBroker(tmp_path, port := free_port()) as broker:
        began = time.monotonic()
        status, answer = broker.post(path, body, timeout=60)
        waited = time.monotonic() - began
        assert status == 503
        assert f"127.0.0.1:{port}" in _text(answer)
        assert "Start Ollama" in _text(answer)
        assert waited < 15
        assert broker.get("/broker/queue")[1]["total"] == 0
        began = time.monotonic()
        assert broker.post(path, body)[0] == 503
        assert time.monotonic() - began < 2


def test_a_request_that_comes_just_before_ollama_still_gets_its_answer(tmp_path: Path) -> None:
    ollama = StandInOllama()
    with LiveBroker(tmp_path, ollama.port) as broker, ThreadPoolExecutor(1) as pool:
        early = pool.submit(broker.post, "/api/generate", ASK)
        time.sleep(1)
        assert not early.done()
        ollama.start()
        status, answer = early.result(timeout=30)
        ollama.stop()
    assert (status, answer.get("response")) == (200, "answer to hi")


def test_the_broker_is_ready_only_while_ollama_is_there(tmp_path: Path) -> None:
    """A script that waits for "ready" before it sends its first prompt relies on it."""
    ollama = StandInOllama()

    def ready() -> bool:
        status, said = broker.get("/broker/readyz")
        assert status == 200 or f"does not answer at http://127.0.0.1:{ollama.port}" in said["raw"]
        return status == 200

    with LiveBroker(tmp_path, ollama.port) as broker:
        broker.wait_until(lambda: not ready(), 1)
        ollama.start()
        broker.wait_until(ready, 5)
        ollama.stop()
        broker.wait_until(lambda: not ready(), 5)


def test_ollamas_own_commands_say_what_to_do_as_well(tmp_path: Path) -> None:
    """``ollama list`` and its like show the ``error`` field and nothing else."""
    with LiveBroker(tmp_path, port := free_port()) as broker:
        status, answer = broker.get("/api/tags")
    assert status == 502
    assert f"Start Ollama at http://127.0.0.1:{port}" in answer["error"]


def test_the_first_download_without_ollama_is_told_so(tmp_path: Path) -> None:
    """``ollama pull`` shows the ``error`` of the line it gets, whatever the status."""
    with LiveBroker(tmp_path, port := free_port()) as broker:
        answer = broker.post("/api/pull", {"model": "small:1b"})[1]
    assert f"Start Ollama at http://127.0.0.1:{port}" in answer["error"]


def test_a_preload_without_ollama_does_not_say_that_the_model_is_too_big(tmp_path: Path) -> None:
    with LiveBroker(tmp_path, port := free_port()) as broker:
        for wait in (0, 7):  # at once, and when requests are refused as well
            time.sleep(wait)
            status, answer = broker.post("/broker/preload", {"model": "small:1b"})
            assert (status, answer["reason_code"]) == (502, "ollama_unreachable")
            assert f"http://127.0.0.1:{port}" in answer["error"]


def _task(broker: LiveBroker, kind: str) -> dict[str, Any]:
    """Give an agent's task to the broker."""
    skill = "infer" if kind == "stream" else kind
    params = {"model": "small:1b", **SKILLS[kind]}
    return broker.post("/a2a/tasks", {"skill_id": skill, "input_params": params})[1]


def _ended(broker: LiveBroker, task_id: str) -> dict[str, Any]:
    found: dict[str, Any] = {}

    def over() -> bool:
        found.update(broker.get(f"/a2a/tasks/{task_id}")[1])
        return found["status"]["state"] in ("completed", "failed")

    broker.wait_until(over, 15)
    return found


def test_agents_tasks_without_ollama_are_told_so_within_seconds(tmp_path: Path) -> None:
    with LiveBroker(tmp_path, port := free_port(), config=AGENTS) as broker:
        waiting = [_task(broker, kind)["id"] for kind in SKILLS]
        for task_id in waiting:
            status = _ended(broker, task_id)["status"]
            assert status["state"] == "failed"
            assert f"Start Ollama at http://127.0.0.1:{port}" in status["message"]
        assert broker.get("/broker/queue")[1]["total"] == 0

        refused = _task(broker, "infer")["error"]
        assert refused["code"] == -32050
        assert f"Start Ollama at http://127.0.0.1:{port}" in refused["data"]["reason"]
        # This one asks the broker, not Ollama.
        asked = broker.post("/a2a/tasks", {"skill_id": "status"})[1]
        assert _ended(broker, asked["id"])["status"]["state"] == "completed"


def test_an_agents_preload_without_ollama_says_what_to_do(tmp_path: Path) -> None:
    """A model that is not always allowed is weighed first, and that needs Ollama too."""
    config = {**AGENTS, "models": {"small:1b": {"vram_gb": 1.0}}}
    with LiveBroker(tmp_path, port := free_port(), config=config) as broker:
        said = _ended(broker, _task(broker, "preload")["id"])["status"]["message"]
    assert f"Ollama does not answer at http://127.0.0.1:{port}" in said
    assert "then try again" in said


def test_an_agent_can_ask_for_the_status_while_the_breaker_is_open(tmp_path: Path) -> None:
    config = {**AGENTS, "circuit_breaker": {"failure_threshold": 2, "recovery_timeout": 600.0}}
    with LiveBroker(tmp_path, free_port(), config=config) as broker:
        for _ in range(2):
            assert broker.get("/api/tags")[0] == 502
        assert _circuit(broker) == "open"
        refused = _task(broker, "infer")["error"]
        # The breaker closes on Ollama's first answer, not when its time is over.
        assert (refused["code"], refused["data"]["retryAfter"]) == (-32050, 5)
        asked = broker.post("/a2a/tasks", {"skill_id": "status"})[1]
        assert _ended(broker, asked["id"])["status"]["state"] == "completed"


def test_a_batch_keeps_the_answers_it_had_when_ollama_went(tmp_path: Path) -> None:
    ollama = StandInOllama()

    def third_is_the_last(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if len(ollama.prompts) == 3:
            ollama.stop()
        return StandInOllama.good_answer(call)

    ollama.answer = third_is_the_last
    config = {**AGENTS, "circuit_breaker": {"failure_threshold": 2}}
    with LiveBroker(tmp_path, ollama.start().port, config=config) as broker:
        task = broker.post("/a2a/tasks", {"skill_id": "batch_infer", "input_params": {
            "model": "small:1b", "prompts": [str(number) for number in range(9)],
        }})[1]
        ended = _ended(broker, task["id"])
    assert ended["status"]["state"] == "completed", ended
    results = ended["artifacts"][0]["parts"][0]["data"]["results"]
    assert [one.get("response") for one in results[:3]] == [f"answer to {n}" for n in "012"]
    assert len(results) == 9
    for one in results[3:]:
        assert f"Start Ollama at http://127.0.0.1:{ollama.port}" in one["error"]


@pytest.mark.parametrize("kind", SKILLS)
async def test_a_task_that_meets_the_open_breaker_is_told_what_to_do(kind: str) -> None:
    """It opened after the task had its turn, so nothing refused the task before."""
    breaker = CircuitBreaker(CircuitBreakerConfig(failure_threshold=1))
    await breaker.record_failure()

    async def granted(_: QueuedRequest) -> tuple[asyncio.Event, Any, Any]:
        turn = asyncio.Event()
        turn.set()
        return turn, lambda: None, lambda: None

    room = MagicMock()
    room.can_load_model = AsyncMock(return_value=(True, ""))
    room.has_to_load = AsyncMock(return_value=False)
    room.runs_elsewhere = AsyncMock(return_value=False)
    config = BrokerConfig(models={"small:1b": ModelInfo(vram_gb=1.0)})
    async with httpx.AsyncClient(transport=CircuitBreakerTransport(breaker)) as client:
        handler = A2AHandler(config, granted, room, MagicMock(), http_client=client)
        params = {"model": "small:1b", **SKILLS[kind]}
        skill = "infer" if kind == "stream" else kind
        task_id = (await handler.create_task({"skill_id": skill, "input_params": params}))["id"]
        while handler._store.active_count():
            await asyncio.sleep(0.01)
        said = json.dumps(await handler.get_task(task_id))
        handler._store.stop_cleanup()
        for task in list(handler._background_tasks):
            task.cancel()
    assert f"Start Ollama at {config.ollama.base_url}" in said
    assert "Circuit breaker" not in said


def test_an_agents_task_that_gets_no_turn_is_told_why(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    ollama.silent = True
    config = {
        **AGENTS, "ollama": {"api_timeout_seconds": 0.5}, "proxy": {"queue_timeout_seconds": 4.0},
    }
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        said = _ended(broker, _task(broker, "infer")["id"])["status"]["message"]
    assert f"Ollama does not answer at http://127.0.0.1:{ollama.port}" in said


@pytest.mark.parametrize(("reason", "advice"), [
    ("Ollama unreachable (5 failed checks)", "Start Ollama at http://127.0.0.1:11435"),
    ("NVIDIA driver updated without reboot", "Try again later"),
])
def test_a_drain_puts_its_cause_and_the_next_step_in_the_message(reason: str, advice: str) -> None:
    proxy = OllamaProxy(BrokerConfig())
    proxy._drain_reason_fn = lambda: reason
    answer = json.loads(bytes(proxy._draining_response().body))
    assert answer["reason_code"] == "draining"
    assert reason in answer["error"]
    assert advice in answer["error"]


def test_an_operators_drain_is_named_as_one(tmp_path: Path, ollama: StandInOllama) -> None:
    with LiveBroker(tmp_path, ollama.port) as broker:
        assert broker.post("/broker/drain", {})[0] == 200
        status, answer = broker.post("/v1/chat/completions", CHAT)
    assert status == 503
    assert "operator request" in _text(answer)
    assert "Start Ollama" not in _text(answer)


def test_an_ollama_that_accepts_but_never_answers_is_named_in_the_timeout(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    ollama.silent = True
    config = {"ollama": {"api_timeout_seconds": 0.5}, "proxy": {"queue_timeout_seconds": 4.0}}
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        status, answer = broker.post("/api/generate", ASK)
    assert status == 504
    assert f"Ollama does not answer at http://127.0.0.1:{ollama.port}" in answer["error"]


# ── One broken model ────────────────────────────────────────────────────


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "whole"])
@pytest.mark.parametrize("path", ["/api/generate", "/v1/completions"])
def test_one_broken_model_does_not_shut_out_the_others(
    tmp_path: Path, ollama: StandInOllama, path: str, stream: bool,
) -> None:
    def answer(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if call["model"] == "broken:1b":
            return 500, {"error": "llama runner process has terminated"}
        return StandInOllama.good_answer(call)

    ollama.answer = answer
    with LiveBroker(tmp_path, ollama.port) as broker:
        for _ in range(7):
            bad = {"model": "broken:1b", "prompt": "hi", "stream": stream}
            status, said = broker.post(path, bad)
            assert (status, _text(said)) == (500, "llama runner process has terminated")
        assert broker.get("/broker/health")[1]["circuit"] == "closed"
        assert broker.post("/api/generate", ASK)[0] == 200


def _circuit(broker: LiveBroker) -> str:
    return broker.get("/broker/health")[1]["circuit"]


def _open_the_circuit(broker: LiveBroker) -> None:
    """With calls that skip the queue: work in it is not sent to an Ollama that is gone."""
    for _ in range(2):
        assert broker.post("/api/show", {"model": "small:1b"})[0] == 502
    assert _circuit(broker) == "open"


def test_an_open_breaker_refuses_at_once_and_says_what_to_do(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    config = {"circuit_breaker": {"failure_threshold": 2}}
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        assert broker.post("/api/generate", ASK)[0] == 200
        ollama.stop()
        _open_the_circuit(broker)
        began = time.monotonic()
        status, answer = broker.post("/api/generate", ASK)
        assert status == 503
        assert "Start Ollama" in answer["error"]
        assert time.monotonic() - began < 1, "an open breaker must not queue anything"


def test_an_ollama_that_goes_under_a_loaded_model_costs_no_request_a_failure(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    """The broker looks again before it sends one, so it waits for a short restart."""
    with LiveBroker(tmp_path, ollama.port) as broker, ThreadPoolExecutor(1) as pool:
        assert broker.post("/api/generate", ASK)[0] == 200
        ollama.stop()
        waiting = pool.submit(broker.post, "/api/generate", ASK)
        time.sleep(1.5)
        assert not waiting.done()
        ollama.start()
        assert waiting.result(timeout=10)[0] == 200
        ollama.stop()
        began = time.monotonic()
        status, answer = broker.post("/api/generate", ASK)
        assert (status, answer["reason_code"]) == (503, "ollama_unreachable")
        assert time.monotonic() - began < 10


@pytest.mark.parametrize("path", ["/api/generate", "/v1/chat/completions"])
def test_an_ollama_that_goes_before_a_load_costs_no_request_a_failure(
    tmp_path: Path, ollama: StandInOllama, path: str,
) -> None:
    """Nothing is loaded while nobody can say what is on the card."""
    config = {"scheduler": {"cooldown_seconds": 0.0, "swap_brake": {"min_spacing_seconds": 0.0}}}
    body = ASK if path == "/api/generate" else CHAT
    with LiveBroker(tmp_path, ollama.port, config=config) as broker, ThreadPoolExecutor(1) as pool:
        broker.wait_until(lambda: SUCCESS in broker.log)
        assert broker.get("/broker/status")[1]["loaded_models"] == []
        ollama.stop()
        waiting = pool.submit(broker.post, path, body)
        time.sleep(1.5)
        assert not waiting.done()
        ollama.start()
        assert waiting.result(timeout=10)[0] == 200
        assert broker.get("/broker/status")[1]["total_model_swaps"] == 1


def test_requests_go_through_again_soon_after_ollama_is_back(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    """Not after ``recovery_timeout``: until then the answer said to start an Ollama that ran."""
    config = {"circuit_breaker": {"failure_threshold": 2, "recovery_timeout": 600.0}}
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        assert broker.post("/api/generate", ASK)[0] == 200
        broker.wait_until(lambda: SUCCESS in broker.log)  # its own call closes the breaker too
        ollama.stop()
        _open_the_circuit(broker)
        assert broker.post("/api/generate", ASK)[0] == 503
        ollama.start()
        broker.wait_until(lambda: broker.post("/api/generate", ASK)[0] == 200, 5)
        assert _circuit(broker) == "closed"


def test_the_breaker_opens_again_when_ollama_is_still_gone(tmp_path: Path) -> None:
    config = {"circuit_breaker": {"failure_threshold": 2, "recovery_timeout": 2.0}}
    with LiveBroker(tmp_path, free_port(), config=config) as broker:
        for _ in range(2):
            assert broker.post("/api/show", {"model": "small:1b"})[0] == 502
        assert _circuit(broker) == "open"
        broker.wait_until(lambda: _circuit(broker) == "half_open", 10)
        assert broker.post("/api/show", {"model": "small:1b"})[0] == 502
        assert _circuit(broker) == "open"


# ── A slow answer ───────────────────────────────────────────────────────


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "whole"])
def test_an_answer_over_the_time_limit_names_the_setting_and_blames_nobody(
    tmp_path: Path, ollama: StandInOllama, stream: bool,
) -> None:
    def slow(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        time.sleep(3 if call["model"] == "broken:1b" else 0)
        return StandInOllama.good_answer(call)

    ollama.answer = slow
    config = {
        "proxy": {"inference_timeout_seconds": 0.7}, "circuit_breaker": {"failure_threshold": 2},
    }
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        for _ in range(3):
            status, answer = broker.post(
                "/api/generate", {"model": "broken:1b", "prompt": "hi", "stream": stream},
            )
            assert status == 504
            assert "0.7 s" in answer["error"]
            assert "proxy.inference_timeout_seconds" in answer["error"]
        assert broker.get("/broker/health")[1]["circuit"] == "closed"
        assert broker.post("/api/generate", ASK)[0] == 200


@pytest.mark.parametrize("begun", [False, True], ids=["from the start", "after it began"])
@pytest.mark.parametrize("path", ["/api/pull", "/api/create"])
def test_a_download_may_be_quiet_for_longer_than_an_answer(
    tmp_path: Path, ollama: StandInOllama, path: str, begun: bool,
) -> None:
    """Checking the sum of a big file takes long, and Ollama says nothing meanwhile."""
    def quiet(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        time.sleep(0 if begun else 3)
        return 200, {"status": "success"}

    config = {
        "proxy": {"inference_timeout_seconds": 0.7}, "circuit_breaker": {"failure_threshold": 2},
    }
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        ollama.answer, ollama.pause = quiet, 3.0 if begun else 0.0
        for _ in range(3):
            status, answer = broker.post(path, {"model": "small:1b"})
            assert (status, answer["status"]) == (200, "success")
        ollama.answer, ollama.pause = StandInOllama.good_answer, 0.0
        assert _circuit(broker) == "closed"
        assert broker.post("/api/generate", ASK)[0] == 200


def test_an_agents_task_over_the_time_limit_names_the_setting(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    def slow(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        time.sleep(2)
        return StandInOllama.good_answer(call)

    ollama.answer = slow
    config = {**AGENTS, "proxy": {"inference_timeout_seconds": 0.7}}
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        for kind in SKILLS:
            said = json.dumps(_ended(broker, _task(broker, kind)["id"]))
            assert "proxy.inference_timeout_seconds" in said, kind
            assert not re.search(r'[Ee]rror: ?"', said), kind


def test_a_preload_over_the_time_limit_is_a_504_that_names_the_setting(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    def slow(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        time.sleep(3)
        return StandInOllama.good_answer(call)

    ollama.answer = slow
    config = {"proxy": {"inference_timeout_seconds": 0.7}}
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        status, answer = broker.post("/broker/preload", {"model": "small:1b"})
        assert (status, answer["reason_code"]) == (504, "load_timeout")
        assert "proxy.inference_timeout_seconds" in answer["error"]
        assert broker.get("/broker/vram")[1]["reserved_bytes"] == 0
    assert "Traceback" not in broker.log


# ── The log of a broker without Ollama ──────────────────────────────────


def test_the_log_says_once_that_ollama_is_gone_and_once_that_it_is_back(tmp_path: Path) -> None:
    ollama = StandInOllama()
    with LiveBroker(tmp_path, ollama.port) as broker:
        time.sleep(3)
        without = broker.log
        ollama.start()
        broker.wait_until(lambda: "Ollama answers again" in broker.log)
        time.sleep(3)
        ollama.stop()
    assert without.count("BASTION keeps asking") == 1, without
    assert without.count("/api/ps") == 0, without
    assert broker.log.count("Ollama answers again") == 1
    assert "httpx" not in broker.log


def test_every_call_is_in_the_log_when_debugging(tmp_path: Path, ollama: StandInOllama) -> None:
    with LiveBroker(tmp_path, ollama.port, args=("--log-level", "DEBUG")) as broker:
        broker.wait_until(lambda: "httpx: HTTP Request" in broker.log)


# ── The start-up self-test ──────────────────────────────────────────────

SUCCESS = "all checks passed"


def test_the_self_test_does_not_pass_without_ollama(tmp_path: Path) -> None:
    with LiveBroker(tmp_path, port := free_port()) as broker:
        broker.wait_until(lambda: "Self-test: not ready" in broker.log)
        time.sleep(0.5)
    verdict = next(line for line in broker.log.splitlines() if "Self-test: not ready" in line)
    assert "[WARNING]" in verdict
    assert f"127.0.0.1:{port}" in verdict
    assert SUCCESS not in broker.log


def test_the_self_test_does_not_pass_with_a_card_that_cannot_be_read(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    with LiveBroker(tmp_path, ollama.port, card="lost") as broker:
        broker.wait_until(lambda: "Self-test: not ready" in broker.log)
        time.sleep(0.5)
    verdict = next(line for line in broker.log.splitlines() if "Self-test: not ready" in line)
    assert "No devices were found" in verdict
    assert SUCCESS not in broker.log


@pytest.mark.parametrize("key", ["k", "schl\u00fcssel"])
def test_the_self_test_uses_the_brokers_own_key(
    tmp_path: Path, ollama: StandInOllama, key: str,
) -> None:
    config = {"auth": {"enabled": True, "api_keys": [key], "require_auth_loopback": True}}
    with LiveBroker(tmp_path, ollama.port, config=config) as broker:
        broker.wait_until(lambda: SUCCESS in broker.log)
    assert "not ready" not in broker.log


def test_the_self_test_passes_when_all_is_well(tmp_path: Path, ollama: StandInOllama) -> None:
    with LiveBroker(tmp_path, ollama.port) as broker:
        broker.wait_until(lambda: SUCCESS in broker.log)
    assert "not ready" not in broker.log
    assert json.dumps(ollama.prompts) == "[]"
