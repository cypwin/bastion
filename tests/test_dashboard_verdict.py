"""The top line answers one question: does work flow, and if not, why?

It used to show the scheduler's own state, which stays "running" while the card can't be
read. So on the worst day the brightest line on the screen was green.
"""

from __future__ import annotations

from typing import Any

import pytest

from bastion.dashboard.panels_broker import stall_text
from bastion.dashboard.verdict import ABOUT_CARD, ABOUT_HEAT, Verdict, judge, no_broker

LOST = "The GPU can't be read: Unable to determine the device handle: Unknown Error"
BIG, SMALL = "qwen3.8:27b", "granite4.2:8b"


def status(**over: Any) -> dict[str, Any]:
    return {
        "state": "running", "queue_depth": 0, "gpu_state": "ok", "gpu_is_safe": True,
        "vram_state": "ok", "loaded_models": [{"name": BIG}, {"name": SMALL}],
        "circuit_breaker": {"state": "closed"}, "brake_state": "closed", **over,
    }


def health(**over: Any) -> dict[str, Any]:
    return {
        "healthy": True, "reason": "OK", "gpu_state": "ok", "scheduler_running": True,
        "scheduler_state": "running", "circuit": "closed", **over,
    }


def waiting(code: str, detail: str = "", **over: Any) -> Verdict:
    queue = {"stall_reason": code, "stall_detail": detail, "inflight": over.pop("inflight", {})}
    return judge(status(**{"queue_depth": 3, **over}), queue, health())


# ── stopped ─────────────────────────────────────────────────────────────


def test_a_lost_card_is_stopped_whatever_the_scheduler_calls_itself() -> None:
    told = judge(
        status(gpu_state="unknown", gpu_is_safe=None, queue_depth=5),
        {"stall_reason": "gpu_unknown", "stall_detail": LOST},
        health(healthy=False, reason=LOST, gpu_state="unknown"),
    )
    assert (told.word, told.reason, told.about) == ("STOPPED", LOST, ABOUT_CARD)
    assert "green" not in told.style


@pytest.mark.parametrize(("temp", "reason", "about"), [
    (84, "GPU temperature 84\u00b0C exceeds limit 83\u00b0C", ABOUT_HEAT),
    # Not about heat, so an alert that the card is nearly too hot stays on the screen.
    (80, "GPU power 460.0W exceeds limit 450.0W", ""),
])
def test_a_card_over_its_limit_is_stopped_with_figure_and_limit(
    temp: int, reason: str, about: str,
) -> None:
    card = status(gpu_is_safe=False, gpu={"temperature_c": temp}, max_temperature_c=83)
    told = judge(card, {}, health(healthy=False, reason=reason))
    assert (told.word, told.reason, told.about) == ("STOPPED", reason, about)


def test_a_drain_is_stopped_and_says_who_asked() -> None:
    reason = "draining: operator request (POST /broker/drain)"
    told = judge(status(state="draining"), {}, health(healthy=False, reason=reason))
    assert (told.word, told.reason) == ("STOPPED", reason)


@pytest.mark.parametrize(("over", "words"), [
    ({"vram_state": "unknown", "loaded_models": []}, "Ollama is not answering"),
    ({"circuit_breaker": {"state": "open"}}, "circuit breaker"),
])
def test_without_ollama_it_is_stopped(over: dict[str, Any], words: str) -> None:
    told = judge(status(**over), {}, health())
    assert told.word == "STOPPED" and words in told.reason


def test_a_drained_broker_of_an_older_release_is_stopped() -> None:
    """There "healthy" speaks of the card alone and stays true while the broker drains."""
    told = judge(status(state="draining"), {}, {
        "healthy": True, "reason": "OK", "gpu": {"temperature_c": 50}, "scheduler_running": True,
    })
    assert told.word == "STOPPED" and "draining" in told.reason


