# Known Issues — BASTION

This file tracks bugs surfaced by the v0.4 test-coverage campaign that
were *not* fixed in that campaign. Each item is a real finding with a
recommended fix path. They're shipped as known-issues rather than
unknown-unknowns because the cost-of-investigation has already been
paid — Phase 5 work just needs to apply the fix and write a regression
test.

Severity legend:
- **Critical** — can cause data loss, system corruption, or the exact
  hardware crash class (RTX 5090 model-load-cycle) BASTION exists to
  prevent.
- **Important** — degraded service or misleading state; reliability
  matters but doesn't crash anything.
- **Minor** — debuggability, hygiene, or undocumented invariant.

The Critical items below shipped in v0.4.1; remaining work folded into
the v0.5.0a1 pre-release.

---

## Critical

_(none open — see "Resolved in v0.4.1" below)_

---

## Important

### Broker dies after upstream Ollama 500 (under VRAM contention)

- **Observed:** 2026-06-11 ~22:02, during a high-concurrency batch-extraction
  workload (~600 sequential `/api/chat` request trees through the proxy). Under
  concurrent-session VRAM contention Ollama returned a 500; shortly after, the
  broker stopped serving entirely. Ollama itself never crashed
  (journalctl-verified). Repro evidence: journalctl around 2026-06-11 22:02;
  client-side symptoms recorded in the calling batch client's logs.
- **Problem:** an upstream 5xx is a *response*, not an httpx exception — so
  `CircuitBreakerTransport` never counts it (see the existing
  `RemoteProtocolError`/`PoolTimeout` item) and no handler path treats
  upstream-500 specially. Whatever killed the broker was therefore not the
  breaker opening; the actual death path needs the journal traceback to pin
  down.
- **Consequence worth flagging:** the failure pushed the batch client to ship
  a proxy-bypass (a direct-to-Ollama host override on :11434) — i.e. this bug's
  practical effect is clients routing AROUND the crash-prevention layer,
  re-exposing exactly the load class BASTION exists to absorb.
- **Fix path:** (1) pull the traceback from journalctl for 2026-06-11 ~22:02;
  (2) harden the dispatch/stream path so an upstream 5xx is forwarded (or
  mapped to 502) without killing the broker; (3) consider counting upstream
  5xx storms toward the circuit breaker. Regression test: upstream returns 500
  mid-batch → broker stays up and serves subsequent requests.
- **Status:** Defensive improvements were implemented: upstream 5xx is
  forwarded with its real status in both streaming and non-streaming paths,
  connect failures map to 502 without leaking scheduler slots, and upstream
  ≥500 counts toward the circuit breaker. Regression tests pin the contract
  (`TestUpstream500Survival`). **Root cause still open** — needs the
  journalctl traceback from 2026-06-11 ~22:02 to pin the actual death path.
- **Surfaced by:** a high-concurrency batch run (2026-06-11).

### `_dispatch_error_cleanup` sets grant events without distinguishing failure from grant (RESOLVED, shipped in v0.6.0)

- **Location:** `src/bastion/server.py` (`_dispatch_error_cleanup`)
- **Problem:** Same bug class as the swept-request issue resolved in v0.5
  (see below): when dispatch fails, `_dispatch_error_cleanup` pops and sets
  the grant event with no marker, so the waiting proxy handler treats the
  failure as a grant and forwards to Ollama anyway.
- **Status:** RESOLVED (2026-07-02): the grant event is marked
  `rejected="dispatch_error"` before being set; the proxy returns **502**
  instead of forwarding. Pinned by
  `TestDispatchErrorCleanup` (server) + `TestRejectedGrants` (proxy).
- **Surfaced by:** the swept-vs-granted fix (deliberately not folded in to
  keep that change minimal).

### A2A `_handle_status` swallows handler exceptions without logging (FIXED in v0.4.1)

- **Status:** Resolved. The `except` block now calls
  `logger.exception("A2A status handler error (task=%s)", ...)` before the
  FAILED transition, and the handler no longer crashes on the VRAM
  state-unknown sentinel in the first place (answers with
  `vram_state: "unknown"`).
- **Surfaced by:** the v0.4 test-coverage campaign.

---

## Minor

### Unauthenticated admin surface discloses build/config metadata (RESOLVED by ADR-006, shipped in v0.6.0)

