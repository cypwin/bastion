# ADR-012: GPU strain governor — an always-on brake for sustained load

**Status:** Accepted (supersedes the off-by-default posture of ADR-011; the fixed-gap pacer is folded in as one sub-policy)
**Date:** 2026-09-09
**Deciders:** BASTION maintainer
**Related:** ADR-011 (duty-cycle pacer — the mechanism this generalizes), [Crash Mitigation](../crash-prevention.md) (what was seen on the test machine), the swap-rate limiter / swap-velocity brake

> **Update, 2026-12-22: the card was not replaced, and the cause is not settled.**
> This record says below that the card is being replaced under warranty (an RMA).
> That did not happen. The maintainer considers the card sound, and suspects the way
> the failing model ran on CUDA. What was measured still stands: with the clock
> locked at 1500 MHz, the same model that failed within half a minute ran for five
> minutes. That fits a sensitivity to sharp power swings, but it does not say
> whether the card, the power supply or the software is behind it. On 2026-12-17
> the same model file ran through a CUDA build of llama.cpp without a failure,
> though the driver had changed the day before and nobody noted the clock. The
> governor does not depend on the cause, so the decision stands. Read "RMA",
> "marginal" and "until the RMA card lands" below as the view of 2026-09-09.

> **Correction, 2026-12-24: the locked run says nothing about a lower clock.** It
> used long answers, and so did the llama.cpp run. Long answers also passed twice at
> normal clocks. The requests that failed were short, and with this model they were
> never run with a locked clock. So the "sensitivity to sharp power swings" above has
> no test behind it. Nor did the failures take minutes of work: six of the seven in
> September came within about 90 seconds of loading the model. In two of the four with
> a log of the card, the work had lasted less than 10 seconds, too short for a rest.
> The details are in [Crash Mitigation](../crash-prevention.md).

## The short version

BASTION now has a brake for sustained single-model load (ADR-011), but it ships **off**, applies a blunt gap after *every* inference, and reacts to nothing but a clock. This ADR replaces it with a small governor that is **always watching**, measures how long and how hard the card has actually been driven, and steps its response up a ladder — a gentle periodic rest first, a hard forced cooldown and admission back-pressure only when a host is configured to want them.

Bad news first, twice. This is still **mitigation, not a cure**: the card that triggered the 2026-09 investigation is being replaced (it drops off the PCIe bus under inference — an RMA, see the crash record). And a permanent brake has a permanent cost: on *healthy* hardware, running flat-out for minutes is normal and wanted, so the governor must not punish it. That single tension shapes every default here.

## Words first

| Term | Plain meaning |
|---|---|
| Duty | What fraction of recent time the card was actually working. Back-to-back inference ≈ 100%. |
| Sustained-busy | How many seconds the card has been driven near-continuously, ignoring the sub-second gaps between calls. |
| Strain | This ADR's combined signal: sustained-busy time, optionally sharpened by how close power draw sits to the cap. |
| Pace | Insert a short idle rest so the card gets a breath; the mildest response. |
| Cooldown | A longer forced rest once load has been relentless past a hard ceiling. |
| Shed | Refuse *new* work with a `503` + `Retry-After` while the card is cooling, instead of queueing it. |
| Choke point | The one place every inference already passes through — the scheduler's dispatch tick. |
| GPUBackend seam | BASTION's vendor-neutral GPU interface; power/temperature come through it, never a raw `nvidia-smi` shell. |

## Context

Every GPU brake BASTION carried before ADR-011 governs *state churn* — how often models load and unload (swap-rate limiter, swap-velocity circuit breaker, thrashing detector, cooldown, dispatch stagger). The 2026-09 crash series shared none of that shape: one model already resident, driven flat-out for minutes, then the host reset with no trace inside the machine. ADR-011 added the first brake for that case — a `DutyPacer` that rests the card between sequential inferences — and deliberately shipped it **off by default**, as a fixed gap, with an adaptive "Tier B" left as future work.

Three gaps remain, and they are exactly what "a proper always-on safety control" has to close:

