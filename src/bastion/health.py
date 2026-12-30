"""GPU health: the reading, and the one gate that decides on it.

Delegates to the configured GPU backend (see :mod:`bastion.gpu`).

A failed reading is not a safe one (ADR-014). Every path that sends work to the
card asks this module: the scheduler tick, the check before a model swap, a
preload, an agent's batch, and the proxy for requests that skip the scheduler.

* A model **load** is refused on any failed reading.
* All other work is **paused** once two readings in a row have failed, at least
  :data:`_CONFIRM_SECONDS` apart. One flaky reading is forgiven.
  Until then the scheduler sends at most one more request.
* The first good reading ends the pause, and any operator resume with it.
* While requests wait, the scheduler reads the card about once a second and uses a
  younger reading again (:func:`reading_to_reuse`). A swap takes one of its own before
  it loads. A request that makes Ollama load a loaded model anew, for another context
  size, gets no such reading: the broker does not see that load.
* An operator resume, or ``gpu.hardware_gate_fail_mode: open``, lets work
  through blind. The state is still reported as unknown.
* A host with no GPU tooling is ``unmonitored`` and never paused.
* While the card is too hot or over its power limit, the scheduler holds its work,
  and a request that skips the scheduler is refused (:func:`gpu_limit_reason`).

The state here is module-level because the GPU backend is: one broker process
watches one card.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable

from bastion.gpu import get_backend
from bastion.metrics import (
    update_gpu_power_cap_watts,
    update_gpu_power_watts,
    update_gpu_temperature,
)
from bastion.models import GPUConfig, GPUReading, GPUStatus

logger = logging.getLogger(__name__)

# How far apart two failed readings must be to count as two. Several loops read the
# card, so without this one short glitch could count twice.
_CONFIRM_SECONDS = 1.0

# How long one reading serves the scheduler, which looks at its queue ten times a
# second. No longer than the time between two failures: the reading that confirms a
# loss would come late.
_REUSE_SECONDS = _CONFIRM_SECONDS

# On top of twice the query's time limit, how long a failed reading may stand in
# for a new one on a status page. The snapshot loop normally renews it in seconds.
_DISPLAY_SLACK_SECONDS = 10.0

# On top of four times the query's time limit, how long a reading over the limits
# counts when nobody renews it. A card that hangs while it is hot has to be found
# unreadable before that, by whichever loop still runs. Only a broker whose loops are
# all stuck gets here, and it must not turn requests away for ever.
_LIMIT_HOLDS_SECONDS = 60.0

# Every refusal because of an unreadable card starts with this, so a caller that
# only gets text back can tell it from "no room" and not free memory over it.
GPU_UNREADABLE_PREFIX = "The GPU can't be read"

_monotonic = time.monotonic  # patched in tests


class GPUUnreadableError(ValueError):
    """A load was refused because the card can't be read, not for lack of room."""


# The current run of failed readings: when it began, its latest cause, and
# whether a second failure came far enough after the first.
_failing_since: float | None = None
_failing_noted_at: float = 0.0
_failing_cause: str | None = None
_failing_confirmed: bool = False
_default_timeout_seconds: float = 5

# The latest reading that did not fail, and when it was noted.
_last_good: GPUStatus | None = None
_last_good_at: float = 0.0


def _no_override() -> bool:
    return False


def _nobody_listens() -> None:
    return None


_blind_override: Callable[[], bool] = _no_override
_on_readable: Callable[[], None] = _nobody_listens
_catch_up: Callable[[GPUStatus], None] | None = None


def reset_gpu_readings() -> None:
    """Forget every reading, the override and the time limit (tests, embedders)."""
    global _failing_since, _failing_cause, _failing_confirmed, _last_good
    global _blind_override, _on_readable, _catch_up, _default_timeout_seconds
    _failing_since = _failing_cause = None
    _last_good = None
    _catch_up = None
    _failing_confirmed = False
    _blind_override = _no_override
    _on_readable = _nobody_listens
    _default_timeout_seconds = 5


def set_blind_override(active: Callable[[], bool]) -> None:
    """Register the callable that says whether an operator chose to run blind."""
    global _blind_override
    _blind_override = active


def set_readable_hook(hook: Callable[[], None]) -> None:
    """Register what to call on every reading that did not fail.

    An operator's resume ends here. Left to the watchdog's own check, ten seconds
    apart, a card could come back and go again unseen, and the second loss would
    run on the resume given for the first.
    """
    global _on_readable
    _on_readable = hook


def set_catch_up_hook(hook: Callable[[GPUStatus], None] | None) -> None:
    """Register what start-up could not do while the card was unreadable.

    :func:`note_gpu_reading` hands it every good reading, the watchdog's too, so
    nothing is judged on a figure that was only assumed. It must not wait for
    anything: the reading would be old by the time it is used. ``None`` removes it.
    """
    global _catch_up
    _catch_up = hook