- **Location:** `GET /broker/version` (git SHA, boot time), `GET /broker/catalog`
  (`registry_source` config path — home directory redacted to `~`).
- **Problem:** With `auth.enabled: false` (the default for localhost
  deployments) anything that can reach the port can read build identity and
  the redacted config path. On the reference deployment exposure is bounded
  by the nftables port lockdown; on other hosts it is operator
  responsibility.
- **Status:** RESOLVED by the ADR-006 implementation: the default bind is
  now loopback-only, a non-loopback bind refuses to start without enabled
  auth, and the DNS-rebinding guard blocks in-browser access to the
  loopback surface. Loopback CLI access remains auth-exempt **by design**
  (documented in `docs/security.md`); set `auth.require_auth_loopback: true`
  on shared hosts to close it entirely.

### Scheduler logs "Drain complete — queue empty" ~10×/second while watchdog-unhealthy

- **Observed:** 2026-07-02, during the ADR-006 restart e2e run (broker up with
  Ollama absent). Once the watchdog marked the system UNHEALTHY and the
  scheduler entered drain mode, `bastion.scheduler: Drain complete — queue
  empty` was emitted roughly every 100 ms at INFO, indefinitely.
- **Problem:** during a real Ollama outage this floods the journal/audit disk
  and buries actionable log lines. The drain-complete transition should log
  once (or on state change), not every scheduler tick.
- **Fix path:** log the drain-complete message only on the transition into
  the drained state (guard with a `_drain_logged` flag reset when draining
  starts), or demote the repeat to DEBUG. Regression test: unhealthy watchdog
  + empty queue → exactly one INFO drain-complete line.
- **Surfaced by:** live restart e2e (`tests/test_e2e_restart.py` groundwork).

### Dev `httpx` dep was unpinned (FIXED in v0.4 Phase 4)

- **Status:** Resolved. `pyproject.toml` dev now reads
  `httpx>=0.27,<1.0` matching the dashboard extra.

---

## Resolved in v0.5.0a1

> Shipped in the [0.5.0a1] pre-release (2026-06-19); see `CHANGELOG.md`.

### `_queue_sweep_loop` grants events for swept requests without distinguishing them

- **Was:** when a stale request was swept, `grant_evt.set()` unblocked the
  waiting proxy handler with no signal that the request was *swept* rather
  than *granted*, so the proxy forwarded to Ollama (incrementing in-flight
  counters) for a request the scheduler never intended to run.
- **Status:** Resolved. The sweep loop marks the grant event
  `swept = True` before setting it; the proxy handler returns 504 instead of
  forwarding. Pinned by `TestSweptRequests` (proxy side) and
  `TestReleaseSweptRequest` (server side). The sibling
  `_dispatch_error_cleanup` path has the same bug class — filed separately
  under Important.
- **Surfaced by:** the v0.4 test-coverage campaign.

### `CircuitBreakerTransport` ignores `RemoteProtocolError` and `PoolTimeout`

- **Was:** the `except` clause caught only `ConnectError`, `ConnectTimeout`,
  `ReadTimeout`, so connection-pool pressure and protocol-level corruption
  never affected the breaker counter.
- **Status:** Resolved. Except clause broadened to
  `httpx.TransportError`, covering `RemoteProtocolError`, `PoolTimeout`,
  `WriteError`, and friends. Mixed-exception-type trip-to-open is tested.
- **Surfaced by:** GPU/Ollama failure-injection testing, v0.4 campaign.

### Scheduler's GPU-hot gate doesn't guard mid-swap

- **Was:** `check_gpu_safe` ran at the top of `_process_tick` but was not
  re-checked inside `_handle_swap_dispatch`, so a GPU transitioning hot
  during the swap window was unprotected.
- **Status:** Resolved. The gate is re-checked immediately
  before swap dispatch; an abort releases the VRAM reservation. Pinned by
  `TestGPUGatingMidSwap`.
- **Surfaced by:** GPU/Ollama failure-injection testing, v0.4 campaign.

### A2A `create_lease` has TOCTOU window with `has_active_lease`

- **Was:** single-grant-per-model required the racy caller pattern
  `if not has_active_lease: create_lease(...)` — two concurrent acquirers
  could both pass the check.
