"""Swap-velocity circuit breaker — the swap limit that needs no sensor (F1/F2/F4).

One machine rebooted hard in 2026-06 while models were swapped fast. Each swap was
correct on its own and the card's memory was not over-booked. The cause is not known
(docs/crash-prevention.md); bounding the swap rate is a cautious guess.
This module counts BASTION's OWN residency transitions on an injected monotonic
clock, so it keeps working when nvidia-smi and ``/api/ps`` both give no answer.

Three composed layers (see the design spec, §1):
  1. **Min-spacing floor** between cold *loads*.
  2. **Token bucket** — bounds the sustained average (drains *during* a burst).
  3. **CLOSED→THROTTLED→OPEN→HALF_OPEN** state machine — a hard pause with
     hysteresis + exponential backoff.

Plus a candidate-keyed **set-level infeasible latch** (F4): once BASTION detects
that satisfying the demanded resident set would require evicting an externally
pinned model, it sheds the offending candidate instead of thrashing.

Design contract (load-bearing):
  - **Every method is strictly synchronous** (zero ``await``). Each call is atomic
    under asyncio; the only async serialization is the scheduler-owned load
    serializer, inside which the authoritative ``acquire()``+``record_load()`` run.
  - **All clock deltas are clamped ``max(0.0, now - last)``** so a backward NTP step
    / suspend-resume cannot silently disable the brake.
  - ``acquire()`` is the authoritative gate but **never debits a token**;
    ``record_load()`` debits at the true GPU-I/O point. ``peek()`` is a pure,
    side-effect-free variant for the scheduler's cheap pre-eviction early-reject.
"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from bastion.modelname import model_key
from bastion.models import SwapBrakeConfig

_WINDOW_SECONDS = 60.0  # rolling window for the per-minute rate (release hysteresis)
_PAUSE = "pause between two loads"  # the configured one, scheduler.cooldown_seconds


class BrakeState(StrEnum):
    CLOSED = "closed"        # healthy; swaps allowed subject to spacing + tokens
    THROTTLED = "throttled"  # soft-limiting (spacing/bucket), will self-resolve
    OPEN = "open"            # hard pause for the cooloff window
    HALF_OPEN = "half_open"  # post-cooloff; grants exactly one probe

    @property
    def gauge_value(self) -> float:
        """Numeric for the ``bastion_swap_brake_state`` gauge, severity-ASCENDING
        (higher = more engaged) so a dashboard alerts by thresholding upward:
        CLOSED 0 < THROTTLED 1 < HALF_OPEN 2 < OPEN 3."""
        return _BRAKE_STATE_GAUGE[self]


_BRAKE_STATE_GAUGE: dict[BrakeState, float] = {
    BrakeState.CLOSED: 0.0,
    BrakeState.THROTTLED: 1.0,
    BrakeState.HALF_OPEN: 2.0,
    BrakeState.OPEN: 3.0,
}


@dataclass
class BrakeDecision:
    """Outcome of a brake gate check."""
    action: Literal["proceed", "stall", "shed"]
    reason: str
    retry_after_s: float


class SwapBrake:
    """Sensor-independent swap-velocity circuit breaker.

    Parameters
    ----------
    cfg : SwapBrakeConfig
        Brake tuning (portable floors; calibrated down via ``--stress-test``).
    clock : Callable[[], float]
        Monotonic clock source. Injected for deterministic testing; defaults to
        ``time.monotonic`` (NEVER ``time.time`` — a wall-clock step would disarm
        the brake).
    pause : Callable[[], float]
        The configured pause between two loads now, in seconds. It holds whatever
        state the brake is in, and also when the brake is switched off.
    on_load : Callable[[str], None]
        Told of every load the broker begins, a swap or a preload.
    """

    def __init__(
        self, cfg: SwapBrakeConfig, clock: Callable[[], float] = time.monotonic,
        *, pause: Callable[[], float] = lambda: 0.0,
        on_load: Callable[[str], None] = lambda model: None,
    ) -> None:
        self._cfg = cfg
        self._clock = clock
        self._pause = pause
        self._on_load = on_load
        now = clock()

        self._state: BrakeState = BrakeState.CLOSED
        self._tokens: float = float(cfg.bucket_capacity)
        self._last_refill_t: float = now
        self._last_load_t: float | None = None  # None ⇒ no spacing constraint yet
        self._state_entered_t: float = now
        self._brake_until: float = 0.0
        self._backoff_level: int = 0
        self._empty_since: float | None = None
        self._hw_degraded: bool = False
        self._drain_active: bool = False

        self._window: deque[float] = deque()  # transition timestamps (loads + counted unloads)

        # HALF_OPEN probe lifecycle
        self._probe_outstanding: bool = False
        self._half_open_probe_used: bool = False

        # Candidate-keyed set-level infeasible latch: model -> TTL-expiry (monotonic)
        # Keyed by model_key: Ollama ignores capitals, so a latch must hold for
        # every spelling of the model it was set for.
        self._infeasible: dict[str, float] = {}
        self._latched_as: dict[str, str] = {}
        self._latch_baseline: dict[str, frozenset[str]] = {}
        self._last_resident: frozenset[str] | None = None

        # Auto-expiring admin override
        self._force_release_until: float = 0.0
        self._force_engage_until: float = 0.0

    # ── internal helpers (all sync) ────────────────────────────────────

    def _refill_rate_per_sec(self) -> float:
        rate = self._cfg.refill_per_minute / 60.0
        if self._hw_degraded:
            rate *= self._cfg.degraded_refill_factor
        return rate

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill_t)  # clamp: backward step ⇒ no negative refill
        self._tokens = min(
            float(self._cfg.bucket_capacity),
            self._tokens + elapsed * self._refill_rate_per_sec(),
        )
        self._last_refill_t = now

    def _effective_tokens(self, now: float) -> float:
        """Read-only token estimate (for peek/snapshot) — does NOT mutate state."""
        elapsed = max(0.0, now - self._last_refill_t)
        return min(
            float(self._cfg.bucket_capacity),
            self._tokens + elapsed * self._refill_rate_per_sec(),
        )

    def _prune_window(self, now: float) -> None:
        while self._window and (now - self._window[0]) > _WINDOW_SECONDS:
            self._window.popleft()

    def _windowed_rate_per_min(self, now: float) -> float:
        self._prune_window(now)
        return float(len(self._window))  # count within the 60s window == per-minute rate

    def _spacing_ok(self, now: float) -> bool:
        if self._last_load_t is None:
            return True
        return (now - self._last_load_t) >= self._cfg.min_spacing_seconds

    def _spacing_remaining(self, now: float) -> float:
        if self._last_load_t is None:
            return 0.0
        return max(0.0, self._cfg.min_spacing_seconds - (now - self._last_load_t))

    @property
    def last_load_at(self) -> float:
        """When the last load was issued or, once it was over, ended (monotonic)."""
        return -math.inf if self._last_load_t is None else self._last_load_t

    @last_load_at.setter
    def last_load_at(self, at: float) -> None:
        self._last_load_t = at

    def _in_pause(self, now: float) -> BrakeDecision | None:
        left = self._pause() - (now - self.last_load_at)
        return self._dec("stall", _PAUSE, left) if left > 0 else None

    def _tokens_eta(self, now: float) -> float:
        rate = self._refill_rate_per_sec()
        if rate <= 0.0:
            return self._cfg.cooloff_seconds
        return max(0.0, (1.0 - self._effective_tokens(now)) / rate)

    def _enter(self, state: BrakeState, now: float) -> None:
        if state != self._state:
            self._state = state
            self._state_entered_t = now

    def _open(self, now: float) -> None:
        """Enter OPEN with cooloff + exponential backoff (capped)."""
        self._backoff_level += 1
        cooloff = min(
            self._cfg.cooloff_seconds * (2 ** (self._backoff_level - 1)),
            self._cfg.cooloff_backoff_max_seconds,
        )
        self._brake_until = now + cooloff
        self._empty_since = None
        self._probe_outstanding = False
        self._half_open_probe_used = False
        self._enter(BrakeState.OPEN, now)

    def _can_enter_halfopen(self, now: float) -> bool:
        # Time-floor authoritative (R3-5): the probe is granted on cooloff +
        # min-state-hold + not-drain, regardless of rate — so a never-draining
        # queue can never wedge the brake permanently. Rate gates CLOSING only.
        if self._drain_active:
            return False
        if now < self._brake_until:
            return False
        return (now - self._state_entered_t) >= self._cfg.min_state_hold_seconds

    def _can_close(self, now: float) -> bool:
        if self._drain_active:
            return False
        if (now - self._state_entered_t) < self._cfg.min_state_hold_seconds:
            return False
        return self._windowed_rate_per_min(now) <= self._cfg.release_rate_per_minute

    def _maybe_reset_backoff(self, now: float) -> None:
        if (
            self._state == BrakeState.CLOSED
            and (now - self._state_entered_t) >= self._cfg.min_state_hold_seconds
            and self._windowed_rate_per_min(now) <= self._cfg.release_rate_per_minute
        ):
            self._backoff_level = 0

    def _expire_forces(self, now: float) -> None:
        if self._force_release_until and now >= self._force_release_until:
            self._force_release_until = 0.0
        if self._force_engage_until and now >= self._force_engage_until:
            self._force_engage_until = 0.0

    def _expire_infeasible(self, now: float) -> None:
        expired = [m for m, ttl in self._infeasible.items() if now >= ttl]
        for m in expired:
            self._drop_latch(m)

    def _drop_latch(self, key: str) -> None:
        self._infeasible.pop(key, None)
        self._latch_baseline.pop(key, None)
        self._latched_as.pop(key, None)

    def _latch_retry_after(self, now: float, model: str) -> float:
        return max(0.0, self._infeasible.get(model_key(model), now) - now)

    def _dec(
        self, action: Literal["proceed", "stall", "shed"], reason: str, retry: float
    ) -> BrakeDecision:
        return BrakeDecision(action=action, reason=reason, retry_after_s=retry)

    def _throttle_or_reopen(self, now: float, allow_proceed: bool) -> BrakeDecision:
        """Shared CLOSED/THROTTLED/HALF_OPEN-settling gate."""
        if not self._spacing_ok(now):
            if self._state == BrakeState.CLOSED:
                self._enter(BrakeState.THROTTLED, now)
            return self._dec("stall", "min-spacing", self._spacing_remaining(now))
        if self._tokens < 1.0:
            if self._state == BrakeState.CLOSED:
                self._enter(BrakeState.THROTTLED, now)
            if self._empty_since is None:
                self._empty_since = now
            elif (now - self._empty_since) >= self._cfg.min_state_hold_seconds:
                self._open(now)  # sustained over-demand ⇒ hard pause (or re-open from HALF_OPEN)
                return self._dec("stall", "swap brake OPEN (sustained over-demand)",
                                 max(0.0, self._brake_until - now))
            return self._dec("stall", "token bucket empty", self._tokens_eta(now))
        # tokens available + spacing ok
        self._empty_since = None
        if not allow_proceed:
            # HALF_OPEN settling but rate hysteresis not yet satisfied
            return self._dec("stall", "half-open settling", 0.0)
        if self._state == BrakeState.THROTTLED:
            self._enter(BrakeState.CLOSED, now)
        self._maybe_reset_backoff(now)
        return self._dec("proceed", "ok", 0.0)

    # ── public gate API ────────────────────────────────────────────────

    def acquire(self, model: str) -> BrakeDecision:
        """Authoritative gate (call INSIDE the load serializer). Never debits a token."""
        now = self._clock()
        self._refill(now)
        self._expire_forces(now)
        self._expire_infeasible(now)

        if not self._cfg.enabled:
            return self._in_pause(now) or self._dec("proceed", "brake disabled", 0.0)

        # Admin overrides (highest priority, auto-expiring).
        if self._force_engage_until and now < self._force_engage_until:
            return self._dec("stall", "force-engaged", max(0.0, self._force_engage_until - now))
        forced_release = bool(self._force_release_until and now < self._force_release_until)

        # Set-level infeasible latch — shed the offending candidate ALWAYS, even
        # under force-release: force-release disables the VELOCITY brake but must
        # NOT re-authorize evicting a caller's pin (the actual storm-stopper). A
        # pin evicted by a force-released swap is the exact storm restart the latch
        # exists to prevent.
        if model_key(model) in self._infeasible:
            return self._dec("shed", "demanded resident set exceeds VRAM capacity",
                             self._latch_retry_after(now, model))
        held = self._in_pause(now)
        if held is not None:
            return held
        if forced_release:
            return self._dec("proceed", "force-released", 0.0)

        # OPEN → maybe HALF_OPEN (time-floor authoritative).
        if self._state == BrakeState.OPEN:
            if self._can_enter_halfopen(now):
                self._enter(BrakeState.HALF_OPEN, now)
                self._half_open_probe_used = False
                self._probe_outstanding = False
            else:
                return self._dec("stall", "swap brake OPEN (cooloff)",
                                 max(0.0, self._brake_until - now))

        # HALF_OPEN — exactly one probe.
        if self._state == BrakeState.HALF_OPEN:
            if self._probe_outstanding:
                return self._dec("stall", "half-open probe in flight", 0.0)
            if not self._half_open_probe_used:
                if not self._spacing_ok(now):
                    return self._dec("stall", "min-spacing", self._spacing_remaining(now))
                self._probe_outstanding = True
                return self._dec("proceed", "half-open probe", 0.0)
            # probe consumed: close, re-open, or keep settling
            if self._can_close(now):
                self._enter(BrakeState.CLOSED, now)
                self._maybe_reset_backoff(now)
                return self._throttle_or_reopen(now, allow_proceed=True)
            return self._throttle_or_reopen(now, allow_proceed=False)

        # CLOSED / THROTTLED
        return self._throttle_or_reopen(now, allow_proceed=True)

    def peek(self, model: str | None = None) -> BrakeDecision:
        """Pure, side-effect-free preview of ``acquire`` — for the pre-eviction early-reject.

        Without a *model*: what any model is told that is not latched.
        """
        now = self._clock()
        if not self._cfg.enabled:
            return self._in_pause(now) or self._dec("proceed", "brake disabled", 0.0)
        if self._force_engage_until and now < self._force_engage_until:
            return self._dec("stall", "force-engaged", max(0.0, self._force_engage_until - now))
        forced_release = bool(self._force_release_until and now < self._force_release_until)
        # Infeasible shed holds even under force-release (see acquire) — never
        # re-authorize evicting a pin.
        if model is not None and self.is_latched(model):
            return self._dec("shed", "demanded resident set exceeds VRAM capacity",
                             self._latch_retry_after(now, model))
        held = self._in_pause(now)
        if held is not None:
            return held
        if forced_release:
            return self._dec("proceed", "force-released", 0.0)
        # What acquire would still stop has to be stopped here. Between the two the
        # scheduler reads the card and unloads idle models, at every tick.
        if self._state == BrakeState.OPEN and not self._can_enter_halfopen(now):
            return self._dec(
                "stall", "swap brake OPEN (cooloff)", max(0.0, self._brake_until - now)
            )
        if not self._spacing_ok(now):
            return self._dec("stall", "min-spacing", self._spacing_remaining(now))
        if self._effective_tokens(now) < 1.0:
            return self._dec("stall", "token bucket empty", self._tokens_eta(now))
        if self._state == BrakeState.HALF_OPEN and (
            self._probe_outstanding or (self._half_open_probe_used and not self._can_close(now))
        ):
            return self._dec("stall", "half-open settling", 0.0)
        return self._dec("proceed", "ok", 0.0)

    def _next_load(self, now: float) -> BrakeDecision:
        """What holds the next load for longest, without the changes that ``acquire`` makes.

        A load has to pass ``peek`` and then ``acquire``, which alone knows when a hard pause
        may end and whether the trial load has settled. Each names the first hold it meets,
        and another may last longer.
        """
        seen = self.peek()
        if not self._cfg.enabled or now < self._force_release_until:
            return seen  # switched off, or released by hand: only the configured pause holds
        # These two do not end with the clock alone, so no time is given for them.
        if self._state == BrakeState.HALF_OPEN and (
            self._probe_outstanding or (self._half_open_probe_used and not self._can_close(now))
        ):
            return self._dec("stall", "half-open settling", 0.0)
        if self._state == BrakeState.OPEN and self._drain_active:
            return self._dec("stall", "swap brake OPEN (cooloff)", 0.0)

        holds = {
            "force-engaged": self._force_engage_until - now,
            "min-spacing": self._spacing_remaining(now),
            _PAUSE: self._pause() - (now - self.last_load_at),
        }
        if self._effective_tokens(now) < 1.0:
            holds["token bucket empty"] = self._tokens_eta(now)
        if self._state == BrakeState.OPEN:
            settled = self._state_entered_t + self._cfg.min_state_hold_seconds
            holds["swap brake OPEN (cooloff)"] = max(self._brake_until, settled) - now
        reason = max(holds, key=lambda name: holds[name])
        return self._dec("stall", reason, holds[reason]) if holds[reason] > 0 else seen

    # ── recording API ──────────────────────────────────────────────────

    def note_load_issued(self, model: str) -> None:
        """Advance the min-spacing floor at the GPU-I/O ISSUE point.

        The card starts to work when a cold load is *issued*, not when
        it succeeds — so the spacing floor must advance even if the load later FAILS
        (Ollama error / timeout). ``record_load`` debits the token + window only on
        SUCCESS; this stamps just the spacing clock at issue, so a failed load still
        spaces the next attempt instead of permitting an immediate second load. On
        success ``record_load`` re-stamps ``_last_load_t`` to the (later) completion
        time, so the success path is unchanged."""
        self._last_load_t = self._clock()
        self._on_load(model)

    def record_load(self, model: str) -> None:
        """Debit a token for a completed BASTION-initiated cold load (at the GPU-I/O point)."""
        now = self._clock()
        self._refill(now)
        self._tokens = max(0.0, self._tokens - 1.0)
        self._last_load_t = now
        self._window.append(now)
        self._prune_window(now)
        if self._state == BrakeState.HALF_OPEN and self._probe_outstanding:
            self._probe_outstanding = False
            self._half_open_probe_used = True

    def record_unload(self, model: str) -> None:
        """Debit a token for a BASTION-initiated eviction (does NOT gate min-spacing)."""
        if not self._cfg.count_evictions:
            return
        now = self._clock()
        self._refill(now)
        self._tokens = max(0.0, self._tokens - 1.0)
        self._window.append(now)
        self._prune_window(now)

    def abort_probe(self) -> None:
        """Recover a granted HALF_OPEN probe whose load never recorded.

        ``acquire`` grants the single HALF_OPEN probe by setting
        ``_probe_outstanding``; ONLY ``record_load`` (or ``_open``) clears it. The
        scheduler records a load only on dispatch *success*, so a probe whose load
        is swept (queue emptied by TTL ⇒ ``dequeue_for_model`` None ⇒ result False)
        or whose ``_dispatch`` raises would leave ``_probe_outstanding`` True
        forever — short-circuiting every later ``acquire`` at "half-open probe in
        flight" and wedging ALL swaps until restart/force-release. Re-OPEN so the
        cooloff + backoff ladder re-arms a fresh probe instead of bricking.

        Idempotent and safe to call unconditionally on the no-``record_load`` path:
        a no-op unless a probe is genuinely outstanding. Fails SAFE either way (a
        stalled swap loads nothing); this restores liveness on the post-storm path.
        """
        if self._state == BrakeState.HALF_OPEN and self._probe_outstanding:
            self._open(self._clock())

    # ── infeasible-set latch (F4) ──────────────────────────────────────

    def note_infeasible(self, model: str) -> None:
        """Latch a candidate whose load would require evicting an externally pinned model."""
        now = self._clock()
        key = model_key(model)
        # monotonic TTL backstop
        self._infeasible[key] = now + self._cfg.infeasible_window_seconds
        self._latched_as[key] = model
        # Baseline excludes the latched model itself: when the latch pairs with
        # an admin force-unload of that model, the unload's OWN residency delta
        # (model leaving) must not clear the latch one tick later — only a real
        # subsequent change (including the model REAPPEARING) should. For the
        # swap-candidate path the model is non-resident, so this is a no-op.
        self._latch_baseline[key] = (self._last_resident or frozenset()) - {key}

    def clear_on_residency_delta(self, resident: set[str]) -> None:
        """Clear latches when the resident set changes (never on a pure time advance)."""
        rs = frozenset(model_key(name) for name in resident)
        for key, baseline in list(self._latch_baseline.items()):
            if rs != baseline:
                self._drop_latch(key)
        self._last_resident = rs

    def unlatch(self, model: str) -> None:
        """Let a model in again whose hold has lost its reason."""
        self._drop_latch(model_key(model))

    def latched_for(self, model: str) -> float:
        """The seconds until the latch on *model* ends by itself; 0 when there is none."""
        return self._latch_retry_after(self._clock(), model)

    def is_latched(self, model: str) -> bool:
        return self._clock() < self._infeasible.get(model_key(model), -math.inf)

    def latched_models(self) -> list[str]:
        """The models latched now, under the names they were latched with."""
        now = self._clock()
        return sorted(self._latched_as[m] for m, ttl in self._infeasible.items() if now < ttl)

    # ── hardware-degrade, drain, admin override ────────────────────────

    def set_hw_degraded(self, blind: bool) -> None:
        """Tighten refill when the nvidia-smi hardware gate is blind (F5)."""
        now = self._clock()
        self._refill(now)  # settle accrued tokens at the old rate before switching
        self._hw_degraded = blind

    def set_drain(self, active: bool) -> None:
        """Hold brake state during drain (a drain-induced zero rate must not read
        as 'storm over')."""
        self._drain_active = active

    def force(self, release: bool, ttl_s: float) -> None:
        """Auto-expiring admin override. force-release cannot be left on silently.

        The force-RELEASE ttl is clamped to ``force_release_max_ttl_seconds`` here
        too (defence in depth): the backstop protects ITSELF so an unbounded ttl
        cannot disarm it even if a caller bypasses the server-side clamp. Force-
        ENGAGE keeps the brake ON (fails safe) and is therefore not capped.
        """
        now = self._clock()
        if release:
            ttl_s = min(ttl_s, self._cfg.force_release_max_ttl_seconds)
            self._force_release_until = now + ttl_s
            self._force_engage_until = 0.0
        else:
            self._force_engage_until = now + ttl_s
            self._force_release_until = 0.0

    def seed_just_swapped(self) -> None:
        """Seed 'just swapped' at startup so a post-restart first swap is spaced, not free."""
        self._last_load_t = self._clock()

    # ── observability ──────────────────────────────────────────────────

    def snapshot(self) -> dict:
        now = self._clock()
        load = self._next_load(now)
        holding = load.action != "proceed"
        return {
            "enabled": self._cfg.enabled,
            "state": self._state,
            "reason": self._state.value,
            # The state does not say it: the spacing between two loads and an empty bucket
            # both leave it "closed".
            "holding": holding,
            "hold_reason": load.reason if holding else None,
            "hold_remaining_s": load.retry_after_s,
            "cooloff_remaining_s": (
                max(0.0, self._brake_until - now) if self._state == BrakeState.OPEN else 0.0
            ),
            "windowed_rate_per_min": self._windowed_rate_per_min(now),
            "backoff_level": self._backoff_level,
            "tokens": round(self._effective_tokens(now), 4),
            "hardware_gate_blind": self._hw_degraded,
            "drain_active": self._drain_active,
            "latched": self.latched_models(),
            "force_release_active": bool(
                self._force_release_until and now < self._force_release_until
            ),
            "force_release_remaining_s": (
                max(0.0, self._force_release_until - now)
                if (self._force_release_until and now < self._force_release_until) else 0.0
            ),
            "force_engage_active": bool(
                self._force_engage_until and now < self._force_engage_until
            ),
        }
