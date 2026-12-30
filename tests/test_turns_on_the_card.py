"""Who gets the card, and how soon: models used in turn, models kept loaded, one busy model.

A real broker in front of a stand-in Ollama, over real sockets.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.ollama_that_swaps import Broker, Ollama, broker_for


@pytest.mark.parametrize("lists_ends", [True, False], ids=["", "an Ollama without expires_at"])
def test_two_large_models_used_in_turn_are_both_served(lists_ends: bool, tmp_path: Path) -> None:
    """The broker took its own reloads for the work of a program that pins a model.

    After three rounds one of the two was refused as too large, on a card where it had
    just run three times.
    """
    ollama = Ollama(tmp_path, one__30b=13.0, other__30b=12.5)
    ollama.lists_ends = lists_ends
    with broker_for(ollama, proxy={"queue_timeout_seconds": 4.0}) as broker:
        answers = [
            broker.ask(model).status_code
            for _ in range(6) for model in ("one:30b", "other:30b")
        ]
        assert answers == [200] * 12
        assert broker.swaps() == len(ollama.loads) == 12


def test_a_model_kept_loaded_for_long_is_named_to_the_one_it_keeps_out(tmp_path: Path) -> None:
    """OLLAMA_KEEP_ALIVE=24h. The second program waited out the queue, then was told that
    its model was too large."""
    ollama = Ollama(tmp_path, first__13b=12.0, second__13b=12.5)
    ollama.keep_alive = 24 * 3600.0
    with broker_for(ollama, proxy={"queue_timeout_seconds": 6.0}) as broker:
        assert broker.ask("first:13b").status_code == 200
        began = time.monotonic()
        refused = [broker.ask("second:13b") for _ in range(2)]
        assert time.monotonic() - began < 5.0, "it is told at once, not when the queue gives up"
        for answer in refused:
            assert answer.status_code == 503
            assert "'first:13b'" in answer.json()["error"]
            assert "keep_alive" in answer.json()["error"]
            assert "OLLAMA_KEEP_ALIVE" in answer.json()["error"]
            assert int(answer.headers["Retry-After"]) >= 1
        assert [m["name"] for m in ollama.listed()] == ["first:13b"]


def _unload_it_by_hand(ollama: Ollama, broker: Broker) -> None:
    assert broker.http.post("/broker/unload", json={"model": "first:13b"}).status_code == 200


def _restart_ollama(ollama: Ollama, broker: Broker) -> None:
    ollama.restart(0.1)


def _send_a_shorter_keep_alive(ollama: Ollama, broker: Broker) -> None:
    assert broker.ask("first:13b", keep_alive=300).status_code == 200


@pytest.mark.parametrize(
    "cure", [_unload_it_by_hand, _restart_ollama, _send_a_shorter_keep_alive],
)
def test_a_refused_model_is_served_once_nothing_keeps_it_out(cure: Any, tmp_path: Path) -> None:
    """It stayed refused for two minutes after the model that was named had gone."""
    ollama = Ollama(tmp_path, first__13b=12.0, second__13b=12.5)
    ollama.keep_alive = 24 * 3600.0
    with broker_for(ollama, proxy={"queue_timeout_seconds": 6.0}) as broker:
        assert broker.ask("first:13b").status_code == 200
        for _ in range(3):
            assert broker.ask("second:13b").status_code == 503
            time.sleep(0.4)  # nothing has changed, so neither has the answer
        cure(ollama, broker)
        time.sleep(1.5)  # the broker reads the list once a second
        assert broker.ask("second:13b").status_code == 200


def test_an_agent_is_refused_as_well_and_holds_nobody_up(tmp_path: Path) -> None:
    """Its request stayed at the head of the queue for two minutes, before all others."""
    ollama = Ollama(tmp_path, first__13b=12.0, second__13b=12.5, small__1b=2.0)
    ollama.keep_alive = 24 * 3600.0
    with (
        broker_for(ollama, proxy={"queue_timeout_seconds": 9.0}, a2a={"enabled": True}) as broker,
        ThreadPoolExecutor(1) as pool,
    ):
        assert broker.ask("first:13b").status_code == 200
        assert broker.ask("second:13b").status_code == 503
        agent = pool.submit(broker.agent, "infer", model="second:13b", prompt="x")
        time.sleep(0.3)
        began = time.monotonic()
        assert broker.ask("small:1b").status_code == 200
        assert time.monotonic() - began < 3.0
        status = agent.result(timeout=3.0)["status"]
        assert status["state"] == "failed"
        assert "'first:13b'" in status["message"]
        assert "keep_alive" in status["message"]


def test_a_model_unloaded_by_hand_is_refused_to_an_agent_too(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, one__7b=5.0, small__1b=2.0)
    with (
        broker_for(ollama, proxy={"queue_timeout_seconds": 9.0}, a2a={"enabled": True}) as broker,
        ThreadPoolExecutor(1) as pool,
    ):
        assert broker.ask("one:7b").status_code == 200
        assert broker.http.post("/broker/unload", json={"model": "one:7b"}).status_code == 200
        assert broker.ask("one:7b").status_code == 503
        agent = pool.submit(broker.agent, "infer", model="one:7b", prompt="x")
        time.sleep(0.3)
        began = time.monotonic()
        assert broker.ask("small:1b").status_code == 200
        assert time.monotonic() - began < 3.0
        status = agent.result(timeout=3.0)["status"]
        assert status["state"] == "failed"
        assert "kept loaded" not in status["message"], "nothing is kept loaded here"


def test_a_model_that_somebody_uses_directly_holds_no_other_one_up(tmp_path: Path) -> None:
    """With OLLAMA_KEEP_ALIVE=0 a model in use is listed as ending now, all the time."""
    ollama = Ollama(tmp_path, used__1b=2.0, free__1b=2.0)
    ollama.keep_alive = 0.0
    ollama.answer_seconds = 4.0
    with broker_for(ollama) as broker, ThreadPoolExecutor(2) as pool:
        direct = {"model": "used:1b", "prompt": "x"}
        url = f"http://127.0.0.1:{ollama.port}/api/generate"
        long_answer = pool.submit(httpx.post, url, json=direct, timeout=30, trust_env=False)
        time.sleep(0.5)
        ollama.answer_seconds = 0.0
        same = pool.submit(broker.ask, "used:1b")
        time.sleep(0.2)
        began = time.monotonic()
        assert broker.ask("free:1b").status_code == 200
        assert time.monotonic() - began < 2.0
        assert long_answer.result().status_code == same.result().status_code == 200


def test_a_model_that_is_always_about_to_go_gets_its_work_after_ten_seconds(
    tmp_path: Path,
) -> None:
    """Somebody uses it directly for longer than that. It must not be shut out as long."""
    ollama = Ollama(tmp_path, used__1b=2.0)
    ollama.keep_alive = 0.0
    ollama.answer_seconds = 14.0
    with broker_for(ollama) as broker, ThreadPoolExecutor(1) as pool:
        direct = {"model": "used:1b", "prompt": "x"}
        url = f"http://127.0.0.1:{ollama.port}/api/generate"
        long_answer = pool.submit(httpx.post, url, json=direct, timeout=30, trust_env=False)
        time.sleep(0.5)
        ollama.answer_seconds = 0.0
        began = time.monotonic()
        assert broker.ask("used:1b").status_code == 200
        assert 9.0 < time.monotonic() - began < 12.5
        assert not long_answer.done()
        assert long_answer.result().status_code == 200


def test_a_single_model_gets_its_next_request_without_a_wait(tmp_path: Path) -> None:
    """The pause between two models that start together was also taken with one."""
    ollama = Ollama(tmp_path, embed__1b=1.0)
    ollama.has_loaded("embed:1b")
    with broker_for(ollama, scheduler={"concurrent_dispatch_delay_seconds": 1.0}) as broker:
        broker.ask("embed:1b")
        began = time.monotonic()
        for _ in range(8):
            assert broker.ask("embed:1b").status_code == 200
        assert time.monotonic() - began < 4.0


def test_one_busy_model_does_not_wait_beside_a_long_answer(tmp_path: Path) -> None:
    """It waited for its own last start: one program indexes while another one chats."""
    ollama = Ollama(tmp_path, chat__8b=5.0, embed__1b=1.0)
    ollama.has_loaded("chat:8b", "embed:1b")
    settings = {"concurrent_dispatch_delay_seconds": 1.0}
    with broker_for(ollama, scheduler=settings) as broker, ThreadPoolExecutor(1) as pool:
        ollama.answer_seconds = 5.0
        chat = pool.submit(broker.ask, "chat:8b")
        time.sleep(0.5)
        ollama.answer_seconds = 0.0
        began = time.monotonic()
        for _ in range(8):
            assert broker.ask("embed:1b").status_code == 200
        assert time.monotonic() - began < 3.0
        assert not chat.done()
        assert chat.result().status_code == 200


def test_a_busy_model_leaves_the_next_one_its_turn(tmp_path: Path) -> None:
    """Every short request for the one began the other one's wait anew."""
    ollama = Ollama(tmp_path, chat__8b=5.0, embed__1b=1.0, other__1b=1.0)
    ollama.has_loaded("chat:8b", "embed:1b", "other:1b")
    with broker_for(
        ollama, scheduler={"concurrent_dispatch_delay_seconds": 0.3},
    ) as broker, ThreadPoolExecutor(3) as pool:
        ollama.answer_seconds = 6.0
        chat = pool.submit(broker.ask, "chat:8b")
        time.sleep(0.5)
        ollama.answer_seconds = 0.0

        def index() -> None:
            while not chat.done():
                broker.ask("embed:1b")

        indexing = [pool.submit(index) for _ in range(2)]
        time.sleep(1.0)
        began = time.monotonic()
        assert broker.ask("other:1b").status_code == 200
        assert time.monotonic() - began < 2.0
        assert not chat.done()
        for each in indexing:
            each.result()