- **Status:** Resolved. New atomic `try_create_lease()`
  does check+create under an internal `threading.RLock`; `create_lease`
  and `has_active_lease` take the same lock. Pinned by `TestTryCreateLease`
  and a 16-thread contention test (exactly one winner).
- **Surfaced by:** concurrency testing, v0.4 campaign.

### `TaskStore.create` is not lock-protected

- **Was:** asyncio-only safety was undocumented and fragile — a threaded
  caller would race on `_active`/`_active_timestamps` silently.
- **Status:** Resolved. The asyncio-single-loop contract is
  documented at class level and enforced: `create` binds the owner thread on
  first use and raises `RuntimeError` from any other thread (fail-loud
  instead of silent corruption). Pinned by `TestThreadAffinityContract`.
- **Surfaced by:** concurrency testing, v0.4 campaign.

### Dashboard `BastionClient` swallows all errors silently

- **Was:** nine GET methods had `except Exception: return []/{}` with no
  logging — empty panels were indistinguishable from outages.
- **Status:** Resolved. All safe GETs route through one
  `_get_safe` helper that logs endpoint + exception type at DEBUG. Pinned
  by parametrized logging tests across all nine endpoints.
- **Surfaced by:** the v0.4 test-coverage campaign.

### Minor batch (all resolved)

- **`_reclaim_expired_sync` outside lock in `reconcile()`/`status()`**:
  reclaim moved inside the ledger lock; `status()` is now async.
  Pinned by `TestLockDiscipline`.
- **`audit.emit()` silent pre-init no-op**: pre-init events go to
  a bounded ring buffer (256) with a WARNING, flushed on init.
- **`_safe_transition` debug-logs invalid transitions**:
  ValueError branch (live task, illegal transition — state-machine race
  signal) raised to WARNING; KeyError branch (already compacted) stays DEBUG.