@pytest.mark.parametrize("over", [
    {"gpu_state": "unknown", "gpu_is_safe": None, "gpu_state_reason": "Unknown Error"},
    {"gpu": {"temperature_c": 95}, "max_temperature_c": 83},
])
def test_only_what_the_reason_tells_is_left_out_of_the_alerts(over: dict[str, Any]) -> None:
    """The two answers may differ: the broker looked at the card once for each."""
    reason = "draining: operator request (POST /broker/drain)"
    told = judge(status(state="draining", **over), {}, health(healthy=False, reason=reason))
    assert (told.word, told.reason, told.about) == ("STOPPED", reason, "")


def test_a_scheduler_that_does_not_run_is_stopped() -> None:
    assert judge(status(), {}, health(scheduler_running=False)).word == "STOPPED"


@pytest.mark.parametrize(("over", "words"), [
    ({"gpu_state": "unknown", "gpu_is_safe": None, "gpu_state_reason": "Unknown Error"},
     "Unknown Error"),
    ({"gpu_is_safe": False}, "safety limit"),
    ({"state": "draining"}, "drain"),
])
def test_the_status_alone_is_enough_to_say_stopped(over: dict[str, Any], words: str) -> None:
    """``/broker/health`` may fail for a moment while ``/broker/status`` answers."""
    told = judge(status(**over), {}, {})
    assert told.word == "STOPPED" and words in told.reason


def test_control_work_that_runs_blind_by_choice_is_not_called_stopped() -> None:
    told = judge(
        status(gpu_state="unknown", gpu_is_safe=None), {"inflight": {BIG: 1}},
        health(reason=f"{LOST}; running without readings because of the setting",
               gpu_state="unknown"),
    )
    assert told.word == "WORKING"


# ── waiting ─────────────────────────────────────────────────────────────


def test_waiting_gives_the_brokers_own_sentence_how_many_and_how_long() -> None:
    sentence = f"{SMALL} needs 8.1 GB; the memory budget has 0.1 GB left"
    told = waiting("budget_full", sentence, inflight={BIG: 1}, stall_duration_seconds=48.3)
    assert told.word == "WAITING"
    assert sentence in told.reason and "3 requests" in told.reason and "48s" in told.reason


@pytest.mark.parametrize(("code", "detail", "words"), [
    ("non_resident_models", "models=['a:1b', 'b:2b']", "next model can't load yet: a:1b, b:2b"),
    ("swap_cooldown", "1.3s remaining", "pause between model loads (1.3s remaining)"),
    ("strain_pacing", "", "short rest for the card"),
    ("brand_new_code", "", "brand_new_code"),
])
def test_details_made_for_a_log_become_words(code: str, detail: str, words: str) -> None:
    told = waiting(code, detail)
    assert told.word == "WAITING" and told.reason.startswith(words)
    assert "models=" not in told.reason and "['" not in told.reason


@pytest.mark.parametrize("brake", [
    {"brake_state": "closed", "brake_holding": True, "brake_hold_remaining_s": 43.2},
    {"brake_state": "open", "cooloff_remaining_s": 43.2},  # an older broker
])
def test_a_swap_brake_is_named_as_what_holds_a_load(brake: dict[str, Any]) -> None:
    told = waiting("non_resident_models", "models=['a:1b']", **brake)
    assert told.word == "WAITING"
    assert "swap brake" in told.reason and "43s" in told.reason and "a:1b" in told.reason


def test_a_brake_released_by_hand_is_not_what_holds_a_load() -> None:
    told = waiting(
        "non_resident_models", "models=['a:1b']", brake_state="open", cooloff_remaining_s=43.2,
        brake_holding=False, force_release_active=True, force_release_remaining_s=60.0,
    )
    assert told.reason.startswith("next model can't load yet: a:1b")


def test_a_long_rest_is_waiting_even_with_an_empty_queue() -> None:
    """New requests are refused meanwhile, so nothing would show up in the queue."""
    told = judge(status(strain_governor={"level_name": "cooldown", "cooling_for_seconds": 4.2}),
                 {}, health())
    assert told.word == "WAITING" and "4s" in told.reason


