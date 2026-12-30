"""One judgement for the top line: does work flow, and if not, why?

The scheduler's own state is "running" also while the card can't be read, so it can't
answer that. ``/broker/health`` can: it runs the scheduler's safety check and gives the
reason in words. For work that only waits, ``/broker/queue`` names what it waits for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from bastion.dashboard.helpers import figure, format_countdown, name_list, over
from bastion.dashboard.panels_broker import (
    brake_holds,
    brake_text,
    refused_models,
    stall_text,
)
from bastion.health import GPU_UNREADABLE_PREFIX
from bastion.modelname import model_key

# What a verdict is about. The alert on the same thing would repeat it one line lower.
ABOUT_BROKER = "broker"
ABOUT_CARD = "card"
ABOUT_HEAT = "heat"

# A queue behind a running answer is work that flows.
_BEHIND_AN_ANSWER = frozenset({"all_models_inflight", "at_max_concurrent"})
# For these the broker's detail is a sentence of its own. For others it is made for the log.
_SENTENCES = frozenset({"budget_full", "card_full", "gpu_unknown", "gpu_unsafe"})
_ALARM = "bold white on #a01c2c"  # darker than the terminal's red, which is hard to read on
_GONE = "\u2715"
# A wait shorter than this is not worth a figure that changes with every look.
_WORTH_TELLING_S = 2.0


@dataclass(frozen=True)
class Verdict:
    """A word, a shape and a colour, so that the line also works without colour."""

    word: str
    reason: str
    shape: str
    style: str
    about: str = ""


def _working(reason: str) -> Verdict:
    return Verdict("WORKING", reason, "\u25cf", "bold black on green")


def _waiting(reason: str) -> Verdict:
    return Verdict("WAITING", reason, "\u25b2", "bold black on yellow")


def _stopped(reason: str, status: dict[str, Any] | None = None) -> Verdict:
    """It is *about* what the reason tells, no more: the broker may name a drain and leave
    out that the card is lost, and then the alert on the card has to stay."""
    about, status = "", status or {}
    if status.get("gpu_state") == "unknown" and GPU_UNREADABLE_PREFIX in reason:
        about = ABOUT_CARD
    elif _too_hot(status) and "temperature" in reason:
        about = ABOUT_HEAT
    return Verdict("STOPPED", reason, "\u25a0", _ALARM, about)


def no_broker(url: str, failure: tuple[str, str] | None, failures: int) -> Verdict:
    """Nobody answers at *url*, or not the way a broker does.

    *failure* is the label and cause from :func:`bastion.dashboard.client.describe_failure`.
    """
    label, cause = failure or ("NO BROKER", "no answer yet")
    reason = ": ".join(part for part in (url, cause) if part)
    if failures > 0:
        reason += f" ({failures} {'failure' if failures == 1 else 'failures'})"
    return Verdict(label, reason, _GONE, _ALARM, ABOUT_BROKER)


def judge(
    status: dict[str, Any], queue: dict[str, Any] | None = None,
    health: dict[str, Any] | None = None,
) -> Verdict:
    """What the broker's answers to ``/broker/status``, ``queue`` and ``health`` add up to.

    STOPPED: no new work is taken on until something changes. WAITING: work is held back, and
    goes on by itself. WORKING: anything else, an idle broker included.
    """
    if not isinstance(status.get("state"), str):
        # Every broker sends its state. Nothing may be concluded from what this one leaves out.
        cause = "something answers there, but it is not a BASTION broker"
        return Verdict("NO BROKER", cause, _GONE, _ALARM)
    queue, health = queue or {}, health or {}
    return _why_stopped(status, health) or _flow(status, queue)


def _why_stopped(status: dict[str, Any], health: dict[str, Any]) -> Verdict | None:
    if health.get("scheduler_running") is False:
        return _stopped("the scheduler is not running")
    if health.get("healthy") is False:
        return _stopped(str(health.get("reason") or "the broker gives no reason"), status)
    if status["state"] != "running":
        # An older broker calls itself healthy meanwhile, as it speaks of the card alone.
        return _stopped(f"{status['state']}: no new requests are taken")
    if "healthy" not in health:
        # No answer from /broker/health this time. The status knows less, but enough.
        if status.get("gpu_state") == "unknown":
            cause = status.get("gpu_state_reason") or "no reason given"
            return _stopped(f"{GPU_UNREADABLE_PREFIX}: {cause}", status)
        if status.get("gpu_is_safe") is False:
            return _stopped(stall_text("gpu_unsafe"))
    if status.get("vram_state") == "unknown":
        return _stopped(stall_text("tracker_state_unknown"))
    breaker = status.get("circuit_breaker")
    if isinstance(breaker, dict) and breaker.get("state") == "open":
        return _stopped("Ollama kept failing, so requests are refused (circuit breaker open)")
    return None


def _too_hot(status: dict[str, Any]) -> bool:
    gpu = status.get("gpu") or {}
    return over(gpu.get("temperature_c"), status.get("max_temperature_c"))


def _flow(status: dict[str, Any], queue: dict[str, Any]) -> Verdict:
    waits = int(figure(status.get("queue_depth")) or 0)
    many = "1 request waits" if waits == 1 else f"{waits} requests wait"
    rest = figure((status.get("strain_governor") or {}).get("cooling_for_seconds")) or 0.0
    if rest > 0:
        reason = f"{stall_text('strain_cooldown')}, {format_countdown(rest)} left"
        return _waiting(f"{reason}; {many}" if waits else reason)

    counts = queue.get("inflight") or status.get("inflight_models") or {}
    running = dict(counts) if isinstance(counts, dict) else {}
    loaded = {model_key(str(m.get("name"))) for m in status.get("loaded_models") or []}
    loading = [name for name in running if model_key(name) not in loaded]

    # The scheduler keeps its last reason when the queue empties, and while a model loads.
    code = queue.get("stall_reason") or status.get("stall_reason") or ""
    held = code not in _BEHIND_AN_ANSWER or not running
    if waits and code and held and not loading:
        detail = str(queue.get("stall_detail") or "")
        reason = f"{_sentence(code, detail, status)}; {many}"
        lasted = figure(status.get("stall_duration_seconds")) or 0.0
        if lasted >= _WORTH_TELLING_S:
            reason += f", {format_countdown(lasted)} so far"
        return _waiting(reason)

    parts = []
    if answering := [name for name in running if name not in loading]:
        names = [f"{one} ({running[one]})" if running[one] != 1 else one for one in answering]
        are = "is" if len(names) == 1 else "are"
        parts.append(f"{name_list(names, last=' and ')} {are} answering")
    if loading:
        parts.append(f"loading {name_list(loading, last=' and ')}")
    if waits and running:
        parts.append(f"{waits} more {'waits' if waits == 1 else 'wait'}")
    elif waits:
        parts.append("1 request is about to start" if waits == 1
                     else f"{waits} requests are about to start")
    return _working("; ".join(parts) or "ready, nothing to do")


def _sentence(code: str, detail: str, status: dict[str, Any]) -> str:
    """What holds the work back, in the broker's own sentence where it has one."""
    if code in _SENTENCES and detail:
        return detail
    words = stall_text(code)
    if code == "swap_cooldown" and brake_holds(status):
        # The scheduler's own pause keeps nothing from loading, and its time is not the brake's.
        return f"the swap brake {brake_text(status)[0]}"
    if detail.startswith("models="):
        names = re.findall(r"'([^']+)'", detail)
        refused = {model_key(name) for name in refused_models(status)}
        if brake_holds(status):
            words = f"the swap brake {brake_text(status)[0]}"
        elif shut_out := [name for name in names if model_key(name) in refused]:
            return f"the swap brake refuses to load {name_list(shut_out)} for now"
        return f"{words}: {name_list(names)}"
    if detail and "=" not in detail:
        return f"{words} ({detail})"
    return words
