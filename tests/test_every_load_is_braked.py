"""Every model load a queued request causes is checked, spaced and counted.

The broker used to send work straight to a model it believed to be loaded. Its picture
was up to two seconds old. When Ollama had dropped the model meanwhile, by itself or in
a restart, that request was a cold load that nothing checked, spaced or counted. All of
this runs a real broker in front of a stand-in Ollama, over real sockets.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.ollama_that_swaps import TOO_LONG, Broker, Ollama, broker_for

SPACED = {"swap_brake": {"min_spacing_seconds": 1.0, "bucket_capacity": 1000.0}}


def _all_loads_were_braked(ollama: Ollama, broker: Broker, loads: int) -> None:
    assert len(ollama.loads) == loads
    assert broker.swaps() == loads, "the broker counts what happened to the card"
    assert ollama.most_loads_at_once == 1
    assert min(ollama.gaps(), default=9.0) >= 0.95, ollama.gaps()


@pytest.mark.parametrize(
    "more", [{"keep_alive": 0}, {"keep_alive": "0s"}, {}],
    ids=["the request says 0", "the request says 0s", "the server has OLLAMA_KEEP_ALIVE=0"],
)
def test_a_model_that_leaves_after_each_answer_is_loaded_at_the_brakes_pace(
    more: dict[str, Any], tmp_path: Path,
) -> None:
    """It is still listed for a moment, and a request that comes then loads it anew."""
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.unload_seconds = 0.3
    if not more:
        ollama.keep_alive = 0.0
    with broker_for(ollama, scheduler=SPACED) as broker:
        for _ in range(4):
            assert broker.ask("a:1b", **more).status_code == 200
        _all_loads_were_braked(ollama, broker, loads=4)


def test_a_model_whose_time_ran_out_is_loaded_at_the_brakes_pace(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0)
    with broker_for(ollama, scheduler=SPACED) as broker:
        for _ in range(4):
            assert broker.ask("a:1b", keep_alive=0.3).status_code == 200
            time.sleep(0.4)
        _all_loads_were_braked(ollama, broker, loads=4)


@pytest.mark.parametrize("down_seconds", [0.1, 1.5])
def test_after_a_restart_of_ollama_its_models_load_one_at_a_time(
    down_seconds: float, tmp_path: Path,
) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0, b__1b=2.0, c__1b=2.0)
    ollama.load_seconds = 0.3
    ollama.has_loaded("a:1b", "b:1b", "c:1b")
    with broker_for(ollama, scheduler=SPACED) as broker:
        assert broker.ask_together("a:1b", "b:1b", "c:1b") == [200, 200, 200]
        assert ollama.loads == []
        ollama.restart(down_seconds)
        assert broker.ask_together("a:1b", "b:1b", "c:1b") == [200, 200, 200]
        _all_loads_were_braked(ollama, broker, loads=3)


def test_a_model_that_ollama_dropped_costs_no_other_model_its_place(tmp_path: Path) -> None:
    """Its old booking goes first. Else its own memory would count twice."""
    ollama = Ollama(tmp_path, a__1b=12.0, b__1b=9.0)
    ollama.has_loaded("b:1b")
    with broker_for(ollama) as broker:
        for _ in range(3):
            assert broker.ask("a:1b", keep_alive=0).status_code == 200
        assert [name for _, name in ollama.loads] == ["a:1b"] * 3
        time.sleep(0.3)  # the last one goes
        assert [m["name"] for m in ollama.listed()] == ["b:1b"]


def test_a_busy_model_missing_from_the_list_is_not_taken_for_gone(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0, b__1b=2.0)
    ollama.has_loaded("a:1b", "b:1b")
    ollama.hides_busy_models = True
    with broker_for(ollama, scheduler=SPACED) as broker, ThreadPoolExecutor(1) as pool:
        assert broker.ask_together("a:1b", "b:1b") == [200, 200]
        ollama.answer_seconds = 3.0
        long_answer = pool.submit(broker.ask, "a:1b")
        time.sleep(0.5)
        ollama.answer_seconds = 0.0
        for _ in range(12):
            assert broker.ask("b:1b").status_code == 200
            assert "a:1b" in broker.http.get("/broker/vram").json()["model_allocations"]
            time.sleep(0.15)
        assert long_answer.result().status_code == 200
        assert broker.ask("a:1b").status_code == 200
        assert broker.swaps() == 0
        assert ollama.loads == []


def test_a_name_with_other_capitals_is_the_same_model(tmp_path: Path) -> None:
    """Ollama lists the name it was stored under, and takes any spelling of it."""
    ollama = Ollama(tmp_path, Mixed__1b=2.0)
    ollama.unload_seconds = 0.3
    ollama.keep_alive = 0.0
    with broker_for(ollama, scheduler=SPACED) as broker:
        for _ in range(4):
            assert broker.ask("mixed:1b").status_code == 200
        _all_loads_were_braked(ollama, broker, loads=4)


def test_each_prompt_of_a_batch_that_has_to_load_the_model_is_braked(tmp_path: Path) -> None:
    """Only the first one went through the queue; the others were sent straight on."""
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.keep_alive = 0.0
    with broker_for(ollama, scheduler=SPACED, a2a={"enabled": True}) as broker:
        task = broker.agent("batch_infer", model="a:1b", prompts=["1", "2", "3", "4"])
        results = task["artifacts"][0]["parts"][0]["data"]["results"]
        assert [r["status"] for r in results] == ["completed"] * 4
        _all_loads_were_braked(ollama, broker, loads=4)


def test_a_batch_goes_on_in_line_after_a_restart_of_ollama(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0, b__1b=2.0)
    ollama.load_seconds = 0.3
    ollama.answer_seconds = 0.2
    ollama.has_loaded("a:1b", "b:1b")
    with (
        broker_for(ollama, scheduler=SPACED, a2a={"enabled": True}) as broker,
        ThreadPoolExecutor(1) as pool,
    ):
        batch = pool.submit(broker.agent, "batch_infer", model="a:1b", prompts=["x"] * 8)
        time.sleep(0.5)
        ollama.restart(0.1)
        assert broker.ask("b:1b").status_code == 200
        data = batch.result()["artifacts"][0]["parts"][0]["data"]
        assert data["succeeded"] >= 6, data  # what ran while Ollama went down is lost
        assert len(data["results"]) == 8
        _all_loads_were_braked(ollama, broker, loads=2)


def test_control_a_batch_for_a_model_that_stays_waits_in_line_once(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0)
    with broker_for(ollama, scheduler=SPACED, a2a={"enabled": True}) as broker:
        broker.agent("batch_infer", model="a:1b", prompts=["x"] * 5)
        assert broker.http.get("/broker/status").json()["total_dispatched"] == 1
        assert len(ollama.answers) == 5
        assert len(ollama.loads) == broker.swaps() == 1


def test_a_batch_for_a_model_that_is_not_installed_takes_no_turn_at_all(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path)
    with broker_for(ollama, scheduler=SPACED, a2a={"enabled": True}) as broker:
        task = broker.agent("batch_infer", model="absent:1b", prompts=["x"] * 6)
        assert task["status"]["state"] == "failed"
        assert "'absent:1b' not found" in task["status"]["message"]
        assert broker.swaps() == 0
        assert ollama.loads == []


def test_a_batch_that_ollama_refuses_takes_one_turn_and_not_one_for_each_prompt(
    tmp_path: Path,
) -> None:
    """Ollama says no before it loads anything, and would say the same to the others."""
    ollama = Ollama(tmp_path, embed__1b=2.0)
    ollama.only_embeds = {"embed:1b"}
    with broker_for(ollama, scheduler=SPACED, a2a={"enabled": True}) as broker:
        task = broker.agent("batch_infer", model="embed:1b", prompts=["x"] * 6)
        data = task["artifacts"][0]["parts"][0]["data"]
        assert [r["index"] for r in data["results"]] == list(range(6))
        assert {r["status"] for r in data["results"]} == {"failed"}
        assert all(r["error"] for r in data["results"])
        assert broker.swaps() == 1
        assert ollama.loads == []


@pytest.mark.parametrize("stream", [False, True])
def test_a_refused_request_does_not_send_its_model_away(stream: bool, tmp_path: Path) -> None:
    """It asked for thinking and for the model to go. The next one waited ten seconds."""
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.has_loaded("a:1b")
    with broker_for(ollama, scheduler=SPACED) as broker:
        refused = broker.ask("a:1b", keep_alive=0, think=True, stream=stream)
        assert refused.status_code == 400
        began = time.monotonic()
        assert broker.ask("a:1b").status_code == 200
        assert time.monotonic() - began < 2.0
        assert broker.swaps() == 0
        assert ollama.loads == []


def test_a_model_that_leaves_after_a_failed_answer_is_loaded_at_the_brakes_pace(
    tmp_path: Path,
) -> None:
    """This request did reach the model, so its keep_alive of 0 counts."""
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.unload_seconds = 0.5
    ollama.has_loaded("a:1b")
    with broker_for(ollama, scheduler=SPACED) as broker:
        ollama.breaks = True
        assert broker.ask("a:1b", keep_alive=0).status_code == 500
        ollama.breaks = False
        assert broker.ask("a:1b").status_code == 200
        _all_loads_were_braked(ollama, broker, loads=1)


@pytest.mark.parametrize("stream", [False, True])
def test_a_model_that_leaves_after_it_refused_a_long_prompt_is_loaded_at_the_brakes_pace(
    stream: bool, tmp_path: Path,
) -> None:
    """Not every 400 comes before the model is asked. This one does not."""
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.unload_seconds = 0.5
    ollama.has_loaded("a:1b")
    with broker_for(ollama, scheduler=SPACED) as broker:
        refused = broker.ask("a:1b", prompt=TOO_LONG, keep_alive=0, stream=stream)
        assert refused.status_code == 400
        assert broker.ask("a:1b").status_code == 200
        _all_loads_were_braked(ollama, broker, loads=1)


def test_a_batch_goes_on_after_a_prompt_that_is_too_long(tmp_path: Path) -> None:
    """The 400 is about that one prompt. The model is on its way out, so each one loads it."""
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.keep_alive = 0.0
    with broker_for(ollama, a2a={"enabled": True}) as broker:
        task = broker.agent("batch_infer", model="a:1b", prompts=[TOO_LONG, "x", "y"])
        results = task["artifacts"][0]["parts"][0]["data"]["results"]
        assert [r["status"] for r in results] == ["failed", "completed", "completed"]


def test_a_card_that_is_nearly_full_goes_on_serving_the_model_that_fills_it(
    tmp_path: Path,
) -> None:
    """Work was held above 95 percent, so the model stayed idle until Ollama dropped it."""
    ollama = Ollama(tmp_path, card_gb=8.0, a__1b=6.65)
    ollama.has_loaded("a:1b")
    with broker_for(ollama, scheduler=SPACED, gpu={"headroom_gb": 1.0}) as broker:
        began = time.monotonic()
        for _ in range(3):
            assert broker.ask("a:1b").status_code == 200
        assert time.monotonic() - began < 3.0
        assert broker.http.get("/broker/health").json()["healthy"] is True
        assert ollama.loads == []


def test_control_a_model_told_to_stay_does_so_for_requests_that_name_no_keep_alive(
    tmp_path: Path,
) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.keep_alive = 0.0
    with broker_for(ollama, scheduler=SPACED) as broker:
        assert broker.ask("a:1b", keep_alive=300).status_code == 200
        for _ in range(3):
            assert broker.ask("a:1b").status_code == 200
        _all_loads_were_braked(ollama, broker, loads=1)


def test_a_request_that_waited_too_long_for_a_reload_is_told_of_the_keep_alive(
    tmp_path: Path,
) -> None:
    """Each request is a load then, so a burst does not get through in time."""
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.keep_alive = 0.0
    slow = {"swap_brake": {"min_spacing_seconds": 3.0, "bucket_capacity": 1000.0}}
    with (
        broker_for(ollama, scheduler=slow, proxy={"queue_timeout_seconds": 4.0}) as broker,
        ThreadPoolExecutor(2) as pool,
    ):
        served, late = sorted(
            pool.map(broker.ask, ["a:1b"] * 2), key=lambda answer: answer.status_code,
        )
        assert (served.status_code, late.status_code) == (200, 504)
        assert "OLLAMA_KEEP_ALIVE" in late.json()["error"]


def test_control_a_loaded_model_that_is_busy_is_not_said_to_wait_for_a_load(
    tmp_path: Path,
) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0)
    ollama.has_loaded("a:1b")
    ollama.answer_seconds = 2.0
    slow = {"swap_brake": {"min_spacing_seconds": 30.0, "bucket_capacity": 1000.0}}
    with (
        broker_for(ollama, scheduler=slow, proxy={"queue_timeout_seconds": 1.0}) as broker,
        ThreadPoolExecutor(2) as pool,
    ):
        answers = list(pool.map(broker.ask, ["a:1b"] * 2))
        late = next(answer for answer in answers if answer.status_code == 504)
        assert "load" not in late.json()["error"]


def test_control_a_model_that_stays_is_not_swapped_again(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0)
    with broker_for(ollama, scheduler=SPACED) as broker:
        for _ in range(5):
            assert broker.ask("a:1b").status_code == 200
        assert len(ollama.loads) == broker.swaps() == 1


# ── The pause between swaps ─────────────────────────────────────────────

NO_BRAKE = {"swap_brake": {"enabled": False}}


@pytest.mark.parametrize(
    "settings",
    [
        {"cooldown_seconds": 1.2, "swap_rate_warn_threshold": 100,
         "swap_rate_critical_threshold": 100},
        {"swap_rate_warn_cooldown_seconds": 1.2, "swap_rate_warn_threshold": 1,
         "swap_rate_critical_threshold": 100},
        {"swap_rate_critical_cooldown_seconds": 1.2, "swap_rate_critical_threshold": 1},
        {"cooldown_seconds": 1.2, "swap_rate_warn_threshold": 1},
    ],
    ids=["cooldown_seconds", "at the warn rate", "at the critical rate",
         "a shorter figure at the warn rate"],
)
def test_the_configured_pause_between_swaps_is_kept(
    settings: dict[str, float], tmp_path: Path,
) -> None:
    """The limit was worked out, logged and shown, and then not used."""
    ollama = Ollama(tmp_path, a__1b=12.0, b__1b=12.5)  # one of them fits, not both
    with broker_for(ollama, scheduler={**NO_BRAKE, **settings}) as broker:
        for model in ("a:1b", "b:1b", "a:1b", "b:1b"):
            assert broker.ask(model).status_code == 200
    assert len(ollama.loads) == 4
    assert min(ollama.gaps()) >= 1.15, ollama.gaps()


def test_the_pause_starts_when_the_load_is_over(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, a__1b=12.0, b__1b=12.5)
    ollama.load_seconds = 1.0
    with broker_for(ollama, scheduler={**NO_BRAKE, "cooldown_seconds": 0.8}) as broker:
        for model in ("a:1b", "b:1b"):
            assert broker.ask(model).status_code == 200
    assert min(ollama.gaps()) >= 1.75, ollama.gaps()


def test_a_preload_by_hand_keeps_the_pause_and_starts_one(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, a__1b=2.0, b__1b=2.0, c__1b=2.0)
    with broker_for(ollama, scheduler={**NO_BRAKE, "cooldown_seconds": 1.2}) as broker:
        assert broker.ask("a:1b").status_code == 200
        early = broker.http.post("/broker/preload", json={"model": "b:1b"})
        assert early.status_code == 503
        assert early.json()["reason_code"] == "swap_brake_stall"
        assert 1 <= int(early.headers["Retry-After"]) <= 2
        time.sleep(1.2)
        assert broker.http.post("/broker/preload", json={"model": "b:1b"}).status_code == 200
        assert broker.ask("c:1b").status_code == 200
    assert [name for _, name in ollama.loads] == ["a:1b", "b:1b", "c:1b"]
    assert min(ollama.gaps()) >= 1.15, ollama.gaps()