@pytest.mark.parametrize("answer_seconds", [2.0, 0.0], ids=["still running", "already over"])
def test_two_models_that_start_together_are_staggered(
    answer_seconds: float, tmp_path: Path,
) -> None:
    ollama = Ollama(tmp_path, a__1b=1.0, b__1b=1.0)
    ollama.has_loaded("a:1b", "b:1b")
    ollama.answer_seconds = answer_seconds
    with broker_for(ollama, scheduler={"concurrent_dispatch_delay_seconds": 1.0}) as broker:
        assert broker.ask_together("a:1b", "b:1b") == [200, 200]
    first, second = (at for at, _ in ollama.answers)
    if answer_seconds:
        assert 0.95 <= second - first < 1.9
    else:
        assert second - first < 0.6, "nothing runs any more, so there is nothing to stagger"


def test_a_clock_that_is_set_back_changes_nothing(tmp_path: Path) -> None:
    """The list of loaded models froze, and a request in the queue was never picked."""
    ollama = Ollama(tmp_path, a__1b=1.0, b__1b=1.0)
    ollama.has_loaded("a:1b")
    with broker_for(ollama, proxy={"queue_timeout_seconds": 5.0}) as broker:
        assert broker.ask("a:1b").status_code == 200
        broker.set_clock(-7200.0)
        ollama.has_loaded("b:1b")  # by a program that asks Ollama directly
        time.sleep(1.2)
        for model in ("b:1b", "a:1b", "b:1b"):
            assert broker.ask(model).status_code == 200
        assert broker.swaps() == 0, "both were loaded all along"
        assert ollama.loads == []


