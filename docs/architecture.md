# BASTION Architecture

BASTION is one Python process between your programs and [Ollama](https://ollama.com). It
decides which request runs next, and whether the graphics card may take it. The tour below
follows one request through it. The sections after the tour hold the details.

## The Tour

```
   programs, agents                other agents            you: curl, dashboard
        │ /api  /v1                     │ /a2a                    │ /broker
        ▼                               ▼                         ▼
 ┌── 1 the door ────────────────────────────────────────────────────────────────┐
 │   web pages from elsewhere: out    key: for other machines, once you set one │
 │   management token: for deleting models and for the brakes, once you set one │
 └──────┬───────────────────────────────┬─────────────────────────┬─────────────┘
        ▼                               │                         ▼
   2 translation                        │                 status, metrics,
     /v1 becomes /api                   │                 drain, preload
        ▼                               ▼
 ┌── 3 the queue ───────────────────────────────┐
 │   one line per model, by priority            │
 └──────┬───────────────────────────────────────┘
        ▼
   4 the rests         has the card worked without a break?
        ▼
   5 the card          can it be read? too hot? too much power?
        ▼
   is the model loaded? ── yes ───────────────────────────────┐
        │ no                                                  │
        ▼                                                     │
   6 the swap brake    was the last load long enough ago?     │
        ▼                                                     │
   7 the booking       is there room? if not, unload others   │
        ▼                                                     ▼
 ┌──────────────────────────────────────────────────────────────────────────────┐
 │   Ollama, on port 11435, with one NVIDIA card                                │
 └──────────────────────────────────────────────────────────────────────────────┘
```

A request that has to wait stays in the queue. The scheduler looks again about ten times a
second, and the answer to "why?" is on `/broker/queue`.

### 1. The Door

Four checks come before anything is queued:

| Check | Who it stops | On by default |
|---|---|---|
| Web pages | Pages from elsewhere that your browser has open. Pages that Ollama itself would let in may use `/api` and `/v1` | Yes |
| Key | Callers from other machines. A start on a network address without a key is refused | No |
| Management token | Anyone who wants to pull or delete a model, restart BASTION, or lift a brake. Programs on the same machine too | No |
| Rate limit | One address that sends too much | No |

The [security guide](security.md) says what each one keeps out, and what none of them does.
Decision record: [ADR-006](adrs/ADR-006-auth-model.md). Code: `rebindguard.py`, `auth.py`,
`management_gate.py`, `ratelimit.py`.

### 2. The Translation

Many programs speak OpenAI's language, not Ollama's. BASTION turns `/v1/chat/completions`,
`/v1/completions` and `/v1/embeddings` into Ollama's own requests, and the answers back. So
they wait in the same queue and count in the same budget as all others.

Decision record: [ADR-013](adrs/ADR-013-openai-route-translation.md). Code:
`openai_compat.py`.

### 3. The Queue

Every model has a line of its own. The model that is loaded goes first, which saves swaps.
Loaded models can answer side by side, but each one answers one request at a time. Waiting
raises a request's priority. That does not promise it a turn: a model that is kept busy
can hold up another one ([Priority System](#priority-system)).

On its way in, a request gets `use_mmap: false` and a context size of 4,096 tokens or what
you set for the model, unless it names its own.
Code: `proxy.py`, `queue.py`, `scheduler.py`.

### 4. The Rests

After 30 seconds of steady work, BASTION holds new requests back for half a second in every
20 seconds. Near the card's power limit it begins after 15 seconds and does it a little more
often. An answer that is already running is never interrupted. Longer rests exist too, but
you have to turn them on.

Decision record: [ADR-012](adrs/ADR-012-gpu-strain-governor.md). Code: `StrainGovernor` in
`scheduler.py`.

### 5. The Card, and the Unknown

BASTION reads the card with `nvidia-smi`. A reading that fails is not a safe one, so there
are three states:

| State | When | New work |
|---|---|---|
| `ok` | The card answered | Runs, unless the card is too hot or draws too much power |
| `unknown` | The reading failed, hung or came back as an error | One failure refuses a model load. A second one, at least a second later, pauses all new work |
| `unmonitored` | No `nvidia-smi`, or a card that gives no figures | Runs, and nothing is watched |

The first good reading ends the pause. You can also end it by hand and work blind
(`POST /broker/resume`).

Decision record: [ADR-014](adrs/ADR-014-unreadable-gpu-is-unknown.md). Code: `health.py`.

### 6. The Swap Brake

Loading a model into the card, often in place of another one, is a swap. The brake limits
how fast swaps follow each other:

- at least 8 seconds between two loads,
- over time about 2.5 swaps a minute, when each has to unload another model first,
- and when they still come too fast, a stop of 30 to 60 seconds. Then one load goes through
  as a trial.

It counts BASTION's own loads and unloads and needs no reading from the card. So it still
works when the card can't be read, and then allows half as many over time. A model that
would only be swapped in and out is refused with a 503 instead of waiting. The figures are a
cautious guess, not a measured limit.

Code: `swapbrake.py`. Settings: `scheduler.swap_brake`.

### 7. The Booking

A model's memory is booked before it loads. The check for room and the booking are one
step, so two loads can't both count on the same free space. The size comes from your
config, or else from the size of the model's file plus a margin. If there is no room,
BASTION unloads idle models. It leaves alone a model that is answering, one that an agent
has reserved, one you marked `always_allowed`, and one that a program asked Ollama to keep.
A model that is bigger than the whole budget is refused at once.

After the load, Ollama's own figure counts if it is the larger one. A load that fails gives
its booking back. A load that you ask for with `POST /broker/preload` passes steps 5 to 7 as
well, but it is refused where a request would wait, and it unloads nothing to make room. If
the model does not fit beside what is loaded, the answer is a 409. More in
[VRAM Management](#vram-management). Code: `vram.py`.

### What Goes Around the Queue

| What | What happens to it |
|---|---|
| Lists and questions, such as `/api/tags` | Passed on at once |
| Pull, push, delete, copy, create | Passed on, behind the management token if there is one |
| `/api/embeddings`, `/v1/messages`, `/v1/responses` and any other `/v1` route that runs a model | Passed on without booking or brake. Refused with a 503 only while BASTION takes no new work, or while the card is over its limits. `proxy.openai_unscheduled: refuse` closes the `/v1` ones |
| Models that Ollama runs in its cloud or on another machine | Passed on, because they take no place on the card |
| Programs that talk to Ollama's own port, 11435 | BASTION does not see them. A [firewall rule](security.md#nftables-port-lockdown) can stop them |

### When Something Is Down

- **Ollama does not answer.** A [circuit breaker](#circuit-breaker) refuses requests at once
  instead of letting them pile up.
- **Ollama or the card hangs.** A [watchdog](#watchdog-process-monitor) looks every ten
  seconds. After three failures in a row it stops new work, and lets it go on when both
  answer again.

### The Agent Interface

Other programs can hand BASTION whole tasks over `/a2a`: one prompt, a batch, or a request
to load and reserve a model. The work waits in the same queue. The routes borrow ideas from
the A2A protocol, but BASTION is [not an A2A server](api.md#a2a-routes-a2a). They are off by
default. Code: `a2a.py`, `taskstore.py`.

### What Is Remembered

The queue, the bookings, the tasks and the reservations live in memory, and a restart
clears them. With `persistence.enabled: true`, agent tasks and the audit log also go to a
SQLite file. A request that waited when BASTION stopped has to be sent again.

---

## Request Flow

The way of an `/api` request once more, with the names used in the code.

```
Client (ollama run / curl / agent)
  |
  | HTTP POST /api/generate {"model": "mymodel:8b", "prompt": "..."}
  v
OllamaProxy.handle_request()
  |
  |-- Parse body, extract model name
  |-- Inject use_mmap: false, default num_ctx
  |-- Detect priority tier (header / User-Agent)
  |-- Is scheduled endpoint? (/api/generate, /api/chat, /api/embed)
  |     |    (one that only unloads a model goes straight to Ollama)
  |     |
  |     YES: Refuse with 503 if Ollama can't be reached (or the breaker is open)
  |     |    Create QueuedRequest
  |     |    Call _enqueue_fn() -> (grant_event, done_fn)
  |     |    Is the model installed? If not, answer Ollama's 404 here
  |     |    AffinityQueue.enqueue() -> model sub-queue
  |     |    Scheduler.notify() -> wake scheduler loop
  |     |    await grant_event (blocks until scheduler grants)
  |     |
  |     |    [Scheduler loop runs in background]
  |     |    Scheduler._process_tick()
  |     |      |-- Check GPU health (nvidia-smi, about once a second)
  |     |      |-- Phase 1: dispatch to co-resident models (non-blocking)
  |     |      |     |-- For each model with queued work:
  |     |      |     |     Is model resident? (ResidencyCache)
  |     |      |     |     Has in-flight request? (serialize same-model)
  |     |      |     |     Still loaded? (asks Ollama again; if not -> phase 2)
  |     |      |     |     -> Dispatch concurrently (up to max_concurrent)
  |     |      |-- Phase 2: handle non-resident model (swap needed)
  |     |      |     |-- Pause since the last load over? Swap brake free?
  |     |      |     |-- VRAM reservation (assume/confirm/forget)
  |     |      |     |-- Evict models if needed (least-useful first)
  |     |      |     |-- Dispatch (blocking -- serialized swap)
  |     |      |
  |     |    _dispatch_request() -> grant_event.set()
  |     |
  |     |    [Proxy handler unblocked]
  |     |
  |     NO: Forward directly to Ollama (passthrough)
  |
  |-- Check circuit breaker again (it may have opened during the wait)
  |-- Forward to Ollama backend (http://127.0.0.1:11435)
  |     |
  |     |-- Streaming: _stream_response() -> NDJSON passthrough
  |     |     done_fn() called in generator's finally block
  |     |
  |     |-- Non-streaming: _forward_response() -> JSON response
  |     |     done_fn() called after response
  |
  |-- Record audit event
  |-- Record in recent requests ring buffer
  v
Response returned to client
```

---

## VRAM Management

BASTION uses several checks to keep the loaded models within the card's memory.

### VRAM Budget

```
Total VRAM:         32 GB (example — adjust for your GPU)
Cushion:           -3.5 GB (max(headroom_gb, hardware_margin_gb))
Non-Ollama reserve: -3.5 GB (desktop compositor, other CUDA work)
                    ------
Usable budget:      25.0 GB (max_vram_gb)
```

`max_vram_gb` is a computed property, not a settable config key: `total_vram_gb - max(headroom_gb, hardware_margin_gb) - non_ollama_reserve_gb`. It is the one budget every gate reads: the `VRAMManager` ledger (built with `VRAMManager.for_config`), admission, eviction, the pinned-set check, the usage alert and `/broker/status`. The values above are an example; the model-level defaults are 6.0 GB headroom and no reserve (→ 26 GB usable on a 32 GB card).

### Data Sources

Two complementary sources provide VRAM state:

1. **Ollama `/api/ps`** -- model-level state (which models are loaded, size per model)
2. **nvidia-smi** -- hardware-level truth (total/used/free VRAM, temperature, power)

These can disagree: Ollama may auto-unload models that nvidia-smi still reports as allocated. Both are checked before allowing model loads.

### VRAMManager: Assume/Confirm/Forget Pattern

The VRAMManager eliminates TOCTOU (Time-of-Check-Time-of-Use) races by atomically reserving VRAM before async model loading:

```
1. reserve(model, vram_bytes)    -> VRAMReservation
   [Deducts from available pool immediately -- no await between check and deduction]

2. Load model (async)
   [Protected by reservation + load semaphore]

3a. commit(reservation)          -> Move from reserved to allocated (success)
3b. release(reservation)         -> Return to available pool (failure/TTL)
```

**Concurrency safety:** The Lock in `reserve()` is defense-in-depth. Python's asyncio cooperative scheduling already makes synchronous code between await points atomic, but the lock prevents bugs from future refactoring.

**TTL safety net:** Reservations expire after 120 seconds. A background sweep reclaims expired reservations to prevent permanent VRAM leaks from crashed load operations.

### VRAM Convergence

After unloading a model, Ollama's scheduler doesn't free VRAM instantly. `VRAMManager.wait_for_vram_convergence()` polls nvidia-smi every 250ms until the free VRAM delta is less than 1 MB, or times out after 5 seconds.

### ResidencyCache

The scheduler needs to know which models are currently loaded. To avoid hammering Ollama's `/api/ps` on every scheduling tick, a `ResidencyCache` wraps the query with a 1-second TTL. The cache is explicitly invalidated after BASTION-initiated load/unload operations, and right before work goes to a loaded model, because Ollama also drops models by itself. Ollama may leave a busy model out of its list for a moment, so a model with a running request counts as loaded until that request ends.

---

## Priority System

### Priority Tiers

| Tier | Base Priority | Typical Use |
|------|---------------|-------------|
| INTERACTIVE | 100 | `ollama run`, Claude Code MCP (user-facing) |
| AGENT | 50 | Autonomous agents, A2A clients |
| PIPELINE | 25 | Batch pipelines (extract, ingest) |
| BACKGROUND | 10 | Night cycle, consolidation, embedding |

### Priority Detection

Priority is determined in order of precedence:
1. **Explicit header**: `X-Broker-Priority: pipeline`
2. **Declared intent**: `X-Broker-Intent: <intent_id>` -> the priority of that [intent](api.md#intents-one-priority-for-a-group-of-requests)
3. **User-Agent heuristic**: User-Agent containing "ollama" -> INTERACTIVE
4. **Default**: AGENT

### Priority Aging

Effective priority rises while a request waits:

```
effective_priority = base_priority + (age_seconds * aging_rate) + affinity_bonus
```

With `aging_rate = 2.0`:
- A BACKGROUND request (base=10) waiting 45 seconds has effective priority 100
- This equals a fresh INTERACTIVE request

Aging decides two things: the order of the requests for one model, and which model is
loaded next. It does not promise every request a turn:

- **Between models that are loaded already** the current one goes first, then the one
  with the longest line.
- **A model with steady work keeps the card.** A model that needs its memory waits, up to
  `proxy.queue_timeout_seconds`. That is by choice (maintainer, 2026-12-23): a forced
  turn would cost extra model swaps.
- **Only the first in line is considered for loading.** A small model that would fit
  waits behind a big one that does not fit yet.

### Model Affinity Bonus

When the scheduler picks the next request to serve, requests targeting the currently loaded model get a `model_affinity_bonus` (default 10.0). This encourages draining same-model requests before swapping, reducing total GPU transitions.

### Affinity Queue Structure

Requests are grouped into per-model sub-queues. `pick_next()` scans all sub-queues and returns the request with the highest effective priority (including affinity bonus). `dequeue_for_model()` takes the highest-priority request within a specific model's queue.

---

## State Machines

### Task Lifecycle (A2A)

```
           +-- create_task() --+
           v                   |
       SUBMITTED               |
           |                   |
           | _run_skill_handler()
           v
        WORKING
           |
     +-----+-----+
     |     |      |
     v     v      v
 COMPLETED FAILED CANCELED
```

**Valid transitions:**
- `submitted -> working` (skill handler starts)
- `submitted -> canceled` (via DELETE before processing)
- `working -> completed` (skill handler succeeds)
- `working -> failed` (skill handler error, timeout, circuit open)
- `working -> canceled` (via DELETE during processing)

When a task is over, only its result is kept: the state, the artifacts and the first 500
characters of the answer. It is forgotten after `a2a.task_ttl_seconds` (default 1 hour).

### Circuit Breaker

Three-state breaker protecting BASTION from cascading failures when Ollama is down:

```
    CLOSED --(N consecutive failures)--> OPEN --(recovery_timeout)--> HALF_OPEN
       ^                                                                  |
       +------------------(probe succeeds)--------------------------------+

    HALF_OPEN --(probe fails)--> OPEN (reset recovery timer)
```

- **CLOSED**: Normal operation. Backend calls proceed. Consecutive failures counted.
- **OPEN**: New inference requests get a 503 at once and are not queued. Wait `recovery_timeout` (30s default).
- **HALF_OPEN**: Requests go through again. The first answer -> CLOSED. The first failure -> OPEN (reset timer).

BASTION asks Ollama which models are loaded about once a second, also while the circuit
is open. The first answer closes the circuit, so requests go through again soon after
Ollama is back, whatever is left of `recovery_timeout`.

Only a call that finds no Ollama counts as a failure: a refused or broken connection.
An error status such as 500 is an answer, so it closes the circuit. All models share
one breaker, and a broken model must not shut out the others. A call that goes over
`proxy.inference_timeout_seconds` does not count either, because a long answer looks
the same as a hung Ollama. The watchdog finds a hung Ollama and pauses new work.

**Configuration:**
- `failure_threshold`: 5 consecutive failures to trip open
- `recovery_timeout`: 30 seconds before half-open probe, if Ollama has not answered before

**Graceful degradation:** When the circuit is open and a client requests `/api/tags`, BASTION returns the last cached successful response.

### Task Store

`TaskStore` keeps the A2A tasks in three places, each with an upper limit:

| Where | What is in it | At most |
|---|---|---|
| Active | Tasks that wait or run, in full | 10,000 |
| Completed | The results of tasks that are over | 50,000 |
| Tombstones | The ids of tasks that are forgotten | 10,000 |

From 8,000 active tasks on, results are kept for five minutes only. At 10,000, new tasks are
refused. Once a minute the store drops what has run out.

A task can be cancelled at the moment it finishes. Every change of state goes through
`A2AHandler._safe_transition()`, and the first one wins: the second finds the task already
over and is ignored.

### Lease States

Model leases use hybrid eviction triggers:

```
    ACTIVE --(request_limit)--> RELEASED
    ACTIVE --(ttl_expired)----> EXPIRED
    ACTIVE --(idle_timeout)---> EXPIRED
    ACTIVE --(explicit release) -> RELEASED
```

**Eviction triggers (checked in order):**
1. Request count exhausted (`remaining_requests <= 0`)
2. Absolute TTL expired
3. Idle timeout exceeded (no heartbeat for `idle_timeout` seconds, and no request for the model in the queue or running)

A lease made by the `preload` skill ends together with its reservation, so the model is free at that moment.

**Fencing tokens:** Each lease gets a monotonically increasing fencing token. Heartbeat requests must provide the correct token, preventing zombie leases from stale clients.

---

## Swap Rate Limiter

The older of the two limits on swaps; the other is the [swap brake](#6-the-swap-brake). It counts the model loads of the last minute and makes the pause between two loads longer when there are many:

```
Normal  (< 4 loads/min):   pause = 2.0s
Warn    (4-5 loads/min):   pause = 5.0s
Critical (>= 6 loads/min): pause = 10.0s
```

The next load, a swap or a preload by hand, waits until the pause since the last one is over. The swap brake (`scheduler.swap_brake`) asks for 8 seconds between loads by default, and the longer of the two counts. The limiter uses a rolling window of load timestamps. Level transitions are logged and audited. `--stress-test` can lower the thresholds for a card that gets too hot. To raise them, edit `broker.yaml`.

---

## Concurrent Dispatch

BASTION supports concurrent inference to co-resident models (models already loaded in VRAM):

**Phase 1 (non-blocking):**
- For each model with queued work that is already resident and has no in-flight request:
  - Dispatch without waiting for completion
  - Up to `max_concurrent_dispatches` (default 3) in parallel
  - A second model starts 100 ms after the first, so that the card's power does not jump twice at once. A model never waits for its own last request

**Phase 2 (blocking, serialized):**
- If a non-resident model needs dispatch (swap required):
  - Wait for the pause between loads and for the swap brake
  - Reserve VRAM atomically
  - Evict models if needed
  - Dispatch and wait for completion (serialized to prevent concurrent Ollama access during transitions)

**Rules:**
- Different co-resident models -> dispatch concurrently
- Same model with in-flight request -> serialize (OLLAMA_NUM_PARALLEL=1)
- Model swap needed -> one at a time
- Model with in-flight request -> cannot be evicted

---

## Watchdog Process Monitor

The `ProcessMonitor` runs as an async background task that periodically checks two health signals:

### Ollama Health Check
- Sends HTTP GET to Ollama's root endpoint (`/`)
- Measures response latency
- Tracks consecutive failures (non-200 responses or connection errors)

### GPU Lockup Detection
- Takes the same reading of the card as the scheduler, with `nvidia-smi` as an async subprocess
- Applies a configurable timeout (`gpu.nvidia_smi_timeout_seconds`, default 5 seconds)
- A timeout may mean that the driver is stuck
- Tracks consecutive timeouts separately from Ollama failures

### Health State Machine

```
HEALTHY  --(N consecutive failures)--> UNHEALTHY (scheduler drained)
UNHEALTHY --(both checks pass)------> HEALTHY   (scheduler resumed)
```

- **Failure threshold:** 3 consecutive failures before transitioning to unhealthy
- **On unhealthy:** Fires `on_unhealthy` callback (default: `scheduler.drain()`)
- **On recovery:** Fires `on_healthy` callback (default: `scheduler.resume()`)
- **Check interval:** 10 seconds

### Systemd Integration

The watchdog module also provides `sd_notify` integration for systemd service management:
- `notify_ready()` -- sends `READY=1` after startup
- `notify_watchdog()` -- sends `WATCHDOG=1` heartbeat
- `notify_stopping()` -- sends `STOPPING=1` during shutdown
- `notify_status(msg)` -- sends `STATUS=<msg>` for systemd status display

All sd_notify functions are safe no-ops when `NOTIFY_SOCKET` is not set (i.e., not running under systemd).
