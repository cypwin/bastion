# ADR-011: Duty-cycle pacer — resting the card between sustained inferences

**Status:** Accepted, then generalized by **ADR-012** (the always-on strain governor subsumes this fixed-gap pacer as its `min_inference_gap_seconds` sub-policy; the knob and mechanism remain). Mechanism shipped off-by-default in the scheduler; live end-to-end validation deferred until the host power path is resolved.
**Date:** 2026-09-08
**Deciders:** BASTION maintainer
**Related:** [Crash Mitigation](../crash-prevention.md) (what was seen on the test machine), the swap-rate limiter and thrashing detector, the 2026-06 and 2026-08/09 crash investigations

> **Update, 2026-12-22: the cause of these failures is not settled.** This record
> says below that a power part was probably failing, and calls for a hardware
> swap. Later evidence does not carry that. A new cable and another power socket
> did not help, and nothing was replaced since: the maintainer considers the card
> sound, and suspects the way the failing model ran on CUDA. On 2026-12-17 the same
> model file ran through a CUDA build of llama.cpp without a failure, though the
> driver had changed the day before and nobody noted the clock. The brake decided
> here does not depend on the cause, so the decision stands. Read "marginal cable",
> "hardware swap" and "power path" below as the view of 2026-09-08.

> **Correction, 2026-12-24.** The llama.cpp run used long answers. Those had passed
> through Ollama too, so the run neither clears nor accuses Ollama. And most of the
> September failures came within about 90 seconds of loading the model, not after
> minutes of work. The details are in [Crash Mitigation](../crash-prevention.md).

## The short version

The host hard-rebooted four times in three days, always minutes into heavy local-model work, always without a trace anywhere inside the machine. Every one of BASTION's existing GPU brakes watches *model swapping* — how often models load and unload. None of them watches what these crashes actually share: one model already loaded, driven flat-out for minutes. This ADR adds a small brake for that case and ships it **off by default**.

Bad news first, because it shapes what this is: **this is mitigation, not a cure.** The evidence points at a physical power part failing under sustained load — most likely the 12V-2×6 cable or connector to the card, with the power supply itself a lesser suspect. A software brake lowers the odds and shortens the stress; it does not fix a marginal cable. Do not let shipping it delay the hardware swap.

## Words first

| Term | Plain meaning |
|---|---|
| Duty cycle | What fraction of the time the card is actually working. Back-to-back inference ≈ 100%. |
| Model swap | Unloading one model from the card and loading another — a big, brief power draw. |
| Cold-load | Loading a model from scratch. One large inrush of current. |
| Resident model | A model already loaded on the card, ready to answer without a reload. |
| 12V-2×6 | The single high-power cable that feeds the graphics card (the 12VHPWR family). |
| Keep-resident sweep | A job that loads one model once and fires many requests at it without ever swapping. |

## Context

BASTION already carries several crash brakes, all derived from earlier GPU crash forensics:

- a **swap-rate limiter** (warn at 4/min, hard brake at 6/min) that throttles how fast models load and unload;
- a **swap-velocity circuit breaker** that counts BASTION's own residency transitions even when every sensor is dark;
- a **thrashing detector** that watches per-agent swap patterns;
- a mandatory **cooldown** between transitions and a **concurrent-dispatch stagger**.

Every one of these governs *state changes* — which models are resident and how often that set churns. That was the right target for the earlier crashes, which came from rapid load/unload storms.

The September crash series does not fit that shape. The dying logs show **single sequential calls to one already-resident model** (`qwen3.8:27b`), each returning cleanly in ~700 ms, back to back, for 13.5 minutes — then the log simply stops mid-request. The first real GPU trace captured (once per second, right up to the crash) shows the card **cool (40–46 °C), at or just under its power cap (356–425 W against a 425 W limit), clocks steady, utilization 97–98%** — and then the file cuts off mid-sentence. No Xid, no ECC, no thermal event, no PCIe error, no machine-check. The card reported nothing wrong; power was removed from outside its own view.

Two things follow. First, the shared factor across all four crashes is **sustained duty**, not peak wattage and not swapping — the card crashed *below* its cap, and the power cap is already near its floor (the card will not accept a limit below 400 W, and it crashed at 425 W). Second, **BASTION has no lever that touches sustained duty.** A keep-resident sweep never swaps, so the swap-rate limiter, the circuit breaker, the thrashing detector, and the cooldown all sit idle while the card runs flat-out. Operators reasonably assume "BASTION is protecting the GPU"; for this workload that assumption is false.

The question this ADR answers: **what brake covers sustained single-model duty, without penalizing healthy hardware or normal interactive use?**

## Decision

**Add a duty-cycle pacer that enforces a configurable idle rest between the completion of one inference and the start of the next on a resident model. It is controlled by one new setting, `scheduler.min_inference_gap_seconds`, which defaults to `0.0` (off).**

Specifics:

1. **Semantics.** When the gap is greater than zero, after an inference finishes, the card is held idle for that many seconds before the next inference is dispatched. At a 0.3 s gap on ~0.7 s inferences, duty drops from ~100% to ~70% and the card returns to its ~40 W idle floor between calls instead of holding ~400 W.