- **`ResidencyCache.invalidate()` lock contract**: documented
  asyncio-single-loop contract (sync method, asyncio lock — can't take it).
- **DELETE `/a2a/tasks/{id}` 404 for already-terminal**: now 409
  via `A2AHandler.is_task_terminal()`; 404 reserved for never-existed /
  tombstoned. Both app factories updated.

---

## Resolved in v0.4.1

> Shipped in v0.4.1 (tagged 2026-06-12); see the [0.4.1] section of `CHANGELOG.md`.

### `VRAMTracker.get_loaded_models()` returns `[]` indistinguishable from "no models loaded"

- **Was:** `get_loaded_models()` previously returned `[]` on any HTTP exception,
  so every downstream consumer treated transient `/api/ps` failures as "VRAM
  is free" — exactly the misclassification that can approve a second large
  model load on top of an unflushed one during a rapid redeploy burst. Under
  concurrent VRAM pressure with transient `/api/ps` failures, the tracking
  layer can falsely report zero utilization, letting an over-committed load
  reach the GPU and trigger an unrecoverable crash; exact thresholds vary by
  hardware (confirmed via testing).
- **Fix:** `get_loaded_models()` now returns `list[LoadedModel] | None`;
  `None` is the "state unknown" sentinel. Callers propagated:
  - `can_load_model()` — fail-closed: returns `(False, "VRAM state unknown…")`
  - `unload_model()` — poll continues until timeout instead of falsely
    confirming convergence on an empty `/api/ps` response
  - `ResidencyCache` — preserves the prior cache across a transient outage
    (stale-OK semantics); first cold-cache failure surfaces as `None`
  - `VRAMManager.reconcile(None)` — no-op (ledger preserved instead of wiped)
  - `Scheduler._process_tick` — bails out with `tracker_state_unknown` stall
    reason; next 100ms tick retries
  - `Scheduler._evict_for_model` — refuses to pick eviction candidates
    without ground truth; returns `False` so the caller retries
- **Regression tests:** `tests/test_vram.py::test_connection_failure_returns_none`,
  `::test_fail_closed_when_tracker_state_unknown`,
  `::test_unload_does_not_falsely_confirm_when_ps_unreachable`, and
  `tests/test_vram_state_unknown_extra.py::{TestResidencyCacheStateUnknown,
  TestVRAMManagerReconcileStateUnknown}`.

### Scheduler ignores `unload_model()` return value

- **Was:** `scheduler._unload_model()` returned `None` and ignored the bool
  from `vram.unload_model()`. A subsequent fix made `unload_model()` honest
  about convergence, but the eviction loop kept paying for
  `wait_for_vram_convergence()` + `can_load_model()` on iterations where no
  VRAM was actually freed, and logged misleading "Cannot load X after evicting
  N models" lines where N counted *attempts* not successes.
- **Fix:** `_unload_model() -> bool` propagates the result. `_evict_for_model`
  now `continue`s on a False return (skips the convergence wait and
  can_load_model retry) so failed unloads don't masquerade as eviction
  progress. Defer-branches (active reservation, in-flight request) also
  return False — caller treats as "no VRAM freed."
- **Test:** `tests/test_scheduler_unload_gate.py::TestUnloadReturnGate`.

### `_cleanup_inflight` background task has no exception handler

- **Was:** `server.py::_cleanup_inflight` (the closure inside
  `_dispatch_request`) had no outer `try/except`. If `done_event.wait()`
  raised something other than `TimeoutError` (CancelledError, network
  error, attribute error), the task died and the `_inflight_models` counter
  stayed pinned above its true value forever — blocking the scheduler from
  ever evicting that model.
- **Fix:** body wrapped in `try/except Exception` with the decrement +
  scheduler `notify()` in `finally`. Inner `try/except` around the lock
  acquisition itself guards the decrement against unexpected lock state.
  Each block logs with `logger.exception(...)` so the real failure surfaces
  in logs instead of being swallowed.
- **Test:** `tests/test_cleanup_inflight_resilient.py::TestCleanupInflightResilience`
  (covers `done_event.wait()` raising `RuntimeError` and the happy path).

### Proxy enqueue bare `except Exception` reports any failure as "queue full"

- **Was:** `proxy.py` had a bare `except Exception` after the `except
  RuntimeError` handler that returned the same `503 "Broker queue full"`
  body and logged `"Queue full"` without `exc_info`. Programming bugs
  (AttributeError, TypeError) and infra failures all looked identical to
  clients (and identical in logs) — burned client backoff budgets on
  conditions retry can't fix.
- **Fix:** unexpected exceptions now log at `ERROR` with `exc_info=True`
  (real type + traceback) and return `500 "Internal broker error"`. Clients
  retain 503 for legitimate queue-full / drain conditions only.
- **Test:** `tests/test_proxy_enqueue_narrow_except.py::TestProxyEnqueueNarrowExcept`.

### `GET /broker/version` (new endpoint, paired with the fix above)

- **Was:** A2A batch clients had no way to detect
  that BASTION was redeployed mid-batch. Three back-to-back merges restarted the
  broker mid-batch and surfaced as four distinct error shapes downstream,
  each needing independent retry tuning.
- **Fix:** `GET /broker/version` returns `{version, git_sha, boot_time_unix,
  boot_time_iso}`. `git_sha` is captured at module load (env-var
  `BASTION_GIT_SHA` overrides; falls back to `git rev-parse HEAD`; final
  fallback `"unknown"`). Clients pin SHA at batch start and treat a change
  on retry as "infra in transition, longer backoff" rather than a normal
  5xx blip.
- **Test:** `tests/test_broker_version.py::TestBrokerVersion`.

---

## Resolved in v0.4

For completeness — campaign-surfaced bugs that DID get fixed in the
test campaign itself:

- **Queue `effective_priority` precision** — `time.time()` called per
  invocation inside the dequeue loop, breaking FIFO at equal
  `submitted_at`. Hypothesis INV3 surfaced it; fix snapshots `now` once
  per dequeue pass. Regression test:
  `tests/test_queue.py::test_fifo_at_identical_submitted_at`.
- **`CircuitBreakerTransport.handle_async_request` HALF_OPEN promotion**
  — `_state` never materialized to HALF_OPEN before forwarding, so
  failed probes didn't reset `_opened_at`. Regression test:
  `tests/test_failure_gpu_ollama.py::test_half_open_probe_failure_reopens_circuit`.
- **`_queue_sweep_loop` silent task death** — no outer `try/except`.
  Now wrapped with logged backoff matching `scheduler._loop()`.
- **`VRAMManager.reserve()` reclaim race** — `_reclaim_expired_sync()`
  was called outside the lock, allowing concurrent reservers to
  double-decrement `_reserved`. Now called inside the lock.