1. **Off by default means unprotected by default.** An operator reasonably assumes BASTION is guarding the GPU; for sustained duty that assumption is false until someone finds and sets a knob.
2. **A fixed per-inference gap is blunt and expensive.** A 0.3 s rest after every ~0.7 s call costs ~30 % throughput whenever it is on — so it can only ever be an opt-in, never an always-on default.
3. **It reacts to a clock, not to the card.** It cannot tell a light model idling at 40 W from a dense model pinned at the 425 W cap — yet the second is the actual electrical stress behind the crashes.

The forensics also settled *what* to measure. A model-free power burn held the card at 421 W / 61 °C for 90 s and survived; the same wattage delivered as bursty inference dropped it off the bus in 15 s. Magnitude is not the trigger — **sustained, bursty duty is**. And a clock-locked run (flattened transients) survived where stock boost died. So the signal worth watching is *how long the card has been hammered*, sharpened by *how near the cap it is sitting* while that happens.

## Decision

**Add a `StrainGovernor`: one always-instantiated object at the scheduler's dispatch choke point that continuously accounts for strain and enforces a three-rung ladder — pace, then cooldown, then shed. The `DutyPacer` from ADR-011 becomes its simplest sub-policy; `min_inference_gap_seconds` is retained as an unconditional per-inference floor that composes on top.**

### How strain is measured

The scheduler already samples the in-flight count every 100 ms tick and, on any tick that reaches dispatch, already fetches a `GPUStatus` (with `power_draw_watts`) for its safety probe. The governor reuses both — **no new poll, no extra `nvidia-smi` shell-out.** Since 2026-12-24 one reading serves the ticks of up to a second ([ADR-014](ADR-014-unreadable-gpu-is-unknown.md), rule 10), so the power figure can be that old.

- **Sustained-busy timer (always available, vendor-neutral).** While in-flight > 0 the timer runs; a gap shorter than `idle_reset_seconds` is tolerated (back-to-back calls stay "one busy run"); a longer idle resets it. This is the portable floor and needs no GPU telemetry.
- **Power sharpening (optional, through the seam).** When `power_aware` is on and the backend reports draw, sustained time at or above `pace_power_fraction × cap` does two things: it lets the pace rung engage on the power timescale (`pace_power_seconds`) before the wall-clock floor, and it tightens the ongoing breath cadence to `min(pace_period_seconds, pace_power_seconds)`. So a card pinned at the cap both starts pacing sooner and rests more often than one loafing at a light model — the electrical stress the forensics identified. Absent telemetry (stub backend, non-NVIDIA, `None` draw), the governor silently falls back to the time-only floor and cadence.

### The ladder

| Rung | Trips when | Action | Default |
|---|---|---|---|
| **Pace** | sustained-busy ≥ `pace_after_busy_seconds` (or sustained high power) | after each `pace_period_seconds` of continuous work, hold one dispatch for `pace_rest_seconds` — a periodic breath | **on** |
| **Cooldown** | sustained-busy ≥ `cooldown_after_busy_seconds` | hold all dispatch for `cooldown_seconds`, then reset the timer (the card got a real break) | **off** (`0` = disabled) |
| **Shed** | in cooldown **and** `shed_on_cooldown` | admission returns `503` + `Retry-After` (remaining cooldown) instead of queueing | on, but only reachable once cooldown is enabled |

Pace is the *default-on insurance*: a short breath every `pace_period_seconds` (e.g. 0.5 s per 20 s ≈ 2.5 % cost) — cheap enough to ship on for everyone, and it doubles as the "strain is now sustained" signal. Cooldown and shed are the *marginal-host ladder*: hard back-pressure that would (correctly) throttle even legitimate batch work, so they default off and a suspect host opts in. In-flight inferences are never interrupted at any rung — only the *next* dispatch is held, so the streaming contract is untouched.

### Placement

- **Observe + pace + cooldown** live in `_process_tick`, at the same serialization point the `DutyPacer` already used. `observe(inflight, now, power)` runs every tick (including the empty-queue and GPU-unsafe bail-outs, so timers measure real completions); `decide(...)` gates dispatch before the GPU health probe when possible, so a paced tick stays cheap.
- **Shed** lives at admission. The governor exposes a side-effect-free `shed_retry_after() -> float | None`, wired into the proxy's existing admission gate beside `_swap_brake_latch_retry_after` — the same precedent the swap brake set. The tick *updates* governor state; admission and dispatch both *read* it.

## Consequences

**Accepted:**