@pytest.mark.parametrize("name", ["gpt-oss:120b-cloud", "glm-5:cloud", "my-alias:latest"])
def test_a_model_that_runs_elsewhere_does_not_wait_for_the_card(
    name: str, tmp_path: Path,
) -> None:
    """The first is listed as remote, the second is not listed, the third is an alias."""
    ollama = Ollama(tmp_path, local__13b=12.0)
    if name != "glm-5:cloud":
        ollama.sizes[name] = 120.0
        ollama.remote = {name}
    brake = {"swap_brake": {"min_spacing_seconds": 30.0, "bucket_capacity": 3.0}}
    with broker_for(ollama, scheduler=brake, proxy={"queue_timeout_seconds": 3.0}) as broker:
        ollama.has_loaded("local:13b")
        for _ in range(3):
            assert broker.ask(name).status_code == 200
            assert broker.ask("local:13b").status_code == 200
        assert broker.swaps() == 0
        sent = [body for body in ollama.bodies if body["model"] == name]
        assert len(sent) == 3
        assert all("options" not in body for body in sent), "the card's settings are not its"
        assert [m["name"] for m in ollama.listed()] == ["local:13b"]
        broker.http.post("/broker/drain")
        assert broker.ask(name).status_code == 503


def test_an_agents_cloud_model_does_not_wait_for_the_card_either(tmp_path: Path) -> None:
    """Each prompt of a batch counted as a load, and a local model lost its place each time."""
    ollama = Ollama(tmp_path, local__13b=12.0)
    brake = {"swap_brake": {"min_spacing_seconds": 30.0, "bucket_capacity": 3.0}}
    with broker_for(
        ollama, scheduler=brake, a2a={"enabled": True}, proxy={"queue_timeout_seconds": 3.0},
    ) as broker:
        ollama.has_loaded("local:13b")
        batch = broker.agent("batch_infer", model="glm-5:cloud", prompts=["x"] * 6)
        assert batch["artifacts"][0]["parts"][0]["data"]["succeeded"] == 6
        for stream in (False, True):
            one = broker.agent("infer", model="glm-5:cloud", prompt="x", stream=stream)
            assert one["status"]["state"] == "completed", one
        assert len(ollama.bodies) == 8
        assert not any(body.get("options") for body in ollama.bodies)
        assert broker.swaps() == 0
        assert [m["name"] for m in ollama.listed()] == ["local:13b"]
        broker.http.post("/broker/drain")
        late = broker.agent("infer", model="glm-5:cloud", prompt="x")["status"]
        assert late["state"] == "failed"
        assert "Draining" in late["message"]


def test_control_a_local_model_with_a_cloudy_name_still_waits_in_line(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path)
    ollama.sizes["mine:my-cloud"] = 2.0
    with broker_for(ollama) as broker:
        broker.ask("mine:my-cloud")
        assert broker.swaps() == 1
