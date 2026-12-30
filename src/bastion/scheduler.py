"""Scheduling loop — picks requests from the affinity queue and manages model transitions.

The scheduler is the brain of BASTION. It runs as an asyncio background task,
continuously checking the queue for work and deciding:
  1. Which request to serve next (highest effective priority with affinity bonus)
  2. Whether a model swap is needed (and safe to perform)
  3. When to enforce cooldown between transitions

Design rationale:
  - One machine rebooted hard while models were swapped fast. The cause is not known
    (docs/crash-prevention.md), so the limits here are a cautious guess
  - Cooldown of 2s between swaps reduces cycle rate from ~25/min to ~20/min
  - Model affinity drains same-model requests before swapping, reducing total swaps
  - GPU health gating pauses scheduling when temperature/power are unsafe
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from collections import deque
from collections.abc import Callable, Collection
from typing import Any, NamedTuple

from bastion import audit
from bastion.health import (  # noqa: F401
    GPU_UNREADABLE_PREFIX,
    GPUUnreadableError,
    check_gpu_safe,
    check_gpu_safe_status,
    forgiven_failure_run,
    gpu_limit_reason,
    latest_reading,
    load_block_reason,
    query_gpu_status,
    reading_to_reuse,
)
from bastion.metrics import (
    record_cooldown_wait,
    record_model_swap,
    record_model_swap_duration,
    record_queue_wait,
    record_swap_brake_engaged,
    set_concurrent_requests_active,
    update_strain_governor_state,
    update_swap_brake_force_active,
    update_swap_brake_state,
    update_swap_rate_per_min,
)
from bastion.modelname import canonical_model_name, model_key
from bastion.models import (
    BrokerConfig,
    GPUReading,
    GPUStatus,
    LoadedModel,
    QueuedRequest,
    StrainGovernorConfig,
    steady_time,
)
from bastion.queue import AffinityQueue
from bastion.swapbrake import BrakeState, SwapBrake
from bastion.vram import (
    NEEDS_MORE_THAN_BUDGET,
    VRAM_STATE_UNKNOWN_REASON,
    NoVRAMFigureError,
    VRAMManager,
    VRAMReservation,
    VRAMTracker,
    registry_lookup,
)
from bastion.watchdog import notify_watchdog, watchdog_interval_seconds

logger = logging.getLogger(__name__)

# S4 — queued-work tiering ceilings (scheduler-local; distinct from the proxy's
# queue_timeout_seconds 504 bound). Conservative floors for an unknown card.
_LATCH_WARN_INTERVAL_SECONDS = 30.0      # F4 — throttled WARNING heartbeat while latched

# ADR-014 — how soon to read an unreadable card again. Short, so one flaky
# reading costs waiting requests about a second.
_GPU_UNKNOWN_RETRY_SECONDS = 1.0
_GPU_STALLS = frozenset({"gpu_unknown", "gpu_unsafe"})

# Measured sizes leave out some of what an unload gives back, so a model that
# seems to miss by this much still gets its try.
_ROOM_SLACK_GB = 1.0
# Sizes are sums of floats; a model that fits to the byte must not miss by a rounding.
_ROUNDING_GB = 0.001
# How long a model that nothing could make room for is passed over in the pick.
_NO_ROOM_RETRY_SECONDS = 5.0
# A note about missing room is renewed at every try. Older than this, something
# else holds the model back and the note would name the wrong reason.
_NO_ROOM_NOTE_SECONDS = 10.0
# How much of an unloaded model's size must show up as free before the next
# decision. Less than all of it: other programs use the card too.
_UNLOAD_SHOWS_FRACTION = 0.7

# How long a model that Ollama is dropping, and still lists, gets to go. After that
# somebody else must be using it, and work goes to it.
_LEAVING_SECONDS = 10.0
# A keep_alive of zero, however written: Ollama drops the model right after the answer.
_NO_KEEP_ALIVE = re.compile(rb'"keep_alive": ?"?0+(?:\.0*)?[a-z]{0,2}"?[,}]')


def _note_clock() -> float:
    return time.monotonic()


class _Hold(NamedTuple):
    """Why a model is refused for a while."""

    reason: str  # in words for its user
    beside: tuple[str, ...] = ()  # the models that have to stay loaded for it to hold
    by_hand: bool = False  # an operator unloaded it, and a preload by hand ends this


class _NoRoom(NamedTuple):
    """Why a model could not be given room at its last try."""

    stall_code: str  # "card_full" or "budget_full"
    detail: str
    noted_at: float
    passed_over_until: float  # 0.0: it keeps its place in line


class DutyPacer:
    """Enforce an idle rest between sequential inferences on a resident model.

    The swap-rate limiter and thrashing detector both throttle model *swaps* —
    cold-load storms. Neither covers *sustained duty*: a keep-resident sweep
    that fires back-to-back inferences against one already-loaded model, pinning
    the card at its power cap for minutes without ever swapping. That sustained
    draw is what one machine was doing when it rebooted hard in 2026-09; whether it
    was the cause is not known (see ADR-011). This pacer
    closes that gap by holding the card idle for a configured time after each
    inference completes, before the next is dispatched.

    It watches the in-flight count for the busy→idle edge and reports, per tick,
    whether the configured idle gap has elapsed since the last completion. It is
    a no-op when the gap is 0 (the default) or when no inference has yet run.

    Limitation: edge detection needs a tick to observe ``inflight > 0``. An
    inference that both starts and finishes between two scheduler ticks
    (sub-loop-interval latency) is never seen as busy and is not paced — but a
    workload that fast is not driving sustained duty in the first place.
    """

    def __init__(self) -> None:
        self._prev_inflight: int = 0
        self._idle_since: float | None = None

    def observe(self, inflight: int, now: float) -> None:
        """Record the current in-flight count and stamp the busy→idle edge.

        Parameters
        ----------
        inflight : int
            Current number of in-flight inference dispatches.
        now : float
            Monotonic timestamp for this observation.
        """
        if inflight == 0 and self._prev_inflight > 0:
            self._idle_since = now
        self._prev_inflight = inflight

    def should_pace(self, min_gap_seconds: float, inflight: int, now: float) -> bool:
        """Return True when a new dispatch should wait for the idle gap.

        Only gates when the card is idle (``inflight == 0``): an in-flight
        inference is never interrupted. Returns False when pacing is disabled
        (``min_gap_seconds <= 0``) or no inference has completed yet.
        """
        if min_gap_seconds <= 0 or inflight != 0 or self._idle_since is None:
            return False
        return (now - self._idle_since) < min_gap_seconds


class StrainDecision(NamedTuple):
    """One tick's strain verdict: whether to hold dispatch, the rung, and why."""

    hold: bool
    level: int  # 0 normal, 1 pace, 2 cooldown
    reason: str  # "" | "strain_pacing" | "strain_cooldown" | "duty_pacing"


class StrainGovernor:
    """Always-on brake for sustained GPU load (ADR-012).

    Generalizes :class:`DutyPacer` (which it composes for the ADR-011
    unconditional per-inference gap) into a strain-aware governor. It watches
    how long the card has been driven near-continuously — and, when telemetry
    is available, how long it has sat at high power — and steps a three-rung
    ladder: a cheap periodic *breath* (pace), a longer forced *cooldown*, and
    admission *shed* while cooling.

    Pure logic: driven by an explicit monotonic clock, it never sleeps and
    never polls the GPU itself. Power is fed in from the scheduler tick's
    existing safety probe (no extra ``nvidia-smi`` shell-out); when it is
    ``None`` the governor silently falls back to the time-only floor.

    The two-tier default reconciles "always considered" with "don't punish
    healthy hardware": PACE ships on (a sub-second breath every
    ``pace_period_seconds`` — negligible cost); COOLDOWN + SHED default off
    (``cooldown_after_busy_seconds = 0``) because they would throttle even
    legitimate batch work, and a marginal-power host opts in.
    """

    NORMAL = 0
    PACE = 1
    COOLDOWN = 2
    _LEVEL_NAMES = {0: "normal", 1: "pace", 2: "cooldown"}

    def __init__(self, config: StrainGovernorConfig) -> None:
        self._cfg = config
        # Loud on a self-defeating config: a breath longer than the idle
        # tolerance ends the sustained-busy run it is supposed to interrupt,
        # so pacing degrades to sparse/irregular. Warn once at construction.
        if (
            config.enabled
            and config.pace_rest_seconds > 0
            and config.pace_rest_seconds >= config.idle_reset_seconds
        ):
            logger.warning(
                "StrainGovernor: pace_rest_seconds (%.2fs) >= idle_reset_seconds "
                "(%.2fs) — each breath ends the sustained-busy run, so pacing will "
                "be sparse. Set pace_rest_seconds < idle_reset_seconds.",
                config.pace_rest_seconds,
                config.idle_reset_seconds,
            )
        self._duty = DutyPacer()  # ADR-011 unconditional per-inference gap
        self._prev_inflight: int = 0
        self._busy_since: float | None = None  # start of the current sustained-busy run
        self._idle_since: float | None = None  # last busy→idle edge (for idle tolerance)
        self._power_high_since: float | None = None  # start of sustained high-power
        self._cooldown_until: float | None = None  # monotonic deadline of a forced cooldown
        self._pace_rest_until: float | None = None  # monotonic deadline of the current breath
        self._last_breath_end: float | None = None  # when the last breath finished

    # -- observation -------------------------------------------------------

    def observe(
        self,
        inflight: int,
        now: float,
        power_watts: float | None = None,
        power_cap_watts: float | None = None,
    ) -> None:
        """Fold one tick's in-flight count (and optional power) into strain state.

        Maintains a sustained-busy run that tolerates the sub-second gaps
        between back-to-back calls (an idle shorter than ``idle_reset_seconds``
        keeps the same run; a longer one ends it) and, when ``power_aware`` and
        telemetry are present, a sustained high-power run.
        """
        self._duty.observe(inflight, now)

        if inflight > 0:
            if self._busy_since is None:
                # No run open — a fresh start, or a busy card right after a
                # cooldown reset. Re-arm here (not only on the idle→busy edge),
                # or a continuously-busy card is never re-timed and the brake
                # silently self-disables for the rest of the run.
                self._busy_since = now
            elif self._prev_inflight == 0:
                # idle → busy with a run already open: a long idle restarts it,
                # a short gap (back-to-back calls) keeps the same run.
                gap = None if self._idle_since is None else (now - self._idle_since)
                if gap is not None and gap > self._cfg.idle_reset_seconds:
                    self._busy_since = now
        else:  # inflight == 0
            if self._prev_inflight > 0:
                self._idle_since = now
            if (
                self._busy_since is not None
                and self._idle_since is not None
                and (now - self._idle_since) > self._cfg.idle_reset_seconds
            ):
                self._busy_since = None  # the run truly ended

        high = (
            self._cfg.power_aware
            and power_watts is not None
            and power_cap_watts is not None
            and power_cap_watts > 0
            and power_watts >= self._cfg.pace_power_fraction * power_cap_watts
        )
        if high:
            if self._power_high_since is None:
                self._power_high_since = now
        else:
            self._power_high_since = None

        self._prev_inflight = inflight

    # -- derived read-only state ------------------------------------------

    def _sustained_busy(self, now: float) -> float:
        return 0.0 if self._busy_since is None else max(0.0, now - self._busy_since)

    def _sustained_power(self, now: float) -> float:
        return 0.0 if self._power_high_since is None else max(0.0, now - self._power_high_since)

    def level(self, now: float) -> int:
        """Current rung as a pure read of deadlines and sustained timers."""
        if not self._cfg.enabled:
            return self.NORMAL
        if self._cooldown_until is not None and now < self._cooldown_until:
            return self.COOLDOWN
        if self._pace_rest_until is not None and now < self._pace_rest_until:
            return self.PACE
        sustained = self._sustained_busy(now)
        if self._cfg.cooldown_after_busy_seconds > 0 and (
            sustained >= self._cfg.cooldown_after_busy_seconds
        ):
            return self.COOLDOWN
        if sustained >= self._cfg.pace_after_busy_seconds:
            return self.PACE
        if self._cfg.power_aware and self._sustained_power(now) >= self._cfg.pace_power_seconds:
            return self.PACE
        return self.NORMAL

    # -- the ladder --------------------------------------------------------

    def decide(self, min_gap_seconds: float, now: float) -> StrainDecision:
        """Return whether to hold this dispatch, and why. Advances deadlines.

        Called once per tick. In-flight inferences are never interrupted — only
        the *next* dispatch is ever held, so the streaming contract is safe.
        """
        if not self._cfg.enabled:
            if self._duty.should_pace(min_gap_seconds, self._prev_inflight, now):
                return StrainDecision(True, self.NORMAL, "duty_pacing")
            return StrainDecision(False, self.NORMAL, "")

        # 1) An active forced cooldown outranks everything.
        if self._cooldown_until is not None:
            if now < self._cooldown_until:
                return StrainDecision(True, self.COOLDOWN, "strain_cooldown")
            # Elapsed: reset the session, fall through. Re-seed (not null) when
            # the card is still busy so a continuously-loaded card starts a fresh
            # sustained window from now instead of going untracked — the brake
            # must keep working through back-to-back cooldowns.
            self._cooldown_until = None
            self._busy_since = now if self._prev_inflight > 0 else None
            self._power_high_since = now if self._power_high_since is not None else None
            self._pace_rest_until = None
            self._last_breath_end = None

        sustained = self._sustained_busy(now)

        # 2) Hard ceiling → open a cooldown.
        if self._cfg.cooldown_after_busy_seconds > 0 and (
            sustained >= self._cfg.cooldown_after_busy_seconds
        ):
            self._cooldown_until = now + self._cfg.cooldown_seconds
            return StrainDecision(True, self.COOLDOWN, "strain_cooldown")

        # A breath that has begun is taken in full. The card idles in it, so a
        # reading of low power, or the end of the busy run, must not cut it short.
        if self._pace_rest_until is not None:
            if now < self._pace_rest_until:
                return StrainDecision(True, self.PACE, "strain_pacing")
            self._pace_rest_until = None
            self._last_breath_end = now

        # 3) Pace rung — sustained time, or (sharpened) sustained high power.
        at_pace = sustained >= self._cfg.pace_after_busy_seconds
        if self._cfg.power_aware and self._sustained_power(now) >= self._cfg.pace_power_seconds:
            at_pace = True
        if at_pace:
            # Under sustained high power the breath cadence tightens to the
            # power timescale, so a cap-pinned dense model rests more often than
            # a light one at the same duty — the electrical stress ADR-012
            # targets. Absent power telemetry this stays the plain time period.
            period = self._cfg.pace_period_seconds
            if self._cfg.power_aware and self._sustained_power(now) >= self._cfg.pace_power_seconds:
                period = min(period, self._cfg.pace_power_seconds)
            ref = self._last_breath_end if self._last_breath_end is not None else self._busy_since
            if (
                self._cfg.pace_rest_seconds > 0
                and ref is not None
                and (now - ref) >= period
            ):
                self._pace_rest_until = now + self._cfg.pace_rest_seconds
                return StrainDecision(True, self.PACE, "strain_pacing")

        # 4) Unconditional ADR-011 per-inference gap, at whatever rung we settled on.
        if self._duty.should_pace(min_gap_seconds, self._prev_inflight, now):
            return StrainDecision(True, self.level(now), "duty_pacing")

        return StrainDecision(False, self.level(now), "")

    # -- admission-side shed ----------------------------------------------

    def shed_retry_after(self, now: float) -> float | None:
        """Seconds a new request should back off, or ``None`` to admit it.

        Side-effect-free (safe to call from the admission path). Only sheds
        while an enabled cooldown is active and ``shed_on_cooldown`` is set.
        """
        if not self._cfg.enabled or not self._cfg.shed_on_cooldown:
            return None
        if self._cooldown_until is not None and now < self._cooldown_until:
            configured = self._cfg.shed_retry_after_seconds
            return configured if configured > 0 else max(0.0, self._cooldown_until - now)
        return None

    def snapshot(self, now: float) -> dict[str, Any]:
        """3 a.m.-visibility view of governor state for /broker/status."""
        cooling = self._cooldown_until is not None and now < self._cooldown_until
        lvl = self.level(now)
        return {
            "enabled": self._cfg.enabled,
            "level": lvl,
            "level_name": self._LEVEL_NAMES.get(lvl, "normal"),
            "sustained_busy_seconds": round(self._sustained_busy(now), 2),
            "sustained_power_seconds": round(self._sustained_power(now), 2),
            "cooling_for_seconds": (
                round(max(0.0, self._cooldown_until - now), 2) if cooling else 0.0
            ),
        }