- Sustained-duty protection is on out of the box, and its cost on healthy hardware is a rare sub-second breath — small enough to justify the default.
- The signal now tracks the card, not just a clock: a cap-pinned dense model escalates faster than a light one, which is the electrical stress the forensics identified.
- One object owns strain; the tick, admission, `/broker/status`, and a Prometheus gauge all read the same state. `_last_stall_reason` gains `strain_pacing` / `strain_cooldown` for 3 a.m. visibility.
- The ADR-011 mechanism and its knob survive — nothing an operator already configured breaks.

**Rejected risk / honest limits:**

- **Not a cure.** The RMA still stands; the governor lowers exposure and buys time, and must not delay the hardware swap.
- **The hard ladder is opt-in, so the strongest protection is not on by default.** That is deliberate: cooldown/shed would throttle legitimate sustained batch work on a healthy card, which most hosts are. A marginal host turns it on; the reconciliation is the whole point of the two-tier default.
- **Power sharpening is unproven live.** Its end-to-end value needs a real marginal-power host; until the RMA card lands it is verified only in isolation.
- **Sub-tick inferences still escape** — edge detection needs a tick to see the card busy — but a workload that fast is not the sustained case this targets (unchanged from ADR-011).

## Alternatives considered

**A pluggable safety-policy hook interface (rejected — cost without a caller).** A registration API for operator-supplied strain policies is more extensible, but it is a public contract to design, version, and test for a need no one has yet. The config-driven internal governor covers every case discussed; a hook seam can be lifted out later if a real second policy appears. (Chosen by the maintainer, 2026-09-09.)

**Read power with a direct `nvidia-smi` shell (rejected — breaks portability).** BASTION is vendor-neutral by design; all GPU access goes through the `GPUBackend` seam. The governor reads `GPUStatus.power_draw_watts` and degrades cleanly when it is `None`. (Chosen by the maintainer, 2026-09-09.)

**Pace-only, never shed (rejected — no ceiling).** Pacing alone slows throughput but never stops an unbounded queue from holding the card down indefinitely. The maintainer chose the pace-then-shed ladder so a marginal host has a real ceiling, not just a slope. (Chosen by the maintainer, 2026-09-09.)

**Leave ADR-011 as-is and only widen its config (rejected).** That keeps the off-by-default, clock-only, blunt-gap posture the maintainer asked to move past — an always-on, strain-aware control, not a richer reminder.

## Implementation notes

Code changes, on top of ADR-011's:

- `src/bastion/scheduler.py` — new `StrainGovernor` (pure logic: `observe`, `decide`, `snapshot`, `shed_retry_after`); the `DutyPacer` folds in as its unconditional-gap sub-policy. Wired into `Scheduler.__init__`/`_process_tick`, setting `_last_stall_reason` per rung.
- `src/bastion/models.py` — `StrainGovernorConfig` nested under `SchedulerConfig`, with the parameters and defaults above.
- `src/bastion/metrics.py` — `STRAIN_GOVERNOR_STATE` gauge (0 normal / 1 pace / 2 cooldown) + `update_strain_governor_state()`, mirroring the `SWAP_BRAKE_STATE` pattern.
- `src/bastion/server.py` / `proxy.py` — embed the governor snapshot in `/broker/status`; wire `shed_retry_after()` into the admission gate beside the swap-brake latch.
- `config/broker.yaml` (gitignored, local) + `broker.example.yaml` — the `strain_governor:` block, documented with the healthy-vs-marginal-host tradeoff.
- `tests/test_straingovernor.py` — pure-logic unit tests (explicit monotonic clock, no sleeping): disabled path, sustained-busy accrual with idle tolerance, pace period/rest, power sharpening + `None`-telemetry fallback, cooldown hold + reset, shed retry-after, and the ADR-011 sub-policy still holding.

## References

- The 2026-09 crash record: model-free burn survives, bursty inference drops the bus, clock-lock survives — the evidence that strain (sustained bursty duty), not magnitude, is the trigger.
- ADR-011 — the duty-cycle pacer this generalizes.
- [Crash Mitigation](../crash-prevention.md) — what was seen, and the brakes in place.
- The swap-brake admission gate (`_swap_brake_latch_retry_after`, side-effect-free `peek`) — the shed precedent reused here.