def test_a_long_rest_says_how_many_wait_for_its_end() -> None:
    told = waiting("strain_cooldown", queue_depth=7,
                   strain_governor={"level_name": "cooldown", "cooling_for_seconds": 4.2})
    assert told.word == "WAITING" and "4s left; 7 requests wait" in told.reason


def test_three_models_at_once_are_not_all_listed() -> None:
    told = judge(status(loaded_models=[{"name": n} for n in "abc"]),
                 {"inflight": {"a": 1, "b": 2, "c": 1}}, health())
    assert told.reason == "a, b (2) and 1 more are answering"


def test_requests_that_wait_while_nothing_runs_are_waiting() -> None:
    assert waiting("all_models_inflight", inflight={}).word == "WAITING"


# ── working ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", ["all_models_inflight", "at_max_concurrent"])
def test_a_queue_behind_a_running_answer_is_work_that_flows(code: str) -> None:
    told = waiting(code, "inflight=1/3", inflight={BIG: 1})
    assert told.word == "WORKING"
    assert f"{BIG} is answering" in told.reason and "3 more wait" in told.reason


def test_two_models_at_once() -> None:
    told = judge(status(), {"inflight": {BIG: 2, SMALL: 1}}, health())
    assert told.reason == f"{BIG} (2) and {SMALL} are answering"


def test_a_model_that_is_still_loading_is_not_called_answering() -> None:
    """The scheduler waits for the load, so its last reason to wait is an old one."""
    told = waiting("swap_cooldown", "0.2s remaining", inflight={"new:7b": 1})
    assert told.word == "WORKING"
    assert "loading new:7b" in told.reason and "answering" not in told.reason


def test_an_idle_broker_is_ready() -> None:
    told = judge(status(), {}, health())
    assert told.word == "WORKING" and "ready" in told.reason


@pytest.mark.parametrize(("waits", "words"), [
    (1, "1 request is about to start"), (2, "2 requests are about to start"),
])
def test_requests_on_their_way_in(waits: int, words: str) -> None:
    assert judge(status(queue_depth=waits), {}, health()).reason == words


def test_a_reason_from_an_emptied_queue_is_not_told() -> None:
    """The scheduler keeps its last stall reason when the queue empties."""
    told = judge(status(), {"stall_reason": "budget_full", "stall_detail": "x"}, health())
    assert told.word == "WORKING" and "x" not in told.reason


# ── no broker ───────────────────────────────────────────────────────────


def test_no_broker_names_the_address_and_the_cause() -> None:
    told = no_broker("http://h:11434", ("NO BROKER", "connection refused"), 3)
    assert told.word == "NO BROKER"
    assert told.reason == "http://h:11434: connection refused (3 failures)"


def test_before_the_first_answer_nothing_is_claimed() -> None:
    told = no_broker("http://h:11434", None, 0)
    assert told.word == "NO BROKER" and "no answer yet" in told.reason


# ── the shape ───────────────────────────────────────────────────────────


def test_each_word_has_a_shape_of_its_own() -> None:
    """The line has to work without colour."""
    told = [
        judge(status(), {}, health()),
        waiting("strain_pacing"),
        judge(status(state="draining"), {}, {}),
        no_broker("u", None, 0),
    ]
    assert len({one.word for one in told}) == len({one.shape for one in told}) == 4


def test_an_odd_answer_breaks_nothing() -> None:
    """Something else may listen on the port."""
    judge({"state": "running", "queue_depth": "x", "loaded_models": None, "circuit_breaker": []},
          {"inflight": [], "stall_reason": None}, {"healthy": None})


@pytest.mark.parametrize("answer", [{}, {"status": "ok"}, {"state": None}])
def test_an_answer_without_a_state_is_not_called_work(answer: dict[str, Any]) -> None:
    told = judge(answer, {}, {})
    assert told.word == "NO BROKER" and "not a BASTION broker" in told.reason


def test_the_words_for_a_code_are_the_queue_panels_words() -> None:
    assert waiting("strain_pacing").reason.startswith(stall_text("strain_pacing"))
