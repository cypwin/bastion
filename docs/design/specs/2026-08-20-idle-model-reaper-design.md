# Design Spec: Idle-Model Reaper (stale `keep_alive=-1` pin recovery)

**Date**: 2026-08-20
**Status**: Draft (proposal — not scheduled)
**Origin**: an observed incident — a client's memory-ingest run pinned a trio
of models with `keep_alive=-1`, was interrupted (Ctrl-C) mid-run, and left
~22 GB of models stranded in VRAM. The next run's embedder pre-compute then
could not load (`available` < model size) and stalled.

---

## Problem Statement

A client can pin a model resident by sending `keep_alive=-1` (Ollama's "never
idle-evict" sentinel) on its inference requests. This is legitimate and useful
— e.g. keeping a trio of models resident across a batch avoids per-item
reloads (fewer swaps, which is exactly what BASTION wants). But `-1` **disables
Ollama's idle timer entirely**: the only things that can then remove the model
are (a) an explicit unload from the client, or (b) BASTION evicting it to make
room for another model.

When the pinning client is **interrupted before its explicit unload** (Ctrl-C,
crash, or an error path that skips cleanup), the pin is abandoned and the model
**squats in VRAM indefinitely**. Nothing reclaims it:

- Ollama's idle timer is disabled by the `-1`.
- BASTION evicts only **reactively** — to admit a *different* model. If nothing
  else needs the VRAM, the abandoned pin sits forever.
- BASTION already **detects** this class (`models.py` F4 `keep_alive=-1` pin
  detection; `scheduler.py` `_detect_evict_reload_oscillation`), but it
  deliberately **honors** the client's pin rather than force-evicting it.

**Observed impact (2026-08-20):** an interrupted ingest left `granite4.1:8b +
phi4:14b-q4_K_M + mistral-nemo:12b` (~22 GB) resident. The next run needed the
5.8 GB embedder for its pre-compute; with only 3.8 GB free the embedder could
not load and the run hung on repeated embed timeouts until the operator manually
`ollama stop`-ped the trio.

The client-side fixes (bounded `"15m"` pins + `try/finally` unload-on-exit, applied
at the client) reduce this at the source, but they only help
*well-behaved* clients. BASTION has no estate-wide backstop for an abandoned pin
from *any* client.

## Proposal

Add an **optional, config-gated idle reaper** to the scheduler loop: force-unload
any resident model that has been idle longer than a threshold, overriding a stale
`keep_alive=-1` pin — but only when it is unambiguously safe to do so.

Default **off**. When enabled, it turns "leaked forever" into "reclaimed after N
minutes idle" for every client, without changing the fast-path behavior of an
active pin.

## Design

### Config (under `scheduler:` in `broker.yaml`)

```yaml
scheduler:
  idle_reaper_enabled: false          # opt-in
  idle_reaper_max_idle_seconds: 900   # 15 min with no served request → reap
  idle_reaper_exempt_always_allowed: true  # never reap fleet-default embedders
```

### Mechanism

1. **Track per-model last-served time.** BASTION already reconciles resident
   models via `/api/ps` each tick and records per-request activity (Request
   Trace / metrics). Add/lookup a `last_served_at` per resident model.
2. **In the scheduler tick**, for each resident model where
   `now - last_served_at > idle_reaper_max_idle_seconds`, reap it **iff**:
   - no in-flight request is dispatched to it (reuse the existing in-flight
     check that already guards `_evict_for_model`), AND
   - it is not `always_allowed` when `idle_reaper_exempt_always_allowed` is true
     (don't churn the embedder the whole fleet keeps warm), AND
   - it is past a short startup grace window (avoid reaping a model that was just
     loaded but not yet used).
3. **Reap via the existing unload path** (`keep_alive=0` to Ollama) — no new
   eviction code; the reaper is just a new *trigger* for it.
4. **Distinguish reaper unloads from pathological ones.** The F4 evict↔reload
   oscillation detector must not count a reaper-initiated unload + a later
   legitimate reload as an oscillation. Tag reaper unloads so the detector
   ignores them.

### Observability

- Emit a log line + a metric counter (`bastion_models_reaped_total{model=…}`)
  per reap, naming the idle duration — a reaper that fires often is a signal
  that a client is leaking pins and should be fixed at the source.
- Surface `last_served_at` / idle age per resident model on the dashboard
  (Models Loaded panel) so an operator can see a stale pin *before* the reaper
  acts.

## Alternatives considered

- **A. Client-side discipline only** (bounded `keep_alive` + unload-on-exit).
  Applied client-side. Correct and cheapest, but not enforceable across every
  client; a future/other client can still leak.
- **B. Proxy-side `-1` clamp.** Rewrite inbound `keep_alive=-1` →
  `request_overrides.max_keep_alive_seconds` at the proxy, so no model is ever
  pinned longer than a bounded ceiling. Simpler than a reaper and fully
  client-agnostic, but **silently changes the client's stated intent** — a
  client that genuinely wants a long-lived pin (e.g. a warm interactive model)
  loses it. Could ship as a *separate* opt-in override and composes with the
  reaper.
- **C. Status quo** — detect-but-honor. Leaves the leak for any interrupted
  pinning client; rejected as the observed failure mode.

**Recommendation:** ship the reaper (this doc) as opt-in default-off, and
consider Alternative B as a lighter-weight, independently-gated complement
(`request_overrides.max_keep_alive_seconds`). A. remains the first line of
defense and should stay.

## Risks / open questions

- **Reaping a wanted pin.** Mitigated by: opt-in, generous default threshold
  (15 min idle), in-flight guard, `always_allowed` exemption. A client that
  needs >15 min idle persistence should raise the threshold or keep the model
  warm with a heartbeat.
- **Clock/idle source of truth.** Needs a reliable per-model `last_served_at`;
  confirm the Request Trace already carries enough, or add it.
- **Interaction with the swap-rate brake.** A reap is an unload (frees VRAM,
  no cold-load transient), so it should not feed the swap-velocity brake — verify
  the brake counts *loads*, not unloads.
- **Threshold vs client pins.** If the reaper threshold (15 min) is *shorter*
  than a client's intended bounded pin, the reaper wins — document that the
  reaper is the estate-wide ceiling.

## Related

- Client-side fixes applied 2026-08-20: bounded pins `-1 → "15m"`; ingest
  scripts add `try/finally` unload-on-exit.
- Existing detection to reuse/extend: `models.py` F4 `keep_alive=-1` pin
  detection; `scheduler.py` `_detect_evict_reload_oscillation`.