2. **Placement.** The pacer lives in the scheduler tick, at the same serialization point that already governs dispatch. It watches the in-flight count for the busy→idle edge and, while the idle gap has not elapsed, skips that tick's dispatch. The scheduler's 100 ms loop retries, so the gap is enforced to ±100 ms without any blocking sleep in the hot path. The pace check runs *before* the per-tick GPU health probe, so a paced tick costs nothing (no `nvidia-smi` shell-out).

3. **In-flight inferences are never interrupted.** The pacer only gates the *next* dispatch when the card is idle. A running inference always completes.

4. **Off by default.** Healthy hardware pays nothing and behavior is unchanged. This matches the project's portability posture — a broker shipped to GitHub must not assume one host's marginal power delivery. A host with a suspect power path opts in.

5. **Scope: this ships the fixed-gap mechanism (Tier A) only.** An adaptive, power-aware variant (Tier B) is designed but deferred — see Alternatives.

## Consequences

**Accepted:**

- The one failure mode all four September crashes share now has a matching brake. Whether the physical fault is a false-tripping over-current protection or a connector heating under sustained current, both are driven by sustained draw, so pacing reduces the exposure regardless of which part it turns out to be.
- Throughput drops roughly one-to-one with the idle fraction when the pacer is on. That is the explicit trade and the reason it defaults off.
- The mechanism is pure timing logic, unit-tested without a GPU (`tests/test_dutypacer.py`), so it is safe to land while live local-model work is on hold.

**Rejected risk / honest limits:**

- **This is not a cure.** If the root cause is a marginal cable or power supply, the real fix is the hardware swap; the pacer buys time and lowers odds. This ADR must not be read as "the crash is handled."
- **Live validation is deferred.** The end-to-end proof — pacer on, same sweep, no crash — needs a real run on the affected host, which is paused pending the hardware path. Until then, the mechanism is verified in isolation, not in situ.
- **Sub-tick inferences are not paced.** Edge detection needs a scheduler tick to observe the card busy. An inference that starts and finishes inside one 100 ms loop is never seen as busy and is not paced — but a workload that fast is not the sustained-duty case this targets.

## Alternatives Considered

**Lower the GPU power cap instead (rejected — lever nearly exhausted).** The card's minimum power limit is 400 W; it is already capped at 425 W and crashed there. A 25 W (6%) shave is inside the sub-second transient envelope a once-per-second trace cannot even see. Worth trying as a free rule-out, but it is not a design lever with room left.

**Throttle in the workload, not the broker (rejected as the primary fix — not systemic).** A sweep can add its own `sleep` between calls, and that is a fine zero-code stopgap for one job. But it protects only the job that remembers to do it; every other client — `ollama run`, agents, batch pipelines — stays unprotected. The broker is the one choke point every request already passes through, so the systemic brake belongs there.

**Interrupt in-flight inferences under load (rejected — breaks correctness for no gain).** Killing a running request mid-stream corrupts responses and the streaming contract, and the electrical stress is the *sustained sequence*, not any single call. Pacing the gaps between calls achieves the duty reduction without touching a live request.

**Adaptive power-aware pacing — Tier B (deferred, not rejected).** Instead of a fixed gap, reuse the watchdog's existing `nvidia-smi` poll: when the card has stayed above a duty threshold for longer than a set span, inject a longer rest, then resume. This throttles only genuinely sustained-hot runs and leaves bursty or interactive traffic untouched. It needs finer power sampling than the watchdog currently does to be precise, and more moving parts. Tier A is the shippable, testable floor; Tier B is the evolution once the fixed gap is proven in the field.

## Implementation Notes

Code changes (v0.6+):

- `src/bastion/scheduler.py` — new `DutyPacer` class (pure logic: `observe(inflight, now)` stamps the busy→idle edge; `should_pace(gap, inflight, now)` reports whether to hold). Wired into `Scheduler.__init__` and `_process_tick`: `observe` runs every tick (including the empty-queue and GPU-unsafe bail-outs, so the gap is measured from the real completion); `should_pace` gates dispatch before the GPU health probe. A paced tick sets `_last_stall_reason = "duty_pacing"` for observability.
- `src/bastion/models.py` — `SchedulerConfig.min_inference_gap_seconds: float = 0.0`.
- `config/broker.yaml` — the `min_inference_gap_seconds` knob under `scheduler:`, documented with the sustained-duty rationale and a suggested 0.3–0.5 s for a marginal-power host.
- `tests/test_dutypacer.py` — 10 unit tests: disabled/negative gap is a no-op, cold start never paces, the gate holds until the gap elapses then releases, in-flight is never gated, the edge re-stamps each completion, and the documented sub-tick limitation.

## References

- The 2026-09 crash record and its once-per-second GPU trace (cool, at cap, trace-free cut).
- [Crash Mitigation](../crash-prevention.md) — what was seen, and the brakes this one adds to.
- The swap-rate limiter / swap-velocity brake / thrashing detector — the state-churn brakes this complements but does not replace.