def set_query_timeout(seconds: float) -> None:
    """Set the time limit used by callers that hold no config.

    All readings must share one limit. On a slow host a shorter one here would
    call a card unreadable that the scheduler and the watchdog can read.
    """
    global _default_timeout_seconds
    _default_timeout_seconds = seconds


async def query_gpu_status(timeout_seconds: float | None = None) -> GPUStatus:
    """Query all GPU metrics via the configured backend, and note the outcome.

    Returns a :class:`GPUStatus` with whatever fields are available; its
    ``reading`` tells a failed query from a host that has nothing to report.
    """
    timeout = _default_timeout_seconds if timeout_seconds is None else timeout_seconds
    status = await get_backend().query_status(timeout)
    note_gpu_reading(status)
    return status


def note_gpu_reading(status: GPUStatus) -> None:
    """Record one reading's outcome. Noting the same reading twice is harmless."""
    global _failing_since, _failing_noted_at, _failing_cause, _failing_confirmed
    global _last_good, _last_good_at
    if status.reading is not GPUReading.UNKNOWN:
        _last_good, _last_good_at = status, _monotonic()
        if _failing_confirmed:
            logger.warning("The GPU can be read again; new work resumes")
        _failing_since = _failing_cause = None
        _failing_confirmed = False
        _on_readable()
        if status.reading is GPUReading.OK and _catch_up is not None:
            _catch_up(status)
        return
    now = _monotonic()
    _failing_noted_at = now
    _failing_cause = status.reading_error or "the query failed"
    if _failing_since is None:
        _failing_since = now
    elif not _failing_confirmed and now - _failing_since >= _CONFIRM_SECONDS:
        _failing_confirmed = True
        logger.error("%s: %s. New work is paused", GPU_UNREADABLE_PREFIX, _failing_cause)


def latest_reading() -> GPUStatus | None:
    """The latest reading, whoever took it, or ``None`` when it failed."""
    return _last_good if _failing_since is None else None


def unreadable_cause() -> str | None:
    """Why the latest reading failed, or ``None`` when it did not."""
    return _failing_cause


def forgiven_failure_run(config: GPUConfig) -> float | None:
    """When the current run of failures began, while it is still being forgiven.

    ``None`` when the card reads well, when the failure is confirmed, or when work
    may run blind anyway. The caller lets one request through per run (ADR-014).
    """
    if _failing_confirmed or _blind_permission(config) is not None:
        return None
    return _failing_since


def reading_to_reuse() -> GPUStatus | None:
    """The latest reading, whoever took it, while it is under a second old; else ``None``.

    For the scheduler, so that waiting requests do not start nvidia-smi ten times a
    second. It decides whether work may go on, and never whether a swap may load a model.

    A failure that is still being forgiven ages from the start of its run. Otherwise a
    second failure noted in between, too early to count, would put off the one that does.
    """
    if _failing_cause is None:
        status, noted_at = _last_good, _last_good_at
    else:
        status = GPUStatus(reading=GPUReading.UNKNOWN, reading_error=_failing_cause)
        forgiven_since = None if _failing_confirmed else _failing_since
        noted_at = _failing_noted_at if forgiven_since is None else forgiven_since
    return status if _monotonic() - noted_at < _REUSE_SECONDS else None


def recent_failure(config: GPUConfig) -> GPUStatus | None:
    """The latest reading, if it failed not long ago; else ``None``: ask the card.

    For a page someone is waiting for. A hung nvidia-smi takes its whole time
    limit, longer than the dashboard waits, and the page would then look dead at
    the moment the card is.
    """
    if _failing_cause is None:
        return None
    age = _monotonic() - _failing_noted_at
    if age > 2 * config.nvidia_smi_timeout_seconds + _DISPLAY_SLACK_SECONDS:
        return None
    return GPUStatus(
        reading=GPUReading.UNKNOWN, reading_error=_failing_cause, gpu_index=config.index,
    )


def blind_override_active() -> bool:
    """True while an operator resume lets work through without readings."""
    return _blind_override()


def _blind_permission(config: GPUConfig) -> str | None:
    """What lets work through on an unreadable card, or ``None``."""
    if config.hardware_gate_fail_mode == "open":
        return "gpu.hardware_gate_fail_mode is open"
    if blind_override_active():
        return "an operator resumed scheduling"
    return None


def gpu_load_refusal(config: GPUConfig, status: GPUStatus) -> str | None:
    """Why a model load must not go ahead on this reading, or ``None``.

    One failed reading is enough: a load is the riskiest thing to do blind.
    """
    if status.reading is not GPUReading.UNKNOWN or _blind_permission(config) is not None:
        return None
    return f"{GPU_UNREADABLE_PREFIX}: {status.reading_error or 'the query failed'}"