class Scheduler:
    """Background scheduling loop for the BASTION broker.

    Pulls requests from the AffinityQueue, manages model loading/unloading,
    enforces cooldowns, and dispatches requests to Ollama via a callback.

    Parameters
    ----------
    config : BrokerConfig
        Broker configuration.
    queue : AffinityQueue
        The priority queue to pull requests from.
    vram_tracker : VRAMTracker
        VRAM state tracker for load/unload decisions.
    dispatch_fn : callable
        Async callback to actually forward a request to Ollama.
        Signature: ``async def dispatch(request: QueuedRequest) -> bool | None``.
        False says that the request is over and was answered with an error.
    reservation_check_fn : callable, optional
        Callback to check if a model has an active A2A reservation.
        Signature: ``def check(model: str) -> bool``
        If provided and returns True, model eviction is deferred.
    """

    def __init__(
        self,
        config: BrokerConfig,
        queue: AffinityQueue | Any,  # accepts PersistentQueue wrapper at runtime
        vram_tracker: VRAMTracker,
        dispatch_fn,
        reservation_check_fn=None,
        has_inflight_fn=None,
        inflight_count_fn=None,
        vram_manager: VRAMManager | None = None,
    ) -> None:
        self.config = config
        self.queue = queue
        self.vram = vram_tracker
        self.vram_manager = vram_manager
        self._dispatch = dispatch_fn
        self._reservation_check_fn = reservation_check_fn
        self._has_inflight_fn = has_inflight_fn or (lambda model: False)
        self._inflight_count_fn = inflight_count_fn or (lambda: 0)
        if has_inflight_fn is not None:
            vram_tracker.residency_cache.is_busy = lambda model: self._has_inflight_fn(model)

        # F1/F2 — sensor-independent swap-velocity circuit breaker. Counts
        # BASTION's OWN residency transitions on a monotonic clock, so it stays
        # armed when every nvidia-smi / /api/ps sensor is dark.
        self._brake = SwapBrake(
            config.scheduler.swap_brake, clock=time.monotonic,
            pause=lambda: self._get_swap_cooldown(), on_load=self._note_load,
        )
        # THE single chokepoint for residency-increasing loads. Must exist on
        # every branch (R2-1): reuse the VRAMManager semaphore when present, else
        # a private one — so the no-VRAMManager path is braked too and the brake
        # can never be bypassed on an uncalibrated / non-NVIDIA host.
        self._load_serializer: asyncio.Semaphore = (
            vram_manager._load_semaphore if vram_manager is not None else asyncio.Semaphore(1)
        )

        self._current_model: str | None = None  # Last dispatched model (for affinity bonus)
        # By model_key: models whose last request had a keep_alive of 0, and until when
        # work waits for one that is on its way out.
        self._told_to_leave: set[str] = set()
        self._leaves_by: dict[str, float] = {}
        self._last_start: float = -math.inf  # when work was last sent to a model
        self._last_started: str | None = None
        self._total_swaps: int = 0
        self._failed_swaps: int = 0
        self._last_was_answered: bool = True  # by the model, and not with an error
        self._total_dispatched: int = 0
        self._running: bool = False
        self._draining: bool = False
        self._drain_reason: str | None = None
        # Who holds the drain ("operator", "watchdog") -> their reason. The
        # scheduler drains while anyone holds it, so the watchdog recovering
        # cannot lift an operator's maintenance drain.
        self._drain_holds: dict[str, str | None] = {}
        self._drain_complete_logged: bool = False
        self._task: asyncio.Task | None = None
        # Dedicated systemd watchdog heartbeat task (root-cause fix): runs
        # independently of _process_tick so a long async model cold-load
        # (~30s) never starves the heartbeat and trips systemd's SIGABRT.
        self._heartbeat_task: asyncio.Task | None = None

        # Rolling window of swap timestamps for rate limiting
        self._swap_timestamps: deque[float] = deque()
        self._swap_rate_level: str = "normal"  # normal, warn, critical

        # Strain governor (ADR-012) — always-on brake for sustained single-model
        # duty; subsumes the ADR-011 fixed-gap pacer and complements the
        # swap-rate limiter (which only covers cold-load storms). Fed by
        # observe_strain().
        self._strain_governor = StrainGovernor(self.config.scheduler.strain_governor)

        # Event to wake the scheduler when new requests arrive
        self._wake_event = asyncio.Event()

        # Dispatch error cleanup callback (set by server.py at startup)
        self._dispatch_error_fn: Callable[[str], None] | None = None
        # Refuse-outright callback (request_id, reason), set by server.py: fails
        # a queued request's waiting client instead of leaving it queued.
        self._reject_fn: Callable[[str, str], None] | None = None

        # Stall diagnostics (Fix E)
        self._last_stall_reason: str = ""
        self._last_stall_detail: str = ""
        # Start of the run of failed GPU readings that already had its one request.
        self._forgiven_run: float | None = None
        # Models there was no room for at their last try.
        self._no_room: dict[str, _NoRoom] = {}
        self._booked_too_high_for: set[str] = set()  # models a warning has named
        # Models an operator is unloading right now. They get no work until that is over.
        self._unloading: set[str] = set()
        self._last_stall_time: float = 0.0

        # T3.2: per-model consecutive eviction-stuck counter.  Increments each
        # time _evict_for_model returns False for a given candidate; cleared on
        # success.  Used to suppress the ~10/sec "Cannot load X after evicting
        # 0 models" log spam when all resident models are in-flight (system
        # genuinely stuck — operator should know once, not every tick).
        self._eviction_stuck_streak: dict[str, int] = {}

        # F4 — behavioral evict↔reload oscillation detector (PRIMARY infeasible
        # signal; version-independent). Fed when _unload_model succeeds and the
        # model REAPPEARS resident on a later tick — the fingerprint of an
        # externally pinned working set BASTION keeps fighting (last-writer-wins
        # against the caller's keep_alive=-1). Promotes _eviction_stuck_streak.
        self._evict_reload_history: dict[str, deque[float]] = {}
        self._recently_unloaded: dict[str, float] = {}  # model -> monotonic unload time
        self._holds: dict[str, _Hold] = {}  # why each latched model is refused

        # S4 — priority-aging snapshot captured on the CLOSED→engaged edge so the
        # single swap granted at release does NOT load a background model that only
        # age-inflated past a foreground one DURING the brake. None ⇒ not engaged.
        self._engage_ranking: dict[str, float] | None = None
        # F4 — fail-LOUD brake observability state. The incident's own failure mode
        # was a guardrail that engaged SILENTLY; these surface engage/release as an
        # audit event (duration + swaps granted while braked) and a WARNING heartbeat.
        self._brake_engaged_at: float | None = None
        self._swaps_during_brake: int = 0
        self._last_latch_warn_t: float = 0.0

    @property
    def current_model(self) -> str | None:
        """Last dispatched model (used for affinity bonus and admin API).

        S3: This represents the last model we dispatched a request to, which is
        used for model affinity in queue prioritization. For actual VRAM residency,
        use VRAMTracker.is_model_resident() or VRAMTracker.get_resident_models().
        """
        return self._current_model

    @property
    def total_swaps(self) -> int:
        return self._total_swaps

    @property
    def failed_swaps(self) -> int:
        """Swaps whose first request was answered with an error."""
        return self._failed_swaps

    @property
    def total_dispatched(self) -> int:
        return self._total_dispatched

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_draining(self) -> bool:
        return self._draining

    @property
    def drain_reason(self) -> str | None:
        """Why the scheduler is draining (watchdog or operator), else ``None``."""
        return self._drain_reason if self._draining else None

    @property
    def drain_holders(self) -> tuple[str, ...]:
        """Who currently holds the drain, e.g. ``("operator", "watchdog")``."""
        return tuple(self._drain_holds)

    @property
    def swap_brake(self) -> SwapBrake:
        """The swap-velocity circuit breaker (for /broker/status + admin override)."""
        return self._brake

    @property
    def strain_governor(self) -> StrainGovernor:
        """The sustained-load strain governor (for /broker/status + admission shed)."""
        return self._strain_governor

    @property
    def load_serializer(self) -> asyncio.Semaphore:
        """THE residency-increasing-load serialization point.

        Every direct-load path (scheduler swap, /broker/preload) MUST hold this
        and run the brake's authoritative ``acquire()``+``record_load()`` inside
        it — see the funnel regression test (REG).
        """
        return self._load_serializer

    def notify(self) -> None:
        """Wake the scheduler (call after enqueuing a request)."""
        self._wake_event.set()

    def observe_strain(self) -> None:
        """Tell the governor how busy the card is now, and how much power it draws.

        Every tick does this. So does work that keeps its slot over several answers:
        after a swap the loop waits for all of them, and no tick comes round. The power
        is from the latest reading, whoever took it: a tick reads the card only while
        a request waits.
        """
        card = latest_reading()
        self._strain_governor.observe(
            self._inflight_count_fn(), time.monotonic(),
            card.power_draw_watts if card else None, self.config.gpu.max_power_watts,
        )

    def strain_decision(self) -> StrainDecision:
        """Whether work that keeps its slot must rest before its next answer."""
        self.observe_strain()
        return self._strain_governor.decide(0.0, time.monotonic())

    def _get_swap_cooldown(self) -> float:
        """Compute dynamic cooldown based on rolling swap rate.

        Counts swaps in the configured window and escalates cooldown
        as swaps come faster.

        Returns
        -------
        float
            Cooldown duration in seconds.
        """
        # Swap-timing clock is MONOTONIC (F1): a wall-clock backward NTP step /
        # suspend-resume would otherwise read the trailing window as ~0 swaps and
        # silently disarm the rate throttle. Stall-DISPLAY stamps stay wall-clock.
        now = time.monotonic()
        window = self.config.scheduler.swap_rate_window_seconds

        # Prune timestamps outside the window
        while self._swap_timestamps and (now - self._swap_timestamps[0]) > window:
            self._swap_timestamps.popleft()

        rate = len(self._swap_timestamps)
        # Vision C gauge: surface the live per-minute swap rate so a storm is
        # visible forming, independent of whether the brake has engaged.
        update_swap_rate_per_min(float(rate))
        cfg = self.config.scheduler

        if rate >= cfg.swap_rate_critical_threshold:
            new_level = "critical"
            cooldown = cfg.swap_rate_critical_cooldown_seconds
        elif rate >= cfg.swap_rate_warn_threshold:
            new_level = "warn"
            cooldown = cfg.swap_rate_warn_cooldown_seconds
        else:
            new_level = "normal"
            cooldown = 0.0
        cooldown = max(cooldown, cfg.cooldown_seconds)  # more loads never shorten it

        # Log + audit on level transitions
        if new_level != self._swap_rate_level:
            logger.warning(
                "Swap rate level: %s -> %s (rate=%d/%ds, cooldown=%.1fs)",
                self._swap_rate_level, new_level, rate, int(window), cooldown,
            )
            audit.emit("swap_rate", {
                "level": new_level,
                "previous_level": self._swap_rate_level,
                "swaps_in_window": rate,
                "window_seconds": window,
                "cooldown_seconds": cooldown,
            })
            self._swap_rate_level = new_level

        return cooldown

    @property
    def _last_swap_time(self) -> float:
        """When the last model load by the broker began or, once it was over, ended."""
        return self._brake.last_load_at

    @_last_swap_time.setter
    def _last_swap_time(self, at: float) -> None:
        self._brake.last_load_at = at

    def _note_load(self, model: str) -> None:
        """The broker begins to load *model*: a swap, or a preload by hand."""
        self._swap_timestamps.append(time.monotonic())
        # It comes back because the broker brings it back. That is no sign of another
        # program that keeps it loaded.
        for name in [m for m in self._recently_unloaded if model_key(m) == model_key(model)]:
            del self._recently_unloaded[name]

    async def start(self) -> None:
        """Start the scheduling loop as a background task."""
        if self._running:
            return
        self._running = True
        self._draining = False
        self._drain_holds.clear()
        self._brake.set_drain(False)

        # Sync current model state from Ollama on startup
        await self._sync_current_model()

        self._task = asyncio.create_task(self._loop(), name="bastion-scheduler")
        self._heartbeat_task = asyncio.create_task(
            self._watchdog_heartbeat_loop(), name="bastion-wd-heartbeat"
        )
        logger.info(
            "Scheduler started (cooldown=%.1fs, affinity_bonus=%.1f, aging_rate=%.1f)",
            self.config.scheduler.cooldown_seconds,
            self.config.scheduler.model_affinity_bonus,
            self.config.scheduler.aging_rate,
        )

    async def stop(self) -> None:
        """Stop the scheduling loop gracefully."""
        shutdown_timeout = self.config.scheduler.shutdown_timeout_seconds
        self._running = False
        self._wake_event.set()  # Unblock if waiting
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=shutdown_timeout)
            except TimeoutError:
                logger.warning("Scheduler did not stop within %.0fs, cancelling", shutdown_timeout)
                self._task.cancel()
            self._task = None
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None

    async def drain(self, reason: str | None = None, holder: str = "operator") -> None:
        """Enter drain mode: finish current queue, reject new requests.

        *reason* is surfaced in the drain 503, ``/broker/health`` and
        ``/broker/readyz`` so a refused caller sees the cause.  *holder* says
        who asked; the drain lasts until every holder has let go.
        """
        self._drain_holds[holder] = reason
        self._drain_reason = reason
        if self._draining:
            logger.info(
                "Scheduler drain also held by %s: %s", holder, reason or "no reason given",
            )
            return
        self._draining = True
        self._drain_complete_logged = False
        self._brake.set_drain(True)  # hold brake state — drain-induced zero rate != "storm over"
        self._wake_event.set()
        logger.info(
            "Scheduler entering drain mode (queue depth: %d): %s",
            self.queue.total_size, reason or "no reason given",
        )

    async def resume(self, holder: str | None = None) -> None:
        """Exit drain mode and resume normal scheduling.

        With *holder*, lift only that holder's drain and keep draining while
        another still holds it.  Without one, lift every hold: an operator
        resume is an explicit override.
        """
        if not self._draining:
            return
        if holder is None:
            self._drain_holds.clear()
        else:
            self._drain_holds.pop(holder, None)
        if self._drain_holds:
            self._drain_reason = next(reversed(self._drain_holds.values()))
            logger.info(
                "Scheduler still draining, held by %s", ", ".join(self._drain_holds),
            )
            return
        self._draining = False
        self._drain_reason = None
        self._brake.set_drain(False)
        logger.info("Scheduler resumed from drain mode")

    # ── Main loop ──────────────────────────────────────────────────

    async def _loop(self) -> None:
        """Main scheduling loop. Runs until stop() is called."""
        while self._running:
            try:
                # Wait for work or periodic check
                loop_interval = self.config.scheduler.loop_interval_seconds
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake_event.wait(), timeout=loop_interval)
                self._wake_event.clear()

                if not self._running:
                    break

                # Process as many requests as possible in this tick
                await self._process_tick()

                # Draining refuses new work, so once the queue empties it stays
                # empty: say so once, not on every ~0.1 s pass.
                if self._draining and self.queue.is_empty and not self._drain_complete_logged:
                    logger.info("Drain complete — queue empty")
                    self._drain_complete_logged = True

                # NOTE: the systemd watchdog heartbeat is NOT sent here anymore.
                # A model cold-load can block _process_tick() for ~30s, which
                # starved this call and tripped systemd's WatchdogSec SIGABRT.
                # The heartbeat now runs on a dedicated task (see
                # _watchdog_heartbeat_loop / self._heartbeat_task) independent
                # of tick processing.

            except Exception as e:
                logger.error("Scheduler loop error: %s", e, exc_info=True)
                await asyncio.sleep(self.config.scheduler.error_backoff_seconds)

    async def _watchdog_heartbeat_loop(self) -> None:
        """Send systemd watchdog heartbeats on their own schedule.

        Runs independently of ``_process_tick`` (no-op outside systemd) so a
        long-running async model cold-load never starves the heartbeat and
        triggers a systemd watchdog SIGABRT, while the event loop itself
        stays responsive and a truly frozen loop still stops heartbeating.
        """
        while self._running:
            interval = 10.0
            try:
                notify_watchdog()
                interval = watchdog_interval_seconds()
            except Exception as e:  # noqa: BLE001 — the heartbeat must never die
                # A raise here would silently kill the heartbeat and reproduce
                # the very SIGABRT this task exists to prevent; degrade to a
                # logged retry, mirroring the guarded _loop()/ProcessMonitor loops.
                logger.error("Watchdog heartbeat error: %s", e, exc_info=True)
            await asyncio.sleep(interval)

    async def _process_tick(self) -> bool:
        """Process one scheduling tick — dispatches to multiple co-resident models.

        Concurrent dispatch rules:
        1. Different co-resident models → dispatch concurrently (parallel inference)
        2. Same model → serialize (OLLAMA_NUM_PARALLEL=1)
        3. Model swap needed → serialize (one load at a time)
        4. Model with in-flight request → cannot be evicted
        5. Max concurrent dispatches → configurable cap (default 3)

        Returns True if any request was dispatched.
        """
        # Reconcile BEFORE either bail-out below. Ollama's keep_alive timers
        # expire *after* the work that loaded the models drains away, so the
        # ticks that most need to release a stale booking are exactly the ones
        # with nothing to dispatch. Reconciling only on ticks that have work
        # left a phantom allocation standing for the entire idle period —
        # invisible from the queue, but every caller that reads the budget
        # outside a tick (/broker/status, /broker/preload, A2A lease admission)
        # saw the understated figure and could refuse a load there was room for.
        # An unsafe GPU must not starve it either: accounting is not gated on
        # thermal state. The residency cache TTL bounds the cost to one
        # /api/ps per second however fast the loop spins.
        loaded_now = await self.vram.residency_cache.get_resident_models()
        if self.vram_manager is not None:
            await self.vram_manager.reconcile(loaded_now)
        # Here too, because a refused model has nothing in the queue: its requests are
        # turned away before it.
        if loaded_now is not None:
            self._end_outdated_holds(loaded_now)

        # Strain governance (ADR-012): observe in-flight every tick — even on
        # the empty-queue and GPU-unsafe bail-outs below — so sustained-busy is
        # measured from the real inference stream. Power comes from the
        # latest reading. That can be a second old, which is little for a signal
        # measured over many seconds, and it adds no shell-out.
        self.observe_strain()
        now_mono = time.monotonic()
        # Keep the gauge honest even on idle ticks (level() is a pure read), so
        # it can't stay stuck at PACE/COOLDOWN after the queue drains.
        update_strain_governor_state(self._strain_governor.level(now_mono))

        if self.queue.is_empty:
            # Nothing waits, so a card problem holds nothing back. Its state is
            # on /broker/status; a stall here would outlive the recovery.
            if self._last_stall_reason in _GPU_STALLS:
                self._set_stall("")
            self._no_room.clear()
            return False

        # Rest the card under sustained load. The swap-rate limiter covers
        # cold-load storms; the governor covers sustained single-model duty (a
        # keep-resident sweep never swaps). Evaluated before the GPU health probe
        # so a paced/cooling tick is cheap — no nvidia-smi shell-out.
        strain = self._strain_governor.decide(
            self.config.scheduler.min_inference_gap_seconds, now_mono
        )
        update_strain_governor_state(strain.level)
        if strain.hold:
            self._set_stall(strain.reason)
            return False

        # Check GPU health before any work.
        gpu_safe, reason, gpu_status = await self._judge_card()
        if not gpu_safe:
            if gpu_status.reading is GPUReading.UNKNOWN:
                if self._set_stall("gpu_unknown", reason):
                    logger.warning("Scheduling paused — %s", reason)
                await asyncio.sleep(_GPU_UNKNOWN_RETRY_SECONDS)
                return False
            self._set_stall("gpu_unsafe", reason)
            logger.warning("Scheduling paused — GPU unsafe: %s", reason)
            await asyncio.sleep(self.config.scheduler.gpu_unsafe_backoff_seconds)
            return False
        # The first failed reading may be a glitch, so one more request goes
        # through. The rest wait for the second reading, a second later.
        forgiven = forgiven_failure_run(self.config.gpu)
        if forgiven is not None and forgiven == self._forgiven_run:
            if self._set_stall("gpu_unknown", reason):
                logger.warning("Holding new work until the GPU is read again — %s", reason)
            await asyncio.sleep(_GPU_UNKNOWN_RETRY_SECONDS)
            return False
        if self._last_stall_reason in _GPU_STALLS:
            self._set_stall("")

        # Phase 1: Dispatch to co-resident models that have queued work
        # and no in-flight requests (concurrent, non-blocking)
        dispatched_any = False
        max_concurrent = self.config.scheduler.max_concurrent_dispatches
        current_inflight = self._inflight_count_fn()
        if forgiven is not None:
            max_concurrent = min(max_concurrent, current_inflight + 1)
        # Re-read residency for the dispatch decision rather than reusing the
        # value reconciled with at the top of the tick: the check may shell
        # out to nvidia-smi and is allowed up to 5s, which is well past the
        # residency cache TTL. Dispatching on a pre-nvidia-smi snapshot would
        # decide co-residency from data the swap window may have invalidated.
        # Within the TTL this is a free cache hit, so it costs an extra
        # /api/ps only when the reading it replaces was genuinely stale.
        resident_models = await self.vram.residency_cache.get_resident_models()

        # State unknown (Ollama unreachable). Reconcile above was a no-op so
        # the ledger is preserved. Bail out of this tick rather than make
        # dispatch decisions on missing residency data; scheduler retries
        # on the next 100ms loop.
        if resident_models is None:
            if self._set_stall("tracker_state_unknown", "Ollama /api/ps unreachable"):
                logger.info(
                    "Scheduler tick skipped: VRAM tracker state unknown "
                    "(Ollama /api/ps unreachable); ledger preserved",
                )
            return False

        # F4 — clear any infeasible latch on a real residency delta (each tick;
        # never on a pure time advance), feed the behavioral evict↔reload detector,
        # and maintain the S4 priority-aging snapshot across brake engage/release.
        self._end_outdated_holds(resident_models)
        self._detect_evict_reload_oscillation(resident_models)
        self._update_brake_engage_snapshot()
        resident_models = self._with_queued_spellings(resident_models)
        loaded_keys = {model_key(m) for m in resident_models}
        self._told_to_leave &= loaded_keys
        for gone in self._leaves_by.keys() - loaded_keys:
            del self._leaves_by[gone]

        dispatch_delay = self.config.scheduler.concurrent_dispatch_delay_seconds
        start_over = False  # a model was not there any more: the next tick looks anew
        leaving: set[str] = set()  # work for these waits, and nobody else's does
        waited_for: str | None = None  # a model that let another one get going first

        while current_inflight < max_concurrent:
            # Another loop may have read the card since the tick began. The next
            # tick decides what a failed reading still lets through.
            if (dispatched_any or waited_for) and load_block_reason(self.config.gpu) is not None:
                max_concurrent = current_inflight
                break

            # Re-query models with work each iteration (queue changes as we dispatch)
            models_with_work = self.queue.get_models_with_requests()
            if not models_with_work:
                break

            # Find next eligible co-resident model to dispatch to:
            # - Must be resident
            # - Must not have in-flight request (same-model serialization)
            # Prefer current model (affinity) to drain it first, but not over one that
            # has waited for it already
            models_with_work.sort(
                key=lambda m: (
                    0 if m == waited_for else 1,
                    0 if m == self._current_model else 1,
                    -self.queue.model_queue_size(m),
                ),
            )

            dispatched_this_iteration = False
            for model in models_with_work:
                if model not in resident_models:
                    continue  # Not resident — needs swap, handled in phase 2

                if self._has_inflight_fn(model):
                    continue  # Same-model in-flight — serialize

                if model_key(model) in self._unloading:
                    continue

                # Two models that start at the same moment make the card's power jump.
                if await self._stagger(model, dispatch_delay):
                    waited_for = model
                    dispatched_this_iteration = True
                    break  # the queue and the card may have changed: look again

                ready = await self._is_ready(model)
                if ready is None:
                    self._set_stall("tracker_state_unknown", "Ollama /api/ps unreachable")
                    return dispatched_any
                if not ready:
                    if model_key(model) in self._leaves_by:
                        leaving.add(model)
                    else:
                        start_over = True
                    continue

                # Co-resident, no in-flight → dispatch (non-blocking)
                logger.debug("Co-resident dispatch: %s (non-blocking)", model)
                if model != self._current_model:
                    logger.debug("Co-resident transition: %s -> %s, skipping cooldown",
                                self._current_model, model)
                self._current_model = model
                result = await self._dispatch_for_model(model, needs_swap=False)
                if result:
                    waited_for = None
                    dispatched_any = True
                    current_inflight += 1
                    dispatched_this_iteration = True
                    break  # Re-evaluate from top (affinity model may still have work)

            if not dispatched_this_iteration:
                break  # No eligible co-resident models

        # Phase 2: If there's still room and a non-resident model needs dispatch,
        # handle the swap case (blocking, serialized)
        if current_inflight < max_concurrent and not self.queue.is_empty and not start_over:
            leaving.update(
                m for m in self.queue.get_models_with_requests()
                if model_key(m) in self._unloading
            )
            candidate = await self._select_swap_candidate(resident_models, leaving)
            if candidate is not None:
                is_resident = candidate.model in resident_models
                # Re-check residency from cache (may have changed)
                if not is_resident:
                    is_resident = await self.vram.residency_cache.is_model_resident(candidate.model)

                if is_resident:
                    # Resident but has in-flight (same-model serialization)
                    if self._has_inflight_fn(candidate.model):
                        pass  # Skip — will be dispatched when in-flight completes
                    elif await self._is_ready(candidate.model):
                        # Should have been caught in phase 1, but handle edge case
                        self._current_model = candidate.model
                        result = await self._dispatch_for_model(candidate.model, needs_swap=False)
                        if result:
                            dispatched_any = True
                else:
                    # Non-resident — needs model swap (blocking path)
                    await self._stagger(candidate.model, dispatch_delay)
                    dispatched_any = await self._handle_swap_dispatch(candidate) or dispatched_any

        if forgiven is not None and dispatched_any:
            self._forgiven_run = forgiven

        # Stall diagnostics: when queue has work but nothing dispatched. A swap
        # refused because of the card has named its reason already.
        if not dispatched_any and not self.queue.is_empty:
            if self._last_stall_reason not in _GPU_STALLS and not (start_over or leaving):
                await self._diagnose_stall()
        elif dispatched_any and self._last_stall_reason:
            # Clear stall reason on successful dispatch
            self._set_stall("")

        # Vision C schema-frozen metric: bastion_concurrent_requests_active
        # Update after each dispatch decision so the Grafana gauge reflects
        # real-time in-flight counts without an extra polling loop.
        set_concurrent_requests_active(self._inflight_count_fn())

        return dispatched_any

    async def _stagger(self, model: str, delay_seconds: float) -> bool:
        """Let another model that has just started get going first; True after a wait.

        Only while something runs. A model does not wait for its own last start, and one
        whose answer is already over holds nobody up.
        """
        if model_key(model) == self._last_started:
            return False
        waited = False
        while (
            time.monotonic() - self._last_start < delay_seconds and self._inflight_count_fn() > 0
        ):
            waited = True
            await asyncio.sleep(0.01)
        return waited

    async def _is_ready(self, model: str) -> bool | None:
        """Look again, right before work goes to a loaded model without a swap.

        The list is up to a second old, and Ollama drops models by itself: a keep_alive
        runs out, or the server is restarted. The request would then load the model
        past the check for room, the pause between swaps and the brake, and nobody
        would count it. ``None`` when Ollama does not answer.

        A model on its way out gets a while to go, and is then in ``_leaves_by``.
        """
        key = model_key(model)
        self.vram.residency_cache.invalidate()
        if await self.vram.residency_cache.get_resident_models() is None:
            return None
        if not await self.vram.residency_cache.is_model_resident(model):
            logger.info("Ollama has dropped '%s' by itself; its next request is a swap", model)
            self._leaves_by.pop(key, None)
            return False
        # Ollama lists a model until it is gone, and a request that comes meanwhile
        # waits for that and then loads it anew.
        if key not in self.vram.leaving and key not in self._told_to_leave:
            self._leaves_by.pop(key, None)
            return True
        now = time.monotonic()
        return now >= self._leaves_by.setdefault(key, now + _LEAVING_SECONDS)

    async def _judge_card(self) -> tuple[bool, str, GPUStatus]:
        """May work go to the card now? Reads it about once a second while requests wait.

        A reading that is less than a second old is used again, but only to let work
        through. Before work is held back the card is asked, so that a wait ends with
        the first reading that allows it. A model swap does not rely on this: it takes
        its own reading right before it loads.
        """
        at_hand = reading_to_reuse()
        if at_hand is not None:
            verdict = await check_gpu_safe_status(self.config.gpu, status=at_hand)
            forgiven = forgiven_failure_run(self.config.gpu)
            had_its_one_request = forgiven is not None and forgiven == self._forgiven_run
            if verdict[0] and not had_its_one_request:
                return verdict
        return await check_gpu_safe_status(self.config.gpu)

    def note_refused(self, model: str) -> None:
        """Ollama turned the last request for *model* away, so its keep_alive of 0 is void.

        Not for one that failed later: by then Ollama had taken the keep_alive.
        """
        self._told_to_leave.discard(model_key(model))

    def _set_stall(self, reason: str, detail: str = "") -> bool:
        """Record why queued work is waiting; return True when the reason is new."""
        self._last_stall_detail = detail
        if reason == self._last_stall_reason:
            return False
        self._last_stall_reason = reason
        self._last_stall_time = time.time()
        return True

    async def _diagnose_stall(self) -> None:
        """Determine why the scheduler can't dispatch and log the reason.

        Called at end of _process_tick when dispatched_any=False and queue is
        non-empty. Only logs when the reason changes to avoid spam.
        """
        max_concurrent = self.config.scheduler.max_concurrent_dispatches
        current_inflight = self._inflight_count_fn()
        resident_models = await self.vram.residency_cache.get_resident_models()
        models_with_work = self.queue.get_models_with_requests()

        # _process_tick bails before invoking this when state is unknown,
        # but guard defensively in case future callers reuse this helper.
        resident_models = self._with_queued_spellings(resident_models or set())

        reason = "unknown"
        detail = ""

        if current_inflight >= max_concurrent:
            reason = "at_max_concurrent"
            detail = f"inflight={current_inflight}/{max_concurrent}"

        elif all(self._has_inflight_fn(m) for m in models_with_work if m in resident_models):
            # Every resident model with queued work has in-flight request
            inflight_resident = [m for m in models_with_work if m in resident_models]
            if inflight_resident:
                reason = "all_models_inflight"
                detail = f"models={inflight_resident}"
            else:
                # No resident models have queued work -> all need swap
                non_resident = [m for m in models_with_work if m not in resident_models]
                if non_resident:
                    swap_cooldown = self._get_swap_cooldown()
                    elapsed = max(0.0, time.monotonic() - self._last_swap_time)
                    remaining = swap_cooldown - elapsed
                    if remaining > 0:
                        reason = "swap_cooldown"
                        detail = f"{remaining:.1f}s remaining"
                    else:
                        reason, detail = self._why_not_resident(non_resident)

        else:
            # Some models need swap, check cooldown
            non_resident_with_work = [m for m in models_with_work if m not in resident_models]
            if non_resident_with_work:
                swap_cooldown = self._get_swap_cooldown()
                elapsed = max(0.0, time.monotonic() - self._last_swap_time)
                remaining = swap_cooldown - elapsed
                if remaining > 0:
                    reason = "swap_cooldown"
                    detail = f"{remaining:.1f}s remaining"
                else:
                    reason, detail = self._why_not_resident(non_resident_with_work)

        # Only log on reason change to avoid spam
        if self._set_stall(reason, detail):
            logger.info(
                "Scheduler stall: %s (%s) — queue_depth=%d",
                reason, detail, self.queue.total_size,
            )
            audit.emit("scheduler_stall", {
                "reason": reason,
                "detail": detail,
                "queue_depth": self.queue.total_size,
                "inflight": current_inflight,
            })

    def _why_not_resident(self, models: list[str]) -> tuple[str, str]:
        """Stall code and words for work whose models are not loaded."""
        for model in models:
            note = self._fresh_no_room_note(model)
            if note is not None:
                return note.stall_code, note.detail
        return "non_resident_models", f"models={models}"

    def no_room_detail(self, model: str) -> str | None:
        """Why there was no room for *model*, however spelled, a moment ago, or ``None``."""
        key = model_key(model)
        for name in self._no_room:
            if model_key(name) == key:
                note = self._fresh_no_room_note(name)
                return note.detail if note is not None else None
        return None

    def load_wait_detail(self, model: str) -> str | None:
        """Why a model that is not loaded still waits, if the limits on loads hold it."""
        stay = self.vram.listed - self.vram.leaving - self._told_to_leave
        if (
            model_key(model) in stay or self._has_inflight_fn(model)
            or self._brake.peek(model).action != "stall"
        ):
            return None
        return (
            "The model is not loaded, and BASTION keeps model loads apart. With a keep_alive "
            "of 0, in the request or as OLLAMA_KEEP_ALIVE, every request is a load"
        )

    def _fresh_no_room_note(self, model: str) -> _NoRoom | None:
        """The note on *model*, unless it is too old to say what holds it back now."""
        note = self._no_room.get(model)
        if note is None or _note_clock() - note.noted_at > _NO_ROOM_NOTE_SECONDS:
            return None
        return note

    def _with_queued_spellings(self, resident: set[str]) -> set[str]:
        """The loaded models, plus their names in the queue where capitals differ."""
        keys = {model_key(name) for name in resident}
        queued = self.queue.get_models_with_requests()
        return resident | {name for name in queued if model_key(name) in keys}

    @property
    def stall_reason(self) -> str:
        """Current stall reason (empty string if not stalled)."""
        return self._last_stall_reason

    @property
    def stall_detail(self) -> str:
        """The words behind :attr:`stall_reason`, such as the GPU error text."""
        return self._last_stall_detail

    @property
    def stall_time(self) -> float:
        """Timestamp when current stall reason was first detected."""
        return self._last_stall_time

    # ── F4 / S4 — pin-aware infeasible detection + queued-work tiering ──────

    def _detect_evict_reload_oscillation(self, resident_models: set[str]) -> None:
        """Feed the behavioral evict↔reload detector (F4 PRIMARY signal).

        A model BASTION unloaded that REAPPEARS resident is a same-model
        oscillation — the version-independent fingerprint of an externally pinned
        working set BASTION is fighting. Expired watches/history are pruned to the
        configured window so a one-off churn never accumulates into a false latch.
        """
        now = time.monotonic()
        window = self.config.scheduler.swap_brake.infeasible_window_seconds
        for model, t in list(self._recently_unloaded.items()):
            if model in resident_models:
                self._evict_reload_history.setdefault(model, deque()).append(now)
                self._recently_unloaded.pop(model, None)
            elif (now - t) > window:
                self._recently_unloaded.pop(model, None)
        for model, hist in list(self._evict_reload_history.items()):
            while hist and (now - hist[0]) > window:
                hist.popleft()
            if not hist:
                self._evict_reload_history.pop(model, None)

    def _pinned_resident(self, resident_loaded: list) -> list:
        """Resident LoadedModels that are externally pinned (caller keep_alive)."""
        return [m for m in resident_loaded if m.name in self.vram._pinned]

    def _candidate_vram_gb(self, model: str) -> float:
        # The tracker's estimator, shared with admission and the reservation,
        # so the pinned-set check sizes an undeclared model the same way.
        return self.vram.estimate_vram_gb(model)

    def _pinned_overflow(self, candidate_model: str, resident_loaded: list) -> bool:
        """True when the pinned resident set + candidate overruns the VRAM budget.

        This is the set-level "would require evicting a pinned model" condition: a
        candidate that cannot fit alongside the pinned set provably demands evicting
        one of those caller pins — which BASTION refuses to do (it sheds instead).
        """
        if candidate_model in self.vram._pinned:
            return False
        pinned = self._pinned_resident(resident_loaded)
        if not pinned:
            return False
        budget = self.config.gpu.max_vram_gb
        if budget <= 0:
            return False
        pinned_vram = sum(m.vram_gb for m in pinned)
        return (pinned_vram + self._candidate_vram_gb(candidate_model)) > budget

    def _pinned_oscillation_count(self, resident_loaded: list) -> int:
        now = time.monotonic()
        window = self.config.scheduler.swap_brake.infeasible_window_seconds
        total = 0
        for m in self._pinned_resident(resident_loaded):
            hist = self._evict_reload_history.get(m.name)
            if hist:
                while hist and (now - hist[0]) > window:
                    hist.popleft()
                total += len(hist)
        return total

    def _max_oscillation_count(self) -> int:
        """Max per-model evict↔reload oscillation count, UNFILTERED by ``vram._pinned``.

        The version-independent fallback signal (F-3). ``_pinned_oscillation_count``
        loops only over ``_pinned_resident`` models, so on an Ollama build without a
        parseable ``expires_at`` (``vram._pinned`` empty) it reads zero and the
        behavioral history is stranded. This reads the raw same-model evict↔reload
        history directly: a model BASTION evicted that keeps REAPPEARING resident is
        the fingerprint of a caller ``keep_alive`` pin regardless of whether its
        expiry timer is parseable. Window-pruned (mirrors the per-tick prune)."""
        now = time.monotonic()
        window = self.config.scheduler.swap_brake.infeasible_window_seconds
        best = 0
        for hist in self._evict_reload_history.values():
            while hist and (now - hist[0]) > window:
                hist.popleft()
            if len(hist) > best:
                best = len(hist)
        return best

    def _maybe_latch_infeasible(self, candidate: QueuedRequest, resident_loaded: list) -> bool:
        """Latch the CANDIDATE (never the pinned victim) when its load would require
        evicting an externally pinned model, OR the evict↔reload oscillation count
        crosses the behavioral threshold (set-level freeze)."""
        if not self.config.scheduler.pin_detection.enabled:
            return False
        threshold = self.config.scheduler.swap_brake.infeasible_evict_reload_threshold
        pinned = self._pinned_resident(resident_loaded)
        if pinned:
            # Pin metadata available: proactive overflow OR pinned-set oscillation.
            overflow = self._pinned_overflow(candidate.model, resident_loaded)
            behavioral = self._pinned_oscillation_count(resident_loaded) >= threshold
            if overflow or behavioral:
                names = ", ".join(f"'{m.name}'" for m in pinned)
                longer = self.config.scheduler.pin_detection.expires_horizon_seconds / 60
                self._keep_out(
                    candidate.model,
                    f"does not fit beside {names}, which Ollama was told to keep loaded: its "
                    f"keep_alive runs for more than {longer:.0f} minutes. Unload it, or set a "
                    "shorter keep_alive in the program that loads it or OLLAMA_KEEP_ALIVE on "
                    "the server",
                    beside=tuple(m.name for m in pinned),
                )
                return True
            return False
        # F-3 — no parseable expires_at (vram._pinned empty) ⇒ the pinned set is
        # invisible. Fall back to the version-independent same-model evict↔reload
        # oscillation signature so detection degrades to the behavioral signal, never
        # to "no protection" (spec F4 / PinDetectionConfig docstring). Where Ollama
        # gives every model an expires_at, none of them is pinned, and that stands.
        if (
            any(m.expires_at is None for m in resident_loaded)
            and self._max_oscillation_count() >= threshold
        ):
            self._keep_out(
                candidate.model,
                "has no room: another program loads a model again each time the broker unloads it",
            )
            return True
        return False

    def _hold(
        self, model: str, reason: str, beside: tuple[str, ...] = (), *, by_hand: bool = False,
    ) -> None:
        """Refuse a model until what is loaded changes, or for two minutes at most."""
        self._brake.note_infeasible(model)
        self._holds[model_key(model)] = _Hold(reason, beside, by_hand)
        for key in [k for k in self._holds if not self._brake.is_latched(k)]:
            del self._holds[key]

    def lift_hold(self, model: str) -> None:
        """Let a model in again that an operator unloaded. Any other hold stays."""
        hold = self._holds.get(model_key(model))
        if hold is not None and hold.by_hand:
            self._brake.unlatch(model)
            del self._holds[model_key(model)]

    def _keep_out(self, model: str, reason: str, beside: tuple[str, ...] = ()) -> None:
        """Hold a model, and refuse what is queued for it as well."""
        self._hold(model, reason, beside)
        logger.warning("Refusing '%s': it %s", model, reason)
        self._refuse_queued(model)

    def _refuse_queued(self, model: str) -> None:
        """Refuse the queued requests of a held model.

        Left in the queue they would wait until it gives up on them, and the oldest
        would win every pick and keep other models from loading.
        """
        if self._reject_fn is not None:
            for request in self.queue.remove_model(model):
                self._reject_fn(request.id, "kept_out")

    def _end_outdated_holds(self, resident_models: set[str]) -> None:
        """Let a refused model in again when what is loaded has changed.

        Or when a model that was kept loaded no longer is: the list of loaded models
        stays the same then. A busy one may be missing from Ollama's list for a moment.
        """
        self._brake.clear_on_residency_delta(resident_models)
        for key, hold in list(self._holds.items()):
            if any(
                name not in self.vram._pinned and not self._has_inflight_fn(name)
                for name in hold.beside
            ):
                self._brake.unlatch(key)
                del self._holds[key]

    def why_kept_out(self, model: str) -> str | None:
        """Why a model is refused now, or ``None`` when it is not."""
        hold = self._holds.get(model_key(model))
        if hold is None or not self._brake.is_latched(model):
            return None
        if hold.by_hand:
            left = self._brake.latched_for(model)
            return f"{hold.reason}, held for {left:.0f} s; POST /broker/preload loads it now"
        return hold.reason

    def _refuse_never_fits(self, model: str, need_gb: float, budget_gb: float) -> None:
        """Refuse a model larger than the whole budget, and fail its queued requests.

        Latching makes the proxy fast-shed new requests. The queued ones are
        failed now rather than left in place: the oldest would keep winning the
        pick and block every other swap until the queue timeout. Without a
        reject callback (bare scheduler, tests) they stay queued as before.
        """
        why = self.vram.over_budget(model) or NEEDS_MORE_THAN_BUDGET.format(model=model)
        self._hold(model, why.removeprefix(f"model '{model}' "))
        declared = registry_lookup(self.config.models, model) is not None
        source = (
            "its declared vram_gb" if declared
            else "an estimate (it is not in models[]); declare its measured vram_gb "
                 "if the estimate is wrong"
        )
        logger.warning(
            "Refusing '%s': it needs %.1f GB, more than the whole %.1f GB budget, "
            "so no eviction can make room. The size is %s",
            model, need_gb, budget_gb, source,
        )
        if self._reject_fn is None:
            return
        for request in self.queue.remove_model(model):
            self._reject_fn(request.id, "exceeds_vram_budget")

    def _is_feasible_candidate(self, model: str, resident_loaded: list) -> bool:
        """S4 HALF_OPEN feasible-probe filter: skip latched / pinned-evicting candidates."""
        if self._brake.is_latched(model):
            return False
        return not self._pinned_overflow(model, resident_loaded)

    def _peek_request_for_model(self, model: str) -> QueuedRequest | None:
        """Highest-priority queued request for a model WITHOUT dequeuing (read-only).

        Mirrors AffinityQueue.dequeue_for_model's selection without mutating the
        queue, so the S4 release-probe can present a specific feasible model's
        request to the swap path (which re-dequeues authoritatively downstream).
        """
        queues = getattr(self.queue, "_model_queues", None)
        if not queues:
            return None
        q = queues.get(model)
        if not q:
            return None
        now = steady_time()
        return max(q, key=lambda r: r.effective_priority(self.config.scheduler.aging_rate, now=now))

    def _best_priority_for_model(self, model: str, now: float) -> float:
        req = self._peek_request_for_model(model)
        if req is None:
            return 0.0
        return req.effective_priority(self.config.scheduler.aging_rate, now=now)

    def _update_brake_engage_snapshot(self) -> None:
        """S4 priority-aging snapshot + F4 fail-LOUD brake observability (every tick).

        S4: snapshot the priority-aging baseline on the CLOSED→engaged edge — at
        release exactly one swap is granted, and without this snapshot a low-base
        background request that merely aged DURING the brake could outrank the
        foreground request and reload a stale model, re-triggering the storm.

        F4: the incident's own failure mode was a guardrail that engaged SILENTLY.
        So push the brake-state gauge each tick, count the engage
        edge, emit ONE audit event on engage and on release (with brake duration +
        swaps granted while braked), and re-log any infeasible latch at WARNING on a
        throttled heartbeat (it otherwise logs once then sheds at debug).
        """
        snap = self._brake.snapshot()
        state = snap["state"]
        engaged = state in ("open", "half_open")

        # Gauges — pushed every tick so a dashboard sees the live brake state even on
        # a tick with no edge. unknown state string — skip rather than crash the loop
        with contextlib.suppress(ValueError):
            update_swap_brake_state(BrakeState(state).gauge_value)
        # Booked sizes, for the log and the audit trail. The gauge and /broker/status
        # give what Ollama reports, which the server publishes with every snapshot.
        pinned_gb = sum(self._candidate_vram_gb(m) for m in self.vram._pinned)
        # F5 — hold the force-release gauge high for the whole disabled window so a
        # dashboard shows the backstop is OFF, not just the instant it was issued.
        update_swap_brake_force_active(1.0 if snap.get("force_release_active") else 0.0)

        if engaged and self._engage_ranking is None:
            # CLOSED → engaged edge.
            now = steady_time()
            self._engage_ranking = {
                m: self._best_priority_for_model(m, now)
                for m in self.queue.get_models_with_requests()
            }
            self._brake_engaged_at = time.monotonic()
            self._swaps_during_brake = 0
            record_swap_brake_engaged()
            logger.warning(
                "Swap brake ENGAGED (%s): %s — pinned≈%.1f GB, rate=%.1f/min, backoff=%d",
                state, snap.get("reason", ""), pinned_gb,
                snap.get("windowed_rate_per_min", 0.0), snap.get("backoff_level", 0),
            )
            audit.emit(audit.EVENT_SWAP_BRAKE, {
                "transition": "engaged",
                "state": str(state),
                "reason": snap.get("reason", ""),
                "pinned_vram_gb": round(pinned_gb, 2),
                "latched": snap.get("latched", []),
            })
        elif not engaged and self._engage_ranking is not None:
            # engaged → released edge.
            duration = (
                time.monotonic() - self._brake_engaged_at
                if self._brake_engaged_at is not None else 0.0
            )
            logger.warning(
                "Swap brake RELEASED after %.1fs (%d swap(s) granted while braked)",
                duration, self._swaps_during_brake,
            )
            audit.emit(audit.EVENT_SWAP_BRAKE, {
                "transition": "released",
                "duration_seconds": round(duration, 2),
                "swaps_during_brake": self._swaps_during_brake,
            })
            self._engage_ranking = None
            self._brake_engaged_at = None

        # Throttled WARNING heartbeat: keep a sustained infeasible latch visible (it
        # logs once at WARNING then sheds at debug — the silent-degrade anti-pattern).
        latched = snap.get("latched") or []
        if latched:
            now_m = time.monotonic()
            if now_m - self._last_latch_warn_t >= _LATCH_WARN_INTERVAL_SECONDS:
                self._last_latch_warn_t = now_m
                logger.warning(
                    "Swap brake INFEASIBLE latch active: %s (demanded resident set "
                    "exceeds the %.1f GB budget; shedding these candidates)",
                    ", ".join(latched), self.config.gpu.max_vram_gb,
                )

    async def _select_swap_candidate(
        self, resident_models: set[str], leaving: Collection[str] = (),
    ) -> QueuedRequest | None:
        """Pick the swap target. While the brake is engaged, prefer a feasible,
        non-latched model ranked by the ENGAGE-time priority snapshot (S4) instead
        of the age-inflated live ranking, never spending the probe evicting a pin.

        Models in *leaving* are passed over: their work waits until they are gone."""
        now = time.monotonic()
        waiting = {m for m, note in self._no_room.items() if note.passed_over_until > now}
        waiting.update(leaving)
        base = self.queue.pick_next(self._current_model, skip=waiting)
        if base is None or self._engage_ranking is None:
            return base
        resident_loaded = await self.vram.get_loaded_models()
        if resident_loaded is None:
            return base
        nonres = [
            m for m in self.queue.get_models_with_requests()
            if m not in resident_models and m not in waiting
        ]
        feasible = [m for m in nonres if self._is_feasible_candidate(m, resident_loaded)]
        if not feasible:
            return base
        feasible.sort(key=lambda m: self._engage_ranking.get(m, 0.0), reverse=True)
        chosen = feasible[0]
        if base.model == chosen:
            return base
        return self._peek_request_for_model(chosen) or base

    async def _handle_swap_dispatch(self, candidate: QueuedRequest) -> bool:
        """Handle dispatch for a non-resident model that requires a swap.

        This is the serialized swap path extracted from _process_tick.
        When a VRAMManager is available, uses the assume/confirm/forget pattern
        to atomically reserve VRAM before loading, eliminating TOCTOU races.
        """
        # --- Brake PRE-GATE (cheap, pure peek; early-reject BEFORE any eviction
        # so a doomed swap never evicts a model). The AUTHORITATIVE acquire runs
        # inside the load serializer below. Both also keep the configured pause
        # between two loads (_get_swap_cooldown). ---
        pre = self._brake.peek(candidate.model)
        if pre.action != "proceed":
            # While the brake holds, drain the current (already-resident) model's
            # queue instead of swapping — co-resident dispatch loads nothing.
            current_depth = self.queue.model_queue_size(self._current_model)
            if (
                pre.action == "stall"
                and self._current_model is not None
                and current_depth > 0
                and not self._has_inflight_fn(self._current_model)
                and await self._is_ready(self._current_model)
            ):
                return await self._dispatch_for_model(self._current_model, needs_swap=False)
            if pre.action == "stall":
                record_cooldown_wait()
            else:  # an agent's request, or one from before the hold: nobody else gets here
                self._refuse_queued(candidate.model)
            logger.debug(
                "Swap brake %s for '%s' (pre-gate): %s",
                pre.action, candidate.model, pre.reason,
            )
            return False

        # The list may be a second old. If the model is there after all, this is no swap,
        # and the next tick sends it its request. If Ollama does not answer, nobody knows
        # what is on the card, and nothing is loaded on top of that.
        self.vram.residency_cache.invalidate()
        if await self.vram.residency_cache.get_resident_models() is None:
            self._set_stall("tracker_state_unknown", "Ollama /api/ps unreachable")
            return False
        if await self.vram.residency_cache.is_model_resident(candidate.model):
            return False

        # One size for this candidate across every gate below; the fresh variant
        # fetches on-disk sizes for an undeclared model, so the never-fits
        # refusal, the latch check and the reservation all book what admission
        # books.
        need_gb = await self.vram.fresh_estimate_vram_gb(candidate.model)

        # A candidate bigger than the whole budget cannot load however much is
        # evicted. Refuse it before the pinned-set check (so it is reported as
        # what it is) and before the reservation's evict-and-retry tears down
        # resident models for nothing.
        budget_gb = self.config.gpu.max_vram_gb
        if budget_gb > 0 and need_gb > budget_gb:
            self._refuse_never_fits(candidate.model, need_gb, budget_gb)
            return False

        # F4 — set-level infeasible detection BEFORE any reservation / eviction:
        # if satisfying this candidate would require evicting an externally pinned
        # model (pinned set overruns budget OR the pinned set is oscillating), LATCH
        # THE CANDIDATE (not the pinned victim) and refuse its requests with the
        # reason. We must never issue keep_alive=0 against a caller's pin (the
        # actual storm-stopper).
        resident_loaded = await self.vram.get_loaded_models()
        if resident_loaded is not None and self._maybe_latch_infeasible(candidate, resident_loaded):
            return False

        if resident_loaded is not None and self._still_no_room(
            candidate.model, need_gb, resident_loaded,
        ):
            return False

        # Log VRAM state before swap decision
        await self.vram.log_vram_snapshot("pre_swap", {
            "from_model": self._current_model or "none",
            "to_model": candidate.model,
            "queue_depth": self.queue.model_queue_size(candidate.model),
        })

        # --- VRAM reservation (assume/confirm/forget pattern) ---
        reservation = None
        if self.vram_manager is not None:
            # Book the size computed above (registry entry, else the tracker's
            # estimate), never the flat default: that under-books a large
            # undeclared model and over-books a small one.
            vram_bytes = int(need_gb * 1024 * 1024 * 1024)

            try:
                # F-2/F5 — is_swap=True marks the COLD-SWAP path: a transient
                # nvidia-smi miss fails CLOSED (blind on the dangerous path = stop),
                # degrading to the velocity brake only after K consecutive misses.
                # Without this the fail-closed/degrade-after-K/blind machinery is inert.
                reservation = await self.vram_manager.reserve(
                    candidate.model, vram_bytes, is_swap=True,
                )
            except GPUUnreadableError as exc:
                # Freeing memory cannot cure a missing reading: unload nothing and
                # let the next tick read the card again (ADR-014).
                self._refuse_blind_swap(candidate.model, str(exc))
                return False
            except NoVRAMFigureError as exc:
                # A host that has no figure to give, or a miss: the next try
                # decides. Unloading a model would not produce one either.
                logger.info("Swap to '%s' put off — %s", candidate.model, exc)
                return False
            except ValueError as exc:
                logger.warning(
                    "VRAM reservation failed for '%s': %s — trying to free VRAM",
                    candidate.model, exc,
                )
                # Evict models to make space, then retry reservation
                freed = await self._evict_for_model(candidate)
                if freed:
                    try:
                        reservation = await self.vram_manager.reserve(
                            candidate.model, vram_bytes, is_swap=True,
                        )
                    except GPUUnreadableError as exc2:
                        self._refuse_blind_swap(candidate.model, str(exc2))
                        return False
                    except ValueError as exc2:
                        logger.error(
                            "Cannot reserve VRAM for '%s' after eviction: %s",
                            candidate.model, exc2,
                        )
                        return False
                else:
                    return False
        else:
            # Fallback: original can_load_model check (no VRAMManager)
            can_load, vram_reason = await self.vram.can_load_model(candidate.model)
            if not can_load and vram_reason.startswith(GPU_UNREADABLE_PREFIX):
                self._refuse_blind_swap(candidate.model, vram_reason)
                return False
            if not can_load:
                logger.warning(
                    "Cannot load model '%s': %s — trying to free VRAM",
                    candidate.model, vram_reason,
                )
                freed = await self._evict_for_model(candidate)
                if not freed:
                    return False

        # Re-check GPU health immediately before the swap. The top-of-tick
        # gate ran many awaits ago (cooldown wait, eviction, VRAM
        # reservation); a GPU that transitioned hot in that window must
        # abort here — a load must not start on a card that is
        # already over its limit.
        self._no_room.pop(candidate.model, None)  # there is room now
        if not await self._card_takes_a_load(reservation):
            return False

        # Perform the swap. The load serializer is THE single chokepoint; the
        # brake's AUTHORITATIVE acquire()+record_load() run inside it on every
        # branch (R2-1). This both closes the peek→load TOCTOU (only one task
        # holds the serializer; the first record_load advances the brake and a
        # racing second task re-checks and stalls) AND keeps the no-VRAMManager
        # path braked. We never sleep inside the serializer on a stall —
        # min-spacing is realized by the scheduler's tick retries.
        #
        # DURATION NOTE (NH-6): `_dispatch(..., needs_swap=True)` BLOCKS until the
        # inference completes (server `_dispatch_request`: serialize Ollama access
        # across a model transition), so the serializer is held for the whole
        # load+inference, not just the cold load. This is intentional (no concurrent
        # Ollama access mid-swap), but a long swap-in inference therefore delays the
        # next swap and both `/broker/preload` routes (which share this serializer).
        # Co-resident (Phase-1) dispatch never holds it, so steady-state throughput
        # is unaffected; only swap-needing work queues behind an in-progress swap.
        logger.info(
            "Model swap: %s -> %s (queue depth for new: %d)",
            self._current_model, candidate.model,
            self.queue.model_queue_size(candidate.model),
        )
        previous_model = self._current_model
        from_model = previous_model or "none"

        waited = self._load_serializer.locked()
        async with self._load_serializer:
            # The load this one waited for may have knocked the card off the bus.
            if waited and not await self._card_takes_a_load(reservation):
                return False
            # S5/R1-2 — forward the F5 hardware-gate-blind signal to the sensor-
            # independent brake at the chokepoint, so refill HALVES exactly when
            # nvidia-smi goes dark; recovery (blind False) restores full refill.
            # (vram.py never imports swapbrake — this scheduler forward is the only
            # cross-layer link.)
            if self.vram_manager is not None:
                self._brake.set_hw_degraded(self.vram_manager.hardware_gate_blind)
            auth = self._brake.acquire(candidate.model)
            if auth.action != "proceed":
                # Lost the race / brake opened or latched in the await window —
                # back out cleanly WITHOUT recording the swap (a stalled swap
                # must not inflate _total_swaps or the swap-rate window).
                if self.vram_manager is not None and reservation is not None:
                    await self.vram_manager.release(reservation)
                logger.debug(
                    "Swap brake %s for '%s' (authoritative): %s",
                    auth.action, candidate.model, auth.reason,
                )
                return False

            loaded_before = await self.vram.get_loaded_vram_gb()

            # Proactive eviction: keep resident count <= max_loaded_models. Skip
            # when tracker state is unknown (cannot decide without ground truth).
            max_loaded = self.config.scheduler.ollama_max_loaded_models
            unloading = False
            resident_after = await self.vram.get_loaded_models()
            if resident_after is not None and len(resident_after) > max_loaded:
                excess = [
                    m for m in resident_after
                    if m.name != candidate.model
                    # F4 — never proactively evict an externally pinned model.
                    and m.name not in self.vram._pinned
                    and not (
                        (info := registry_lookup(self.config.models, m.name))
                        and info.always_allowed
                    )
                    and not (
                        self._reservation_check_fn
                        and self._reservation_check_fn(m.name)
                    )
                    and not self._has_inflight_fn(m.name)
                ]
                excess.sort(key=lambda m: (self.queue.model_queue_size(m.name), m.vram_gb))
                evict_count = len(resident_after) - max_loaded
                for m in excess[:evict_count]:
                    unloading = True
                    logger.info(
                        "Proactive eviction: unloading '%s' (resident=%d > max=%d)",
                        m.name, len(resident_after), max_loaded,
                    )
                    await self._unload_model(m.name)
                    if self._swap_has_to_end(candidate.model):
                        # Not all of them are gone. Even if the card recovers at
                        # once, the next tick has to start over.
                        self._brake.abort_probe()
                        if self.vram_manager is not None and reservation is not None:
                            await self.vram_manager.release(reservation)
                        return False
            # That took seconds. A card that dropped out meanwhile gets no load, and
            # the swap brake gets back the trial it may have granted.
            if unloading and not await self._card_takes_a_load(reservation):
                self._brake.abort_probe()
                return False
            if self._nobody_waits_for(candidate.model):
                self._brake.abort_probe()
                if self.vram_manager is not None and reservation is not None:
                    await self.vram_manager.release(reservation)
                return False

            # Committed to the swap — record the transition accounting now.
            audit.emit(audit.EVENT_SWAP, {
                "from_model": from_model,
                "to_model": candidate.model,
                "queue_depth": self.queue.model_queue_size(candidate.model),
                "vram_before_gb": round(loaded_before, 2),
            })
            # Vision C schema-frozen metric: bastion_model_swap_total
            # reason="scheduler_pick"; the eviction path uses reason="eviction".
            record_model_swap(
                from_model=previous_model,
                to_model=candidate.model,
                reason="scheduler_pick",
            )
            self._current_model = candidate.model
            self._total_swaps += 1

            swap_start = time.monotonic()
            # NH-1 — advance the min-spacing floor at the GPU-I/O ISSUE point, so a
            # load that is issued and then FAILS (record_load never fires) still
            # spaces the next attempt instead of permitting an immediate second load.
            self._brake.note_load_issued(candidate.model)
            # The dispatch below ends with the whole answer. Until then, what held this
            # model back would be told as if it still did.
            self._set_stall("")
            try:
                result = await self._dispatch_for_model(candidate.model, needs_swap=True)
                self.vram.residency_cache.invalidate()
                record_model_swap_duration(candidate.model, time.monotonic() - swap_start)
                if result:
                    # Debit the brake token at the true GPU-I/O point.
                    self._brake.record_load(candidate.model)
                    # F4 — count swaps GRANTED while the brake is engaged (only the
                    # success path: a stall returns False before record_load and an
                    # aborted probe takes the else/except path, so neither inflates
                    # this; it feeds the release audit event's swaps_during_brake).
                    if self._engage_ranking is not None:
                        self._swaps_during_brake += 1
                    if self.vram_manager is not None and reservation is not None:
                        await self.vram_manager.commit(reservation)
                    if not self._last_was_answered:
                        self._note_failed_swap(candidate.model)
                else:
                    # F-1 — acquire() above may have granted the single HALF_OPEN
                    # probe (auth.action=="proceed"), but the dispatch did not record
                    # a load (queue swept by TTL → dequeue None → result False). Abort
                    # the orphaned probe so the brake re-OPENs instead of wedging
                    # forever at "half-open probe in flight" (no-op outside HALF_OPEN).
                    self._brake.abort_probe()
                    if self.vram_manager is not None and reservation is not None:
                        await self.vram_manager.release(reservation)
                return result
            except Exception:
                # F-1 — same orphaned-probe recovery on the raising path (an await
                # after acquire() failed before record_load). Re-OPEN, then re-raise.
                self._brake.abort_probe()
                if self.vram_manager is not None and reservation is not None:
                    await self.vram_manager.release(reservation)
                raise

    def _note_failed_swap(self, model: str) -> None:
        """The request this swap was made for came back with an error.

        So the model is probably not loaded, and its next requests must not get the
        bonus of one that is. The swap still counts and keeps its brake token: the
        card did the work. The booking stays until Ollama's next list, which knows
        better than an error code whether the model is there.
        """
        self._failed_swaps += 1
        if self._current_model == model:
            self._current_model = None
        logger.warning("The first request after the swap to '%s' failed", model)
        audit.emit("swap_failed", {"model": model, "failed_swaps": self._failed_swaps})

    async def _card_takes_a_load(self, reservation: VRAMReservation | None) -> bool:
        """Read the card for a model load; on a refusal say why and undo the booking."""
        gpu_safe, reason = await check_gpu_safe(self.config.gpu, for_load=True)
        if gpu_safe:
            return True
        unreadable = reason.startswith(GPU_UNREADABLE_PREFIX)
        if self._set_stall("gpu_unknown" if unreadable else "gpu_unsafe", reason):
            logger.warning("Swap aborted — GPU unsafe at dispatch time: %s", reason)
        if self.vram_manager is not None and reservation is not None:
            await self.vram_manager.release(reservation)
        return False

    async def _evict_for_model(self, candidate: QueuedRequest) -> bool:
        """Evict resident models to make VRAM space for a candidate model.

        Queries all resident models, evicts strategically (preferring models with
        no queued requests, then smallest VRAM first), and waits for VRAM
        convergence after each eviction if VRAMManager is available.

        Returns True if enough VRAM was freed, False otherwise.
        """
        resident = await self.vram.get_loaded_models()
        if resident is None:
            logger.warning(
                "_evict_for_model: tracker state unknown for '%s' — refusing to "
                "evict on unknown state; caller will retry",
                candidate.model,
            )
            return False
        evictable = self._evictable_for(candidate.model, resident)
        # Sort: prefer evicting models with no queued requests, then smallest VRAM first
        evictable.sort(key=lambda m: (self.queue.model_queue_size(m.name), m.vram_gb))
        free_gb = await self.vram.free_on_card_gb()
        if self._no_room_even_after(candidate.model, resident, evictable, free_gb):
            return False
        self._warn_if_only_bookings_clash(candidate.model, resident)

        evicted_count = 0
        for model_to_evict in evictable:
            # Each unload takes seconds. On a card that can't take the load any more,
            # the next one would cost a model its place and gain nothing.
            if self._swap_has_to_end(candidate.model):
                return False
            if not await self._unload_model(model_to_evict.name):
                # Failed/deferred unload — no VRAM freed, so skip the
                # convergence wait and the can_load_model retry. Try the
                # next candidate. Avoids counting a no-op as eviction
                # progress.
                continue
            evicted_count += 1

            # Wait for VRAM to stabilize after unload
            if self.vram_manager is not None:
                await self.vram_manager.wait_for_vram_convergence()
            else:
                await asyncio.sleep(0.5)  # Brief pause for VRAM to free

            can_load, vram_reason = await self.vram.can_load_model(candidate.model)
            if can_load:
                self._eviction_stuck_streak.pop(candidate.model, None)
                return True
            if vram_reason.startswith(GPU_UNREADABLE_PREFIX):
                self._refuse_blind_swap(candidate.model, vram_reason)
                return False
            if vram_reason == VRAM_STATE_UNKNOWN_REASON:
                # Tracker state became unknown mid-eviction: further unloads
                # cannot make can_load_model pass and would tear down
                # residents pointlessly during an Ollama transition. Stop;
                # the caller retries when state is known again.
                logger.warning(
                    "_evict_for_model: tracker state unknown mid-eviction for "
                    "'%s' (after %d eviction(s)) — stopping eviction loop",
                    candidate.model, evicted_count,
                )
                return False

        # The last try took seconds too. If the card changed meanwhile, that is the
        # reason to show, and not the room.
        if self._swap_has_to_end(candidate.model):
            return False

        # T3.2: suppress per-tick spam.  Log loudly the first time, then a
        # heartbeat every ~10s (100 ticks at 0.1s loop_interval) while stuck;
        # cleared on success above so the next genuine failure logs again.
        streak = self._eviction_stuck_streak.get(candidate.model, 0) + 1
        self._eviction_stuck_streak[candidate.model] = streak
        if streak == 1:
            logger.error(
                "Cannot load '%s' after evicting %d models "
                "(entering stuck streak; will suppress until cleared)",
                candidate.model, evicted_count,
            )
        elif streak % 100 == 0:
            logger.warning(
                "Still cannot load '%s' after %d consecutive eviction attempts; "
                "all resident models appear to be in-flight or reserved",
                candidate.model, streak,
            )
        return False

    def _evictable_for(self, model: str, resident: list[LoadedModel]) -> list[LoadedModel]:
        """The loaded models that may be unloaded now to make room for *model*."""
        return [
            m for m in resident
            if m.name != model
            # F4 — never evict an externally pinned model (caller keep_alive=-1);
            # fighting the pin with keep_alive=0 is exactly the storm BASTION must
            # stop. The candidate is latched INFEASIBLE upstream instead.
            and m.name not in self.vram._pinned
            # Tag-aware: an always_allowed model resident as 'name:latest'
            # must not become evictable because the registry key is untagged.
            and not (
                (info := registry_lookup(self.config.models, m.name))
                and info.always_allowed
            )
            and not (self._reservation_check_fn and self._reservation_check_fn(m.name))
            and not self._has_inflight_fn(m.name)  # Never evict in-flight models
        ]

    def _still_no_room(self, model: str, need_gb: float, resident: list[LoadedModel]) -> bool:
        """True while a model that found no room at its last try would find none now.

        A full try reads the card three times, and a model that waits for a busy one is
        tried at every turn of the loop. This looks at the figures already at hand. It
        can only say "wait": once there may be room, or it seems that none is coming, the
        full try decides, on readings of its own.
        """
        at_hand = reading_to_reuse()
        if at_hand is None or model not in self._no_room:
            return False
        free_gb = None if at_hand.vram_free_mb is None else at_hand.vram_free_mb / 1024.0
        if self.vram_manager is not None:
            # A load that fits as things are asks the ledger and the card, and not the
            # measured sizes, which can lie a little above what the ledger has booked.
            on_ledger = int(need_gb * 1024 ** 3) <= self.vram_manager.available_vram
            margin_gb = self.config.gpu.hardware_margin_gb
            if on_ledger and (free_gb is None or free_gb >= need_gb + margin_gb):
                return False
        return self._no_room_even_after(
            model, resident, self._evictable_for(model, resident), free_gb, at_hand=True,
        )

    def _no_room_even_after(
        self, model: str, resident: list[LoadedModel], evictable: list[LoadedModel],
        free_gb: float | None, *, at_hand: bool = False,
    ) -> bool:
        """True when unloading every idle model would still leave too little room.

        Then nothing is unloaded: it would cost those models their place and gain
        nothing. Both limits count. The card's own figure sees memory held by
        another program, which is on no ledger; the budget is often reached first
        on a card that Ollama has to itself. When not even the busy models would
        make room, this model is passed over for a while so that it does not hold
        up others; otherwise it keeps its place in line, because room is coming.

        Also true when the card can't be read: nothing is unloaded blind (ADR-014).
        *free_gb* is the card's own figure for its free memory, ``None`` when it has none.
        With *at_hand* that figure is from before *resident* was listed, and no model is
        passed over on it: one that Ollama has just dropped is on neither.
        """
        if free_gb is None:
            blind = load_block_reason(self.config.gpu)
            if blind is not None:
                self._refuse_blind_swap(model, blind)
                return True
        size_gb = self.vram.estimate_vram_gb(model)
        on_card_gb = size_gb + self.config.gpu.hardware_margin_gb
        # With nothing left to unload there is no unmeasured rest to hope for.
        slack_gb = _ROOM_SLACK_GB if evictable else 0.0

        def limit_reached(unloaded: list[LoadedModel]) -> str | None:
            """The limit that still has no room with these models gone, if any."""
            gone_gb = sum(m.vram_gb for m in unloaded)
            if free_gb is not None and free_gb + gone_gb + slack_gb < on_card_gb:
                return "card_full"
            if self._budget_left_gb(model, resident, unloaded) + _ROUNDING_GB < size_gb:
                return "budget_full"
            return None

        limit = limit_reached(evictable)
        if limit is None:
            return False
        movable = [
            m for m in resident
            if m.name not in self.vram._pinned
            and not (
                (info := registry_lookup(self.config.models, m.name)) and info.always_allowed
            )
            # An agent may hold it for minutes, and nobody knows when it lets go.
            and not (self._reservation_check_fn and self._reservation_check_fn(m.name))
        ]
        never = limit_reached(movable) is not None
        if never and at_hand:
            return False
        idle_gb = sum(m.vram_gb for m in evictable)
        if limit == "card_full":
            detail = (
                f"{model} needs {on_card_gb:.1f} GB with its margin "
                f"(gpu.hardware_margin_gb {self.config.gpu.hardware_margin_gb:g}); "
                f"the card has {free_gb:.1f} GB free"
            )
        else:
            left_gb = max(0.0, self._budget_left_gb(model, resident, []))
            detail = f"{model} needs {size_gb:.1f} GB; the memory budget has {left_gb:.1f} GB left"
        detail += f", and unloading every idle model would add {idle_gb:.1f} GB"
        kept = [
            m for m in resident
            if m.name not in self.vram._pinned  # a client's keep_alive holds those anyway
            and (info := registry_lookup(self.config.models, m.name)) and info.always_allowed
        ]
        # Named only when they are what is in the way for good: the reader will take the
        # flag out. A busy or leased model counts as one that leaves, because it will.
        leave = [m for m in resident if m.name not in self.vram._pinned and m not in kept]
        if kept and limit_reached(leave) is not None and limit_reached([*leave, *kept]) is None:
            detail += f"; always_allowed keeps {', '.join(m.name for m in kept)} loaded"
        if model not in self._no_room:
            logger.warning("No room for a model, unloading nothing — %s", detail)
        self._no_room[model] = _NoRoom(
            stall_code=limit,
            detail=detail,
            noted_at=_note_clock(),
            passed_over_until=time.monotonic() + _NO_ROOM_RETRY_SECONDS if never else 0.0,
        )
        return True

    def _warn_if_only_bookings_clash(self, model: str, resident: list[LoadedModel]) -> None:
        """Say, once for a model, that it would fit beside the others by Ollama's figures.

        A size that is declared too high then costs a swap each time they are used in turn.
        """
        left_gb = self.config.gpu.max_vram_gb - self.vram.estimate_vram_gb(model)
        booked_gb = sum(m.vram_gb for m in resident)
        reported_gb = sum(m.size_vram / 1024**3 if m.size_vram else m.vram_gb for m in resident)
        if model in self._booked_too_high_for or not reported_gb <= left_gb < booked_gb:
            return
        self._booked_too_high_for.add(model)
        logger.warning(
            "Making room for '%s', which would fit by Ollama's figures: it reports %.1f GB for "
            "what is loaded, and %.1f GB are booked (%s). If nvidia-smi agrees with Ollama, "
            "declare less, or these models are swapped each time",
            model, reported_gb, booked_gb,
            ", ".join(f"{m.name}: {m.vram_gb:.1f}" for m in resident),
        )

    def _budget_left_gb(
        self, model: str, resident: list[LoadedModel], unloaded: list[LoadedModel],
    ) -> float:
        """Budget open for *model* once *unloaded* are gone, by the two checks a load meets."""
        left_gb = math.inf
        known = registry_lookup(self.config.models, model)
        if not (known and known.always_allowed):  # those skip the first check
            gone = {m.name for m in unloaded}
            left_gb = self.config.gpu.max_vram_gb - sum(
                m.vram_gb for m in resident if m.name not in gone
            )
        if self.vram_manager is not None:
            booked = self.vram_manager.available_without(m.name for m in unloaded)
            left_gb = min(left_gb, booked / (1024 ** 3))
        return left_gb

    def _nobody_waits_for(self, model: str) -> bool:
        """True when the requests a swap was for have gone, with their clients or in a stop."""
        if self.queue.model_queue_size(model):
            return False
        logger.info("Swap to '%s' given up: nobody waits for it any more", model)
        return True

    def _swap_has_to_end(self, model: str) -> bool:
        """True when nothing more may be unloaded for *model*, and note why.

        For the moments between two unloads: nobody may wait for it any more, or the
        latest reading of the card says no. It starts no query: the unload before it
        has just read the card, and so has every check for room. The request stays in
        the queue, and every new try reads the card again.

        High power is no reason here. A busy card sits right at its limit, one reading
        over it is often gone a second later, and starting the swap over each time would
        only make the request wait. The check just before the load judges both.
        """
        if self._nobody_waits_for(model):
            return True
        blind = load_block_reason(self.config.gpu)
        if blind is not None:
            self._refuse_blind_swap(model, blind)
            return True
        hot = gpu_limit_reason(self.config.gpu, heat_only=True)
        if hot is None:
            return False
        if self._set_stall("gpu_unsafe", hot):
            logger.warning("Swap to '%s' put off — %s", model, hot)
        return True

    def _refuse_blind_swap(self, model: str, reason: str) -> None:
        """Note that a swap was put off because the card can't be read."""
        if self._set_stall("gpu_unknown", reason):
            logger.warning("Swap to '%s' put off — %s", model, reason)

    async def _dispatch_for_model(self, model: str, needs_swap: bool = True) -> bool:
        """Dequeue and dispatch the highest-priority request for a model.

        Parameters
        ----------
        model : str
            Model to dispatch for.
        needs_swap : bool
            Whether a model swap is needed. Passed through to _dispatch_request
            to determine blocking vs non-blocking dispatch.
        """
        if model_key(model) in self._unloading:
            return False
        request = self.queue.dequeue_for_model(model)
        if request is None:
            return False
        key = model_key(model)
        self._last_start, self._last_started = time.monotonic(), key
        self._no_room.pop(model, None)  # it is loaded, or about to be
        self._leaves_by.pop(key, None)
        self._told_to_leave.discard(key)
        if _NO_KEEP_ALIVE.search(request.body):
            self._told_to_leave.add(key)

        # Vision C schema-frozen metric: bastion_request_queue_wait_seconds
        # Record the time the request spent in the affinity queue. submitted_at
        # is the enqueue timestamp (Pydantic default at construction).
        wait_seconds = max(0.0, request.age_seconds)
        record_queue_wait(
            model=request.model,
            priority=request.tier.value,
            wait_seconds=wait_seconds,
        )

        try:
            logger.debug(
                "Dispatching %s -> %s (age=%.1fs, priority=%.1f, blocking=%s)",
                request.id, request.model, request.age_seconds,
                request.effective_priority(self.config.scheduler.aging_rate),
                needs_swap,
            )
            answered = await self._dispatch(request, needs_swap=needs_swap)
            self._last_was_answered = answered is not False
            self._total_dispatched += 1
            return True
        except Exception as e:
            logger.error("Dispatch failed for request %s: %s", request.id, e)
            # Clean up tracking state so request doesn't become a ghost
            if self._dispatch_error_fn:
                self._dispatch_error_fn(request.id)
            return False

    # ── Model management helpers ───────────────────────────────────

    async def _unload_model(self, model: str) -> bool:
        """Unload a model from VRAM with logging.

        Checks for active A2A reservations and in-flight requests before unloading.
        Releases VRAMManager allocation so the ledger stays in sync with reality.

        Returns
        -------
        bool
            True only when VRAM was actually freed (Ollama confirmed unload
            and the ledger was updated). False for deferred evictions (active
            reservation, in-flight request), for a card that can't be read or
            is too hot, and for unload failures. Callers
            in the eviction loop must check this so a failed unload is not
            counted as progress.
        """
        # Check if model has an active reservation (A2A integration)
        if self._reservation_check_fn and self._reservation_check_fn(model):
            logger.info("Deferring eviction of '%s' — active A2A reservation", model)
            return False

        # Check if model has in-flight inference requests
        if self._has_inflight_fn(model):
            logger.info("Deferring eviction of '%s' — in-flight inference request", model)
            return False

        free_before = await self.vram.free_on_card_gb() if self.vram_manager is not None else None
        # With the ledger on that was a new reading, and the last one before the model
        # goes. Both swap loops stop on it, by :meth:`_swap_has_to_end`.
        stop = load_block_reason(self.config.gpu) or gpu_limit_reason(
            self.config.gpu, heat_only=True,
        )
        if stop is not None:
            logger.warning("Not unloading '%s' — %s", model, stop)
            return False
        logger.info("Unloading model '%s' to free VRAM", model)
        success = await self.vram.unload_model(model)
        if success:
            # Two-token accounting: a BASTION-initiated unload is a real residency
            # transition (count_evictions). External (Ollama-timeout)
            # unloads are NOT recorded here — only ones BASTION drove.
            self._brake.record_unload(model)
            # F4 — watch for a same-model REAPPEARANCE next tick (evict↔reload
            # oscillation = an externally pinned working set BASTION is fighting).
            self._recently_unloaded[model] = time.monotonic()
            # Vision C: count the eviction as a model transition with
            # reason="eviction" (no to_model in the strict sense; we use
            # "_none" to signal the unloaded slot, mirroring the from_model
            # convention for idle-load).
            record_model_swap(
                from_model=model,
                to_model="_none",
                reason="eviction",
            )
            if self._current_model == model:
                self._current_model = None
            # Release VRAMManager allocation so the ledger reflects the unload
            if self.vram_manager is not None:
                freed_gb = await self.vram_manager.release_model(model) / (1024 ** 3)
                await self.vram_manager.wait_for_vram_convergence(
                    at_least_gb=(
                        None if free_before is None
                        else free_before + freed_gb * _UNLOAD_SHOWS_FRACTION
                    ),
                )
            return True
        logger.warning("Failed to unload model '%s'", model)
        return False

    async def unload_model_admin(self, model: str) -> tuple[str, dict]:
        """Operator-driven unload with safety checks and ledger release.

        Mirrors the safety logic in :meth:`_unload_model` but returns a
        discriminated outcome so the admin API can map it to honest HTTP
        statuses (409 for in-use, 200 for confirmed unload, 500 for tracker
        failure).  Also releases the VRAMManager allocation on success so the
        ledger stays consistent with reality (the private path missed this for
        user-driven unloads pre-2026-05-19).

        Returns
        -------
        tuple[str, dict]
            ``(status, details)`` where status is one of:
            ``"unloaded"``    - confirmed gone from /api/ps; VRAMManager released.
            ``"reserved"``    - active A2A reservation; unload deferred.
            ``"inflight"``    - in-flight inference request; unload deferred.
            ``"failed"``      - vram tracker reported failure or could not confirm
                                the model left /api/ps within the timeout.
        """
        model = canonical_model_name(model)
        if self._reservation_check_fn and self._reservation_check_fn(model):
            return ("reserved", {"model": model, "reason": "active A2A reservation"})
        if self._has_inflight_fn(model):
            return ("inflight", {"model": model, "reason": "in-flight inference request"})

        loaded = await self.vram.get_loaded_models()
        if self._has_inflight_fn(model):  # started while Ollama was asked
            return ("inflight", {"model": model, "reason": "in-flight inference request"})
        key = model_key(model)
        # Unknown counts as loaded: better one hold too many than none.
        was_loaded = loaded is None or key in {model_key(m.name) for m in loaded}
        self._unloading.add(key)
        try:
            confirmed = await self.vram.unload_model(model)
        finally:
            self._unloading.discard(key)
        if not confirmed:
            return (
                "failed",
                {
                    "model": model,
                    "reason": (
                        "Ollama did not confirm unload within the configured timeout; "
                        "the model may still be resident"
                    ),
                },
            )

        if not was_loaded:
            return ("unloaded", {"model": model})  # nothing left the card

        record_model_swap(from_model=model, to_model="_none", reason="eviction")
        # D4 two-token accounting — an admin unload is a real residency
        # transition; debit it like the internal _unload_model path so looped
        # admin unloads stay visible to the velocity budget.
        self._brake.record_unload(model)
        # F4 — pair operator force-unload with "refuse this model's next loads" so
        # the keep_alive=0 force isn't instantly re-pinned by a caller's
        # last-writer-wins keep_alive=-1. (The latch baseline excludes the model
        # itself, so the unload's own residency delta cannot clear it next tick.)
        self._hold(model, "was unloaded by an operator", by_hand=True)
        if self._current_model == model:
            self._current_model = None
        if self.vram_manager is not None:
            await self.vram_manager.release_model(model)
            await self.vram_manager.wait_for_vram_convergence()
        return ("unloaded", {"model": model})

    async def _sync_current_model(self) -> None:
        """Detect which model is currently loaded in Ollama.

        Called on startup to sync scheduler state with Ollama's actual state.
        S3: With residency-aware scheduling, we pick the largest loaded model
        as the initial "current" model for affinity bonus purposes. The actual
        residency tracking is handled by VRAMTracker's residency cache.
        """
        # Seed the brake "just swapped" so a post-restart first swap is SPACED,
        # not free: a restart otherwise leaves
        # _last_swap_time=0.0 (= infinite elapsed) while the caller's keep_alive
        # pins survive in Ollama — so a broker that restarts again and again
        # could swap at full speed, with no brake at all.
        self._brake.seed_just_swapped()
        try:
            loaded = await self.vram.get_loaded_models()
            if loaded:
                # Pick the largest loaded model as initial "current" for affinity
                largest = max(loaded, key=lambda m: m.vram_gb)
                self._current_model = largest.name
                # Set swap time baseline so first non-resident swap respects cooldown
                self._last_swap_time = time.monotonic()
                logger.info(
                    "Synced with Ollama: %d models loaded, current='%s' (%.1f GB)",
                    len(loaded), largest.name, largest.vram_gb,
                )
            else:
                self._current_model = None
                logger.info("Synced with Ollama: no models loaded")
        except Exception as e:
            logger.warning("Failed to sync model state from Ollama: %s", e)
            self._current_model = None