def load_block_reason(config: GPUConfig) -> str | None:
    """Like :func:`gpu_load_refusal`, from readings already taken."""
    if _failing_cause is None:
        return None
    return gpu_load_refusal(
        config, GPUStatus(reading=GPUReading.UNKNOWN, reading_error=_failing_cause),
    )


def gpu_block_reason(config: GPUConfig) -> str | None:
    """Why new work must not go to the card now, from readings already taken.

    For a caller that must not start a query of its own, such as the proxy. The
    broker's snapshot loop reads the card every two seconds, busy or idle.
    """
    if not _failing_confirmed or _blind_permission(config) is not None:
        return None
    return f"{GPU_UNREADABLE_PREFIX}: {_failing_cause}"


def gpu_limit_reason(config: GPUConfig, *, heat_only: bool = False) -> str | None:
    """Why the card has to rest now, too hot or over its power limit, or ``None``.

    For work that skips the scheduler, which holds its own for the same reasons, and for
    a swap between two unloads. Like :func:`gpu_block_reason` it judges a reading already
    taken. Once the card is known to be unreadable that function decides alone: an
    operator who lets work run blind is not held to a reading from before.

    *heat_only* leaves power out, for work that can wait in the queue: high power is
    often gone a second later, and heat is not.

    Memory is not judged. A nearly full card may well be full of the model asked for.
    """
    if _last_good is None or _failing_confirmed:
        return None
    if _monotonic() - _last_good_at > 4 * config.nvidia_smi_timeout_seconds + _LIMIT_HOLDS_SECONDS:
        return None
    return _last_good.too_hot(config) if heat_only else _last_good.over_limit(config)


def publish_gpu_gauges(status: GPUStatus) -> None:
    """Publish temperature and power, and blank them when the card can't be read.

    A gauge left alone keeps its last value, which would show a healthy
    temperature for as long as the card is gone. A host that reports no value at
    all publishes nothing, rather than a misleading 0.
    """
    blank = math.nan if status.reading is GPUReading.UNKNOWN else None
    temperature = blank if status.temperature_c is None else status.temperature_c
    power = blank if status.power_draw_watts is None else status.power_draw_watts
    if temperature is not None:
        update_gpu_temperature(temperature)
    if power is not None:
        update_gpu_power_watts(power)


async def check_gpu_safe(config: GPUConfig, *, for_load: bool = False) -> tuple[bool, str]:
    """Check if GPU is within safe operating limits.

    Returns
    -------
    tuple[bool, str]
        (is_safe, reason). If unsafe, reason explains why.
    """
    is_safe, reason, _status = await check_gpu_safe_status(config, for_load=for_load)
    return is_safe, reason


async def check_gpu_safe_status(
    config: GPUConfig, *, for_load: bool = False, status: GPUStatus | None = None,
) -> tuple[bool, str, GPUStatus]:
    """Like :func:`check_gpu_safe` but also returns the fetched ``GPUStatus``.

    Lets a caller reuse the already-fetched status — e.g. the strain governor's
    power-aware accounting reads ``status.power_draw_watts`` from here instead
    of issuing a backend query of its own.

    With ``for_load`` one failed reading is enough to refuse. When work goes on
    without a reading, the reason says so instead of ``"OK"``. A *status* already
    at hand is judged as it is, with no new query.
    """
    if status is None:
        status = await query_gpu_status(config.nvidia_smi_timeout_seconds)
        note_gpu_reading(status)

    # The die temperature and power draw are already in hand (spec 5.1 row 357,
    # F6): a power spike of a few milliseconds is unobservable in-band, so no new sensor and no
    # faster polling. The cap is a static config value, always publishable.
    publish_gpu_gauges(status)
    update_gpu_power_cap_watts(config.max_power_watts)

    if status.reading is GPUReading.UNKNOWN:
        cause = f"{GPU_UNREADABLE_PREFIX}: {_failing_cause}"
        permission = _blind_permission(config)
        if permission is not None:
            return True, f"{cause}; running without readings because {permission}", status
        if for_load or _failing_confirmed:
            return False, cause, status
        return True, f"{cause} (first failure; a second one pauses new work)", status

    over = status.over_limit(config)
    if over is not None:
        return False, over, status

    # A full card is no reason to hold work. A model that is loaded needs no more room,
    # and while its work was held it stayed there and kept the card full. A load has to
    # find its size and a margin free (:meth:`VRAMManager.reserve`).
    return True, "OK", status


async def get_vram_free_gb() -> float | None:
    """Query free VRAM in GB. Returns None if GPU backend unavailable."""
    status = await query_gpu_status()
    if status.vram_free_mb is not None:
        return status.vram_free_mb / 1024.0
    return None
