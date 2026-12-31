# BASTION API Reference

BASTION has three groups of HTTP routes:

1. **Proxy routes** (`/api/*`, `/v1/*`) -- Ollama's own routes. Those that run a model go through the queue
2. **Admin routes** (`/broker/*`) -- status, control and monitoring
3. **Agent routes** (`/a2a/*`) -- tasks for other programs. They borrow ideas from A2A, but BASTION is [not an A2A server](#a2a-routes-a2a)

In **single-port mode** (default), all routes are served on port 11434.
In **two-port mode**, proxy routes are on port 11434 and admin/A2A routes are on the configured `admin_port`.

Interactive API docs are available at `/broker/docs` (Swagger UI) and `/broker/redoc` (ReDoc).
They need the key like every other `/broker` route, so open them on the broker's own machine.

---

## Every Route

| Route | Methods | What it does | Who gets in |
|---|---|---|---|
| `/` | GET, HEAD | [Says that Ollama is running](#root) | anyone |
| `/api/{path}` | GET, HEAD, POST, PUT, DELETE | [Ollama's native routes](#proxy-routes-api) | key |
| `/v1/{path}` | GET, HEAD, POST, PUT, DELETE | [OpenAI-compatible routes](#openai-compatible-routes--v1) | key |
| `//{path}` | GET, HEAD, POST, PUT, DELETE | [Redirects to the path without the extra slash](#extra-slashes) | anyone |
| `/broker/status` | GET | [The whole state in one answer](#get-brokerstatus) | key |
| `/broker/queue` | GET | [Who waits, and why nothing moves](#get-brokerqueue) | key |
| `/broker/health` | GET | [Whether the card and the scheduler are well](#get-brokerhealth) | key |
| `/broker/vram` | GET | [The memory bookings](#get-brokervram) | key |
| `/broker/metrics` | GET | [Metrics for Prometheus](#get-brokermetrics) | key |
| `/broker/recent` | GET | [The last 500 requests](#get-brokerrecent) | key |
| `/broker/latency` | GET | [Answer times per model](#get-brokerlatency) | key |
| `/broker/catalog` | GET | [Declared, loaded and installed models](#get-brokercatalog) | key |
| `/broker/version` | GET | [Which build runs, and since when](#get-brokerversion) | key |
| `/broker/processes` | GET | [Busy programs on the machine](#get-brokerprocesses) | key |
| `/broker/counters` | GET | [Totals since the start](#get-brokercounters) | key |
| `/broker/thrashing` | GET | [Which programs swap models too often](#get-brokerthrashing) | key |
| `/broker/contention` | GET | [How busy the machine is](#get-brokercontention) | key |
| `/broker/gpu/extended` | GET | [Throttling, PCIe traffic and driver errors](#get-brokergpuextended) | key |
| `/broker/correlation/risk` | GET | [How close the readings are to their limits](#get-brokercorrelationrisk) | key |
| `/broker/correlation/contentions` | GET | [Times when a busy machine slowed an answer](#get-brokercorrelationcontentions) | key |
| `/broker/snapshot` | GET | [All of the monitoring data at one moment](#get-brokersnapshot) | key |
| `/broker/snapshot/stream` | GET | [The same, sent every two seconds](#get-brokersnapshotstream) | key |
| `/broker/watchdog` | GET | [Whether Ollama and the card answer](#get-brokerwatchdog) | key |
| `/broker/livez` | GET | [Is the process alive?](#get-brokerlivez) | key |
| `/broker/readyz` | GET | [Does it take work?](#get-brokerreadyz) | key |
| `/broker/preload` | POST | [Load a model now](#post-brokerpreload) | key |
| `/broker/unload` | POST | [Take a model off the card](#post-brokerunload) | key |
| `/broker/drain` | POST | [Stop taking new work](#post-brokerdrain) | key, management token |
| `/broker/resume` | POST | [Take work again](#post-brokerresume) | key, management token |
| `/broker/control/restart` | POST | [Restart the broker](#post-brokercontrolrestart) | key, management token |
| `/broker/swap-brake` | POST | [Hold or release the swap brake](#post-brokerswap-brake) | key, management token |
| `/broker/intent` | POST | [Declare an intent: one priority for a group of requests](#post-brokerintent) | key |
| `/broker/intents` | GET | [The declared intents](#get-brokerintents) | key |
| `/broker/intent/{intent_id}` | DELETE | [Withdraw one](#delete-brokerintentintent_id) | key |
| `/broker/intent/{intent_id}/complete` | POST | [Say that one is finished](#post-brokerintentintent_idcomplete) | key |
| `/broker/docs` | GET | This list as a page to try out (Swagger UI). Your browser loads its scripts from the internet | key |
| `/broker/redoc` | GET | The same as a page to read (ReDoc) | key |
| `/broker/openapi.json` | GET | The same for programs (OpenAPI) | key |
| `/.well-known/agent-card.json` | GET | [What agents can ask for](#get-well-knownagent-cardjson) | anyone |
| `/a2a/extended-card` | GET | [The same with models and fields](#get-a2aextended-card) | agent token |
| `/a2a/tasks` | POST | [Start a task](#post-a2atasks) | agent token |
| `/a2a/tasks/{task_id}` | GET, DELETE | [Read a task](#get-a2ataskstask_id), or [cancel it](#delete-a2ataskstask_id) | agent token |
| `/a2a/tasks/{task_id}/stream` | GET | [Follow a task](#get-a2ataskstask_idstream) | agent token |
| `/a2a/stats` | GET | [How many tasks are kept](#get-a2astats) | agent token |
| `/a2a/leases/{lease_id}` | DELETE | [Give a reserved model back](#delete-a2aleaseslease_id) | agent token |
| `/a2a/leases/{lease_id}/heartbeat` | POST | [Keep a reserved model](#post-a2aleaseslease_idheartbeat) | agent token |

Who gets in:

| Word in the table | Until you change the config | Once it is set |
|---|---|---|
| anyone | Nothing is asked | Nothing is asked |
| key | Nothing is asked | With `auth.enabled: true`, a caller on another machine needs the key. A program on this machine needs it only with `auth.require_auth_loopback: true` |
| management token | Nothing is asked | With a [management token](security.md#7-gate-model-management-and-the-safety-controls), every caller needs it, on this machine too. Ollama's own [management routes](#passthrough-endpoints) need it as well |
| agent token | The routes are off and answer 501 | With `a2a.enabled: true` and tokens in `a2a.tokens`, every caller needs one of those. Without such tokens the rule is the one for **key** |

A route that is not in the table is a 404, and a method that is not is a 405. A `HEAD` works
where the table says so.

## Headers

What you can send:

| Header | What it does |
|---|---|
| `Authorization: Bearer <key>` | The key, or the agent token on `/a2a` |
| `X-Bastion-Management-Token` | The management token |
| `X-Broker-Priority` | `interactive`, `agent`, `pipeline` or `background`. Any other word is ignored |
| `X-Broker-Intent` | The `intent_id` of a [declared intent](#intents-one-priority-for-a-group-of-requests). The request gets its priority, unless `X-Broker-Priority` names one |
| `X-Agent-ID` | A name for your program, for `/broker/recent`, the metrics and the thrashing detector |
| `X-Task-Complexity` | `simple`, `moderate` or `complex`; see [`POST /api/generate`](#post-apigenerate) |

What comes back, beside the usual ones:

| Header | When |
|---|---|
| `Retry-After` | With a 429 from the rate limit, and with some of the [503 answers](#error-responses): how many seconds to wait |
| `X-Prompt-Tokens`, `X-Completion-Tokens` | On the answer to a queued request that is not streamed, if Ollama counted them. `/api/embed` counts as streamed unless you send `"stream": false` |
| `X-Model-Requested`, `X-Model-Routed`, `X-Routing-Reason` | When the config has a model for the `X-Task-Complexity` you sent, also if the `model` in your request was kept. `X-Routing-Reason` says which: it then ends in `-skipped-explicit-model` |
| `X-Swap-Penalty-Warning` | When your program makes models swap too often |

Of the headers Ollama sends, only the content type is passed on.

---

## Proxy Routes (`/api/*`)

These routes transparently proxy requests to the Ollama backend. By default they ask for no
key. With `auth.enabled: true`, a request from another machine needs the key here too, and
gets a 401 without it. Programs on BASTION's own machine still get in, unless
`auth.require_auth_loopback` is on.

A browser front end that Ollama lets in works here too: its preflight is answered,
and answers carry the `Access-Control-Allow-Origin` header. Any other web page gets a
403. See [Security](security.md#web-pages-and-browser-front-ends).

### Scheduled Endpoints

Requests to these endpoints pass through the affinity queue and scheduler. The proxy injects `use_mmap: false` and default `num_ctx` into the options payload, when the request leaves them out or sends `null`. The default `num_ctx` is 4096; Ollama cuts a longer prompt without an error (see [Troubleshooting](troubleshooting.md#a-chat-forgets-how-it-began-or-an-answer-ignores-part-of-a-long-text)).

Two kinds of request never wait and never unload another model:

- **The model is not installed.** The answer is Ollama's own 404, or its 400 for a name it can't read, such as `llama3 8b`. BASTION reads Ollama's list of models, at most every ten seconds, and asks Ollama about a name that is not in it. If the list can't be read, the request is queued as usual. A request that names no model gets a 400.
- **It only unloads a model:** `keep_alive: 0` and no `prompt` or `messages`, as `ollama stop` sends it. It goes straight to Ollama.

A request that names no model gets a 400.

A request belongs to its client:

- **The client hangs up.** A waiting request leaves the queue, and a running one is
  broken off in Ollama. If its client left before the answer began, `GET /broker/recent`
  shows it with status 499. A request that left the queue is not listed there.
- **The client stays but stops reading a stream.** When one piece of the answer has
  waited 30 seconds for its reader, BASTION ends the answer, and other requests go
  on. A client that reads again finds the rest of what was on its way, and then a
  line with an `error`.
- **The answer takes long.** A stream has no time limit as long as it moves on.
  `proxy.inference_timeout_seconds` limits the wait for the next piece, not the whole.

#### `POST /api/generate`

Generate text from a prompt. As in Ollama, the answer streams unless the request says
`"stream": false`; `null` counts as left out.

```bash
curl -X POST http://localhost:11434/api/generate \
  -d '{"model": "mymodel:8b", "prompt": "Hello world"}'
```

**Response:** Ollama's own, one JSON object per line. The last one has `"done": true` and
the counts. With `"stream": false` it is a single object:

```json
{"model": "mymodel:8b", "created_at": "2026-12-24T10:00:01Z", "response": "Hello!", "done": true, "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 3}
```

**Priority**, in this order:
- `X-Broker-Priority` header: `interactive`, `agent`, `pipeline`, `background`
- `X-Broker-Intent` header: the priority of a [declared intent](#intents-one-priority-for-a-group-of-requests)
- User-Agent containing "ollama" is auto-classified as `interactive`
- Default: `agent`

**Fields the broker acts on:** `model`, `options`, `keep_alive` and `stream`. Like Ollama,
it takes field names in any case and lets the last of two win, and it passes them on in
lower case. `model` must be a string of at most 256 printable characters, and `options` an
object. Anything else gets a 400 that names the field.

**`X-Task-Complexity` header:** `simple` or `moderate` picks the model set for it under
[`complexity_routing`](configuration.md#complexity_routing), if the request names none. A
`model` in the request wins, unless `override_explicit` is on. A request marked `complex`
is refused with a 422 while complexity routing is enabled, which is the default.

#### `POST /api/chat`

Multi-turn chat completion.

```bash
curl -X POST http://localhost:11434/api/chat \
  -d '{
    "model": "mymodel:14b",
    "messages": [{"role": "user", "content": "Hi"}]
  }'
```

#### `POST /api/embed`

Generate embeddings.

```bash
curl -X POST http://localhost:11434/api/embed \
  -d '{"model": "nomic-embed-text", "input": "Hello world"}'
```

### Passthrough Endpoints

These endpoints forward directly to Ollama without scheduling:

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/tags` | GET | List available models |
| `/api/ps` | GET | List loaded models |
| `/api/version` | GET | Ollama's version |
| `/api/show` | POST | Show model details |
| `/api/pull` | POST | Pull a model (management) |
| `/api/push` | POST | Push a model (management) |
| `/api/delete` | DELETE | Delete a model (management) |
| `/api/copy` | POST | Copy a model (management) |
| `/api/create` | POST | Create a model (management) |
| `/api/blobs` | * | Blob operations (management) |

The answer comes back as Ollama sent it: its status, its content type and its bytes. So
a failed pull or push keeps Ollama's error status, also with `"stream": false`. A `HEAD`
request gets the status and the length without a body.

`POST /api/embeddings`, the older embeddings route, is forwarded without scheduling
too, although it runs a model. Send `/api/embed` instead to get the queue.

A model that Ollama runs in its cloud or on another machine takes no place on the card.
A request for one on a queued route skips the queue and the swap limits, and gets no
`use_mmap` or `num_ctx` added. The same goes for an agent's `infer` and `batch_infer`.

A request that runs a model without the queue, here or under `/v1`, gets a 503 while
the card can't take it. Queued requests wait instead, unless the broker is draining.

| `reason_code` (`code` under `/v1`) | Why | `Retry-After` |
|---|---|---|
| `gpu_unsafe` | The card is hotter than `gpu.max_temperature_c`, or draws more than `gpu.max_power_watts`. The message names the figure and the limit | yes, `scheduler.gpu_unsafe_backoff_seconds` |
| `gpu_unreadable` | The card can't be read | no |

The management routes need the `X-Bastion-Management-Token` header once a management
token is set (401 without it, 403 when it is wrong, 503 when the configured hash is
malformed). So do Ollama's routes for an ollama.com account, such as `/api/me` and
`/api/signin`. See
[Security, step 7](security.md#7-gate-model-management-and-the-safety-controls).

### Root

#### `GET /`

Returns the plain text `Ollama is running`, as Ollama does. Some clients check for it.

### Extra slashes

A doubled or trailing slash in an `/api` or `/v1` path, such as `//api/chat`, gets a 307
to the clean path. An app does this when its base address ends in a slash. The request
that follows is checked like any other.

---

## OpenAI-compatible routes — `/v1/*`

The three OpenAI inference routes are scheduled like `/api`. BASTION rewrites each
request as its native twin, so it is queued, booked in the VRAM ledger, counted by
the swap brake, and gets `use_mmap: false` and the configured `num_ctx`. The
native answer is rewritten back into the OpenAI shape (see
[ADR-013](adrs/ADR-013-openai-route-translation.md)).

| Route | Scheduled as | Notes |
|---|---|---|
| `POST /v1/chat/completions` | `/api/chat` | JSON, or server-sent events with `stream: true` |
| `POST /v1/completions` | `/api/generate` | JSON, or server-sent events with `stream: true` |
| `POST /v1/embeddings` | `/api/embed` | `encoding_format` `float` or `base64` |
| `GET /v1/models` | passthrough | stays open during a drain. `POST`, `PUT` and `DELETE` get a 403: the broker loads and unloads models itself (`POST /broker/preload`, `POST /broker/unload`) |
| any other `/v1` path | passthrough, unscheduled | the answer arrives as Ollama sends it, streams included; counted under `openai_routes` on `/broker/status`; `proxy.openai_unscheduled: refuse` answers 403 instead. Refused with a 503 [while the card can't take it](#passthrough-endpoints) |

Same auth and rate limits as `/api/*`.

```bash
curl http://localhost:11434/v1/chat/completions \
  -d '{"model": "mymodel:8b", "messages": [{"role": "user", "content": "Hi"}]}'
```

```json
{
  "id": "chatcmpl-01d1823a10dca15ecf23d6d5",
  "object": "chat.completion",
  "created": 1798088106,
  "model": "mymodel:8b",
  "system_fingerprint": "fp_ollama",
  "choices": [
    {"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}
  ],
  "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}
}
```

With `"stream": true` the same comes in pieces (`chat.completion.chunk`), one `data:`
line each, and the last line is `data: [DONE]`.

What differs from Ollama's own OpenAI layer:

- **A field whose silent drop would change the answer is refused with a 400:**
  `n` > 1, `best_of` > 1, `echo`, `logprobs`, more than one prompt, and
  token-array input.
- **Images must be base64 `data:` URIs;** the broker never fetches a URL. Sound in
  an `input_audio` part is passed on.
- **`temperature` and `top_p` stay unset when the request leaves them out,** so the
  model's own values apply. Ollama's layer sets both to 1.0, which can draw other
  answers.
- **Text parts are joined with a line break.** Ollama's layer makes a message of each
  one, and some models then never see the second part of a system prompt, or lose a
  tool call. A picture in a user's message does become a message of its own, as in
  Ollama's layer, so it keeps its place among the words.
- **`keep_alive` is not forwarded,** so a `/v1` client cannot pin a model.
- **Sampling fields that OpenAI does not define are passed on** where Ollama knows
  them: `top_k`, `min_p`, `typical_p`, `repeat_penalty` and `repeat_last_n`. So is
  the thinking switch some clients put in `chat_template_kwargs`
  (`enable_thinking`, `reasoning_effort`). `think` and `reasoning_effort` at the top
  level win over it.
- **A sampling field or a `max_tokens` that is not a number is refused with a 400.**
- **Any other field is dropped and named in the broker's log,** once per field:
  `logit_bias` and `tool_choice`, for example, or `messages[].name` for a field
  inside a message. Native settings such as `num_ctx` go inside `options`.
- **A non-standard `options` object is honoured** and wins over the injected
  options, as on `/api`. Send `"options": {"num_ctx": 32768}` to run a larger
  context than the configured default.
- **Errors use OpenAI's envelope,** `{"error": {"message", "type", "param",
  "code"}}`. BASTION's own refusals keep their status and `Retry-After`, and put
  their `reason_code` (`draining`, `ollama_unreachable`, `swap_brake_shed`, ...) in `code`.

---

## Admin Routes (`/broker/*`)

Broker management and monitoring. Protected by API key auth when `auth.enabled: true` in config.

**Authentication:** When enabled, send `Authorization: Bearer <api_key>` header.
Without it the answer is a 401, `{"detail": "Missing Authorization header"}`, and with a
wrong key `{"detail": "Invalid API key"}`.

Times such as `timestamp` are seconds since 1970 (UTC). Sizes in `_gb` and `_mb` count
1024 MB to a GB. The longer examples below are shortened; a real answer has more fields.

### Status & Monitoring

#### `GET /broker/status`

Full broker status including queue, GPU, loaded models, and VRAM ledger.

```bash
curl http://localhost:11434/broker/status
```

**Response:**
```json
{
  "version": "0.7.0",
  "uptime_seconds": 3600.0,
  "queue_depth": 2,
  "queue_by_model": {"model-a": 1, "model-b": 1},
  "loaded_models": [
    {"name": "model-a", "size_bytes": 5905580032, "vram_gb": 5.5, "declared_vram_gb": 6.0}
  ],
  "gpu": {
    "gpu_index": 0,
    "cards_found": 1,
    "temperature_c": 45,
    "vram_used_mb": 6200,
    "vram_free_mb": 26568,
    "vram_total_mb": 32768,
    "power_draw_watts": 125.0,
    "power_limit_watts": 450.0
  },
  "current_model": "model-a",
  "total_requests_served": 150,
  "total_model_swaps": 12,
  "failed_model_swaps": 0,
  "state": "running",
  "gpu_is_safe": true,
  "gpu_state": "ok",
  "gpu_state_reason": null,
  "vram_state": "ok",
  "vram_ledger": {
    "total_bytes": 34359738368,
    "safety_margin_bytes": 3435973836,
    "allocated_bytes": 5905580032,
    "reserved_bytes": 0,
    "available_bytes": 25018184500,
    "active_reservations": 0,
    "reservations": []
  }
}
```

`gpu` is about one card, number `gpu_index`. `cards_found` is how many NVIDIA cards the machine has, or `null` while that is not known; only the one is watched.

`gpu_state` says what the last GPU reading came back with ([ADR-014](adrs/ADR-014-unreadable-gpu-is-unknown.md)):

| `gpu_state` | Meaning | `gpu_is_safe` | New work |
|---|---|---|---|
| `ok` | The card answered | `true`, or `false` over the heat or power limit | Allowed under the limits |
| `unknown` | The reading failed; `gpu_state_reason` holds the cause | `null` | Paused after a second failure at least a second later; a model load is refused at once |
| `unmonitored` | No `nvidia-smi` on this host, or a card that reports no temperature, memory or power | `true` | Allowed |

The response also carries the limits that new work is held to, and the state of BASTION's protections:

| Field | Meaning |
|---|---|
| `max_vram_gb` | The memory budget for models |
| `max_temperature_c`, `max_power_watts` | Above these the card counts as unsafe |
| `brake_holding` | Whether the swap brake would hold back a model load now. `brake_hold_reason` says why, and `brake_hold_remaining_s` for how much longer. When several things hold it, both speak of the one that lasts longest. The time is `0` when the end does not depend on time alone |
| `brake_state` | The brake's own state: `closed`, `throttled`, `open` (a pause of `cooloff_remaining_s` after too many loads) or `half_open` (one load as a trial). `closed` does not mean that nothing is held: the short holds between two loads do not change the state |
| `brake_latched_models` | Models that the brake refuses to load for now: they need the place of a pinned model, are bigger than the memory budget, keep pushing another model out and back in, or were just unloaded by hand |
| `force_engage_active`, `force_release_active` | The brake is held shut, or switched off, by [`POST /broker/swap-brake`](#post-brokerswap-brake). `brake_state` does not change with them, `brake_holding` does |
| `brake_enabled` | `false` when the configuration switches the brake off |
| `windowed_rate_per_min` | How many models BASTION loaded and unloaded in the last minute |
| `pinned_models`, `pinned_vram_gb` | Models a program asked Ollama to keep loaded, and what they hold |
| `strain_governor` | `level_name` is `normal`, `pace` (short rests) or `cooldown` (a longer rest, `cooling_for_seconds` left) |

`vram_state` is `"ok"` when `loaded_models` reflects a live `/api/ps` read, `"unknown"` when Ollama was unreachable — in that case `loaded_models` is an empty placeholder, not a verified empty.

`vram_gb` is what the loaded model is booked at: Ollama's own figure, but not less than what `models[<name>].vram_gb` declares or, for an undeclared model, than the size of its file. `size_vram` is Ollama's figure in bytes, and `declared_vram_gb` is the declared size, or `null`. If Ollama's figure is the larger one, raise the config entry: decisions taken *before* the model loads use the declared size. If it is smaller, leave the entry alone unless `nvidia-smi` says the same; Ollama's figure can be far too low.

#### `GET /broker/queue`

Detailed queue view.

```bash
curl http://localhost:11434/broker/queue
```

**Response:**
```json
{
  "models": {"model-a": 3, "model-b": 1},
  "total": 4,
  "pending_grants": 1,
  "inflight": {"model-a": 1},
  "inflight_total": 1,
  "scheduler_state": "running",
  "stall_reason": "",
  "stall_detail": "",
  "stall_since": null,
  "cooldown_remaining": 0.0
}
```

`models` counts the requests that wait, and `inflight` the ones that run. While requests
wait and nothing can start, `stall_reason` holds a short code such as `non_resident_models`
or `gpu_unsafe`, and `stall_detail` the rest.

#### `GET /broker/health`

GPU health check. Reports safety status, GPU metrics, scheduler and drain state, the watchdog's GPU verdict, and circuit breaker state.

```bash
curl http://localhost:11434/broker/health
```

**Response:**
```json
{
  "healthy": true,
  "reason": "OK",
  "gpu": {
    "temperature_c": 42,
    "vram_used_mb": 5800,
    "vram_free_mb": 26968,
    "vram_total_mb": 32768,
    "power_draw_watts": 110.0
  },
  "gpu_data": true,
  "gpu_state": "ok",
  "scheduler_running": true,
  "scheduler_state": "running",
  "drain_reason": null,
  "watchdog_gpu_state": "responsive",
  "circuit": "closed"
}
```

| Field | Meaning |
|-------|---------|
| `healthy` | `false` when the GPU is over a safety limit, while new work is paused because the GPU can't be read, or while the scheduler is draining |
| `reason` | `OK`, the limit that was crossed, `draining: <cause>`, `The GPU can't be read: <cause>`, or `unknown: no GPU data` on a host with no GPU readings to give |
| `gpu_data` | `false` when no GPU reading came back (no NVIDIA GPU, or `nvidia-smi` failing) |
| `gpu_state` | `ok`, `unknown` or `unmonitored`, as on `/broker/status` |
| `scheduler_state` | `running` or `draining` |
| `drain_reason` | Why the scheduler is draining (the watchdog's cause, or an operator drain), else `null` |
| `watchdog_gpu_state` | The watchdog's latest `gpu_state` (see `/broker/watchdog`) |

#### `GET /broker/vram`

VRAM ledger status from VRAMManager. Shows the full assume/confirm/forget ledger state.

```bash
curl http://localhost:11434/broker/vram
```

**Response:**
```json
{
  "total_bytes": 34359738368,
  "safety_margin_bytes": 3435973836,
  "allocated_bytes": 5905580032,
  "reserved_bytes": 0,
  "available_bytes": 25018184500,
  "active_reservations": 0,
  "model_allocations": {"model-a": 5905580032},
  "reservations": []
}
```

`allocated_bytes` is booked for loaded models, and `reserved_bytes` for loads on their way.

#### `GET /broker/metrics`

Prometheus metrics in text exposition format. Returns 501 if `prometheus-client` is not installed.

```bash
curl http://localhost:11434/broker/metrics
```

Install with: `pip install "bastion-broker[metrics]"`

**Metrics for requests and models:**
- `bastion_requests_total` -- total requests by endpoint, status, tier
- `bastion_request_duration_seconds` -- from the arrival of a request to the last byte of its answer, time in the queue included, by endpoint, model, tier. Only `/api` requests that name a model are in it
- `bastion_request_queue_wait_seconds` -- time in queue (labels: priority, model)
- `bastion_llm_time_to_first_token_seconds` -- streaming TTFT
- `bastion_concurrent_requests_active` -- requests that run in Ollama now
- `bastion_queue_depth` -- requests that wait, per model. A model has no series until its first request has waited
- `bastion_model_swap_total` -- model transitions
- `bastion_model_swap_duration_seconds` -- swap time histogram
- `bastion_cooldown_waits_total` -- scheduler cooldown count
- `bastion_thrashing_detector_halt_total` -- how often a program was warned or held for swapping too much, by `agent_id` and verdict

**Metrics for the card:**
- `bastion_vram_used_bytes`, `bastion_vram_used_mb` -- memory on the card that the loaded models hold, by Ollama's figures. Compare it with the budget, `max_vram_gb` on `/broker/status`. Other programs on the card are not in it. While Ollama can't be reached, both keep their last figure
- `bastion_pinned_vram_gb` -- the part of that memory that belongs to models a program asked Ollama to keep loaded. It too keeps its last figure while Ollama can't be reached
- `bastion_vram_ledger_drift_mb` -- memory in use on the card, less what BASTION has booked
- `bastion_vram_reconcile_stale_total`, `bastion_vram_reconcile_import_total` -- bookings dropped because Ollama had unloaded the model, and models found loaded without a booking
- `bastion_gpu_temperature_celsius` -- GPU temperature
- `bastion_gpu_power_watts`, `bastion_gpu_power_cap_watts` -- power draw and power limit
- `bastion_hardware_gate_blind_total` -- how often BASTION could not read the card's free memory and went on without that check, counted once per outage. It stays 0 while loads are refused instead

**Metrics for the brakes:**
- `bastion_swap_brake_state` -- 0 closed, 1 throttled, 2 half open, 3 open
- `bastion_swap_brake_engaged_total` -- how often the brake began to hold loads
- `bastion_swap_brake_force_active` -- 1 while the brake is switched off by hand
- `bastion_swap_rate_per_min` -- models loaded in the last minute
- `bastion_strain_governor_state` -- 0 normal, 1 short rests, 2 a longer rest

The first four are written while requests wait. In between they keep their last figure, so
look at `/broker/status` for the brake as it is now.

**Metrics for the machine:**
- `bastion_risk_index`, `bastion_risk_dominant_factor_total` -- see [`/broker/correlation/risk`](#get-brokercorrelationrisk)
- `bastion_contention_events_total` -- see [`/broker/correlation/contentions`](#get-brokercorrelationcontentions), by `kind`
- `bastion_thermal_coupling_active`, `bastion_thermal_headroom_celsius` -- whether heat from the processor drives the shared cooling, and how many degrees are left

**Metrics for agent tasks:**
- `bastion_a2a_tasks_total` -- A2A task submissions and outcomes
- `bastion_a2a_errors_total` -- A2A error counts
- `bastion_a2a_task_duration_seconds` -- A2A task duration
- `bastion_a2a_task_queue_wait_seconds` -- time from the arrival of a task to its start. Its request then waits in the common queue
- `bastion_a2a_tasks_active` -- A2A tasks that are `submitted` or `working` now, by `state`

Labels come from a fixed set, so that nobody can fill the broker's memory with made-up
names. `endpoint` is a known Ollama path, a path listed in the config, or the pattern of
a broker route such as `/a2a/tasks/{task_id}`. `model` is a declared or an installed
model. Everything else is counted as `other`. Agent ids are the exception: clients choose
them, so the first 50 get a label and the rest are `other`. The broker keeps the first
128 characters of an `X-Agent-ID`, here and everywhere else.

#### `GET /broker/recent`

Last 500 completed requests for the dashboard trace viewer and rolling-window latency aggregation. Each entry feeds `/broker/latency`.

```bash
curl http://localhost:11434/broker/recent
```

**Response:**
```json
[
  {
    "timestamp": 1709740800.0,
    "model": "model-a",
    "endpoint": "/api/generate",
    "tier": "interactive",
    "queue_wait_s": 0.05,
    "duration_s": 2.3,
    "status_code": 200,
    "streaming": true,
    "source": "my-agent",
    "prompt_eval_count": 12,
    "eval_count": 96,
    "prefill_tps": 120.0,
    "decode_tps": 48.0,
    "ttft_s": 0.31,
    "ctx_utilization": 0.026
  }
]
```

The last six come from Ollama's own counts: tokens read and written, tokens per second for
each, seconds until the first piece, and the part of the context that was used. They are
`null` when Ollama sent none. The newest request comes first.

Samples are recorded at **true completion**: for streaming requests that is after the last byte reached the client, so `duration_s` covers the full stream (not response-object construction). `status_code` is the real outcome — upstream error statuses propagate, and backend-unavailable failures record `502`. Requests rejected before dispatch (queue full, circuit breaker open, complexity-reject) are not sampled.

`source` is the client's **declared** identity: the `X-Agent-ID` header when sent, otherwise the User-Agent product token (`ollama/0.5.1` → `"ollama"`), otherwise `null`. Set `X-Agent-ID` on your clients to make the dashboard's Request Trace attribute work per agent/pipeline — the broker deliberately does not attempt process-level sniffing (connection pooling and proxied paths would misattribute it).

#### `GET /broker/latency`

Per-model latency percentiles over a rolling window, aggregated from the `_recent_requests` ring buffer.

**Query parameters:**

| name | type | default | description |
|---|---|---|---|
| `window_s` | float | `300.0` | Rolling window in seconds. Clamped server-side to `[10.0, 3600.0]`. |

Models with fewer than 3 samples in the window are omitted from `per_model` (single-call noise), but the `overall` bucket aggregates all in-window samples regardless of the floor.

```bash
curl 'http://localhost:11434/broker/latency?window_s=300'
```

**Response:**
```json
{
  "window_s": 287.4,
  "requested_window_s": 300.0,
  "sample_total": 42,
  "per_model": [
    {
      "model": "qwen3:30b",
      "sample_count": 27,
      "p50_s": 1.42,
      "p95_s": 4.81,
      "p99_s": 7.10,
      "queue_wait_p50_s": 0.02,
      "queue_wait_p95_s": 0.31,
      "error_count": 1,
      "error_rate": 0.037
    }
  ],
  "overall": {
    "model": "__overall__",
    "sample_count": 42,
    "p50_s": 1.51,
    "p95_s": 5.20,
    "p99_s": 7.40,
    "queue_wait_p50_s": 0.02,
    "queue_wait_p95_s": 0.38,
    "error_count": 2,
    "error_rate": 0.048
  }
}
```

**Notes:**
- `window_s` (top-level) reflects the *actual* age of the oldest in-window sample, not the requested window. Lets consumers detect a young broker (`window_s << requested_window_s`). Clamped at `0.0` even if a sample carries a future timestamp (clock steps).
- Buckets only exist for `sample_count >= 1`, so percentile fields are always populated in practice; `overall` is `null` (and `per_model` empty) when the window holds no samples at all.
- `error_rate = error_count / sample_count` over `status_code >= 400`. Statuses reflect real outcomes (upstream errors and `502` backend failures included), so a non-zero error rate during an Ollama outage is expected and meaningful.
- Durations mix streaming and non-streaming requests; both are measured end-to-end (dispatch to last byte). Each raw sample in `/broker/recent` carries a `streaming` flag if you need to separate the populations.

#### `GET /broker/catalog`

Registered models from `broker.yaml`, enriched with runtime VRAM-tracker residency state.

```bash
curl http://localhost:11434/broker/catalog
```

**Response:**
```json
{
  "models": [
    {
      "name": "qwen3:30b",
      "vram_gb": 18.5,
      "default_num_ctx": 4096,
      "tags": ["reasoning"],
      "always_allowed": false,
      "currently_loaded": true,
      "actual_vram_gb": 18.7,
      "is_evictable": false
    },
    {
      "name": "nomic-embed-text",
      "vram_gb": 0.4,
      "default_num_ctx": 4096,
      "tags": ["embedding"],
      "always_allowed": true,
      "currently_loaded": true,
      "actual_vram_gb": 0.4,
      "is_evictable": false
    }
  ],
  "loaded_models": ["qwen3:30b", "nomic-embed-text:latest"],
  "installed_models": ["llama3.1:8b", "nomic-embed-text:latest", "qwen3:30b"],
  "total": 2,
  "loaded_count": 2,
  "evictable_count": 0,
  "registry_source": "/etc/bastion/broker.yaml",
  "snapshot_age_s": 0.004,
  "residency_state": "ok"
}
```

**Notes:**
- `models` holds what `broker.yaml` declares. `loaded_models` and `installed_models` come from Ollama and name every model.
- `is_evictable` is `true` iff the model is currently loaded AND is not the scheduler's `current_model` AND is not marked `always_allowed` in `broker.yaml`. The flag is computed at response time and can flip between calls if a swap is in flight.
- Residency matching is tag-aware: a registry key `nomic-embed-text` matches an `/api/ps` report of `nomic-embed-text:latest` (the implicit `:latest` tag is normalized on both sides).
- `registry_source` is the resolved path of the loaded `broker.yaml` with the home directory redacted to `~`, or `"<unknown>"` for default/no-file configs.
- When `/api/ps` is unreachable, the response stays valid: `residency_state` becomes `"unknown"`, `loaded_count` collapses to `0`, and `currently_loaded` is `false` for every entry — placeholders, not verified emptiness. The registry shape itself is always queryable.

#### `GET /broker/version`

Stable build identity for clients that need to detect mid-batch redeploys: pin `git_sha` at batch start and treat a changed SHA (or a changed `boot_time_unix` at the same SHA) on retry as "the broker restarted under you", not a transient infra blip.

```bash
curl http://localhost:11434/broker/version
```

**Response:**
```json
{
  "version": "0.7.0",
  "git_sha": "a93d40ad94f30523c9c92337decaaee3de32c83a",
  "commits_behind": 0,
  "boot_time_unix": 1780300800.0,
  "boot_time_iso": "2026-06-11T20:00:00+00:00"
}
```

**Notes:**
- `git_sha` is `BASTION_GIT_SHA` (env, set by deploy tooling) when present, otherwise `git rev-parse HEAD` for development checkouts (only when the package root itself is a git checkout), otherwise `"unknown"`. Always a string — clients compare for equality.
- `commits_behind` is how many commits the broker's own checkout has on top of the running one, so what a restart would bring. The count can be half a minute old. `null` when there is nothing to compare, as in a `pip` install.
- Like every `/broker/*` route, this endpoint is gated by admin auth when `auth.enabled` is set. With auth off (the default) it tells every program that can reach the port which build is running.

#### `GET /broker/processes`

The busiest programs on the broker's machine, the programs that hold memory on the
card, and which of them are Ollama's. The same data is the `process` part of
`GET /broker/snapshot`.

A program appears under the kernel's short name only: 15 letters at most, without
arguments. Titles, command lines, paths and unit names are never sent, because they
can hold keys and any local program can read this route.

| Field | Description |
|-------|-------------|
| `top_processes` | The programs that use the most CPU or memory. `cpu_pct` counts one core as 100, and is 0 the first time a program is seen |
| `gpu_processes` | What `nvidia-smi` lists, with `vram_mb`. `name` is empty when the broker can't see the process |
| `gpu_processes[].start_ticks` | When the program started, as the kernel counts it. It tells a program from a later one with the same PID |
| `own_pids` | PID to role: `bastion`, `ollama` or `runner`. No `ollama` in it means that the broker can't say which process it is, or that Ollama is down |
| `watchlist_hits` | The programs named in `observability.process_watchlist` |
| `recent_churn_events` | Bursts of new processes, with a few of their names |
| `machine` | A code for this machine, boot and container. PIDs mean something only to a reader that has the same one |

```bash
curl http://localhost:11434/broker/processes
```

**Response:**
```json
{
  "top_processes": [
    {
      "pid": 4711,
      "name": "ollama",
      "cpu_pct": 212.5,
      "rss_mb": 1840.0,
      "io_read_bytes_s": 0.0,
      "io_write_bytes_s": 0.0,
      "is_inference_owned": true,
      "role": "ollama",
      "watchlisted": false,
      "gpu_row": null
    }
  ],
  "gpu_processes": [],
  "own_pids": {"4711": "ollama", "4720": "bastion"},
  "watchlist_hits": [],
  "recent_churn_events": [],
  "collected_at": 1798087436.55,
  "gpu_collected_at": 1798087434.62,
  "machine": "287dacb45458c587"
}
```

#### `GET /broker/counters`

Totals since the broker started, for a monitor that works out rates. A new `reset_epoch`
means that the broker has restarted and every total began again at 0.

```bash
curl http://localhost:11434/broker/counters
```

**Response:**
```json
{
  "reset_epoch": "2026-12-24T04:43:54.499323+00:00",
  "total_requests_served": 150,
  "total_dispatched": 152,
  "model_swap_total": 12,
  "thrashing_halt_total": 0
}
```

#### `GET /broker/thrashing`

Which programs make models swap too often. Only programs that send an `X-Agent-ID` are
watched.

| Field | Meaning |
|---|---|
| `detector_state` | The worst verdict of all |
| `verdict` | `OK`, `WARNED` (its answers carry `X-Swap-Penalty-Warning`) or `HALTED` (its requests get a 429). `HALTED` comes only with `thrashing_detection.mode: strict` |
| `cooloff_remaining_s` | How long it stays halted |
| `swap_ratio` | The part of its latest requests that asked for another model than the one before |
| `last_run_s` | Seconds since its last request |

```bash
curl http://localhost:11434/broker/thrashing
```

**Response:**
```json
{
  "detector_state": "WARNED",
  "agents": [
    {
      "agent_id": "my-agent",
      "verdict": "WARNED",
      "cooloff_remaining_s": 0.0,
      "swap_ratio": 0.6,
      "last_run_s": 4.2
    }
  ]
}
```

#### `GET /broker/contention`

How busy the machine is, beside the card. The `psi_` figures are Linux's own: the part of
the last ten seconds, in percent, in which some or all programs had to wait for the
processor, for memory or for a disk. A figure is `null` where the system does not give it.

```bash
curl http://localhost:11434/broker/contention
```

**Response:**
```json
{
  "psi_cpu_some_avg10": 0.54,
  "psi_cpu_full_avg10": 0.0,
  "psi_mem_some_avg10": 0.45,
  "psi_mem_full_avg10": 0.42,
  "psi_io_some_avg10": 1.01,
  "psi_io_full_avg10": 0.79,
  "swap_in_rate_mb_s": 0.0,
  "swap_out_rate_mb_s": 0.0,
  "block_devices": [
    {
      "device": "nvme0n1",
      "util_pct": 13.6,
      "read_await_ms": 0.375,
      "write_await_ms": 0.481,
      "read_rate_mb_s": 0.2,
      "write_rate_mb_s": 10.9
    }
  ],
  "cpu_package_watts": null,
  "gpu_board_watts": null,
  "oom_kill_total": 0,
  "oom_kill_rate": 0.0,
  "sampled_at": 1798087436.55
}
```

`oom_kill_total` counts programs that Linux ended because memory ran out. Swap here is the
system's swap space, not a model swap.

#### `GET /broker/gpu/extended`

What `nvidia-smi` and the kernel log say about the card beyond the basic readings, read
every 30 seconds. `throttle_reasons` names why the card runs slower than it could.
`recent_xids` holds NVIDIA driver errors (Xid) from the kernel log.

```bash
curl http://localhost:11434/broker/gpu/extended
```

**Response:**
```json
{
  "throttle_reasons": [],
  "pcie_tx_kb_s": 1200,
  "pcie_rx_kb_s": 5400,
  "recent_xids": [],
  "xid_count_since_start": null,
  "xid_scan_error": "dmesg: read kernel buffer failed: Operation not permitted",
  "last_polled_at": 1798087434.64
}
```

`xid_count_since_start` is `null` while the kernel log can't be read, and `xid_scan_error`
says why. Most systems let only an administrator read it.

#### `GET /broker/correlation/risk`

A score from 0 to 1 that says how close the readings are to their limits. It is a rule of
thumb, not a forecast: nothing shows that a high score comes before a crash. `level` is
`nominal`, `elevated`, `high` or `critical`. `component_scores` holds a score for each
reading there was, and `dominant_factor` names the one that counts most.

```bash
curl http://localhost:11434/broker/correlation/risk
```

**Response:**
```json
{
  "risk_index": {
    "score": 0.27,
    "level": "nominal",
    "component_scores": {
      "vram_headroom": 0.2,
      "thermal_headroom": 0.81,
      "swap_rate": 0.0,
      "memory_psi": 0.0
    },
    "dominant_factor": "thermal_headroom"
  },
  "thermal_coupling": {
    "cpu_temp_c": 81.1,
    "gpu_temp_c": 41.0,
    "fan_speed_pct": null,
    "coupling_active": true,
    "thermal_headroom_min_c": 3.9
  }
}
```

#### `GET /broker/correlation/contentions`

The last 50 times when the machine was busy while an answer was slow. `kind` is
`nvme_burst`, `mem_pressure`, `cpu_contention` or `combined`, and `attribution` says it in
words. The list is empty until that has happened.

```bash
curl http://localhost:11434/broker/correlation/contentions
```

**Response:**
```json
{"contentions": [], "count": 0}
```

#### `GET /broker/snapshot`

One reading of everything, taken every two seconds
(`observability.snapshot_interval_s`). The dashboard reads it.

```bash
curl http://localhost:11434/broker/snapshot
```

**Response**, with the parts left empty here:
```json
{
  "snapshot_ts": 1798087436.54,
  "broker": {},
  "gpu": {},
  "gpu_extended": {},
  "contention": {},
  "process": {},
  "inference": {},
  "correlation": {}
}
```

| Part | The same as |
|---|---|
| `broker` | A short [`/broker/status`](#get-brokerstatus). Fields it leaves out are `null`, among them `gpu_state` and the brakes. The card is under `gpu` |
| `gpu` | `gpu` on `/broker/status` |
| `gpu_extended` | [`/broker/gpu/extended`](#get-brokergpuextended) |
| `contention` | [`/broker/contention`](#get-brokercontention) |
| `process` | [`/broker/processes`](#get-brokerprocesses) |
| `inference` | Typical speeds of the latest answers, such as `decode_tps_p50` |
| `correlation` | [Risk](#get-brokercorrelationrisk) and [contentions](#get-brokercorrelationcontentions), and the latest events behind them |

`?history=30` gives the last 30 of these, newest first, as
`{"snapshots": [...], "count": 30}`. The broker keeps 180. `?include_ring=true` adds every
event it still remembers.

#### `GET /broker/snapshot/stream`

The same data as server-sent events: one `data:` line when a new snapshot is there, and a
comment (`: heartbeat`) in between. A ninth reader at the same time gets a 503. With
`observability.snapshot_stream_enabled: false` the answer is a 501.

```bash
curl -N http://localhost:11434/broker/snapshot/stream
```

### Model Management

#### `POST /broker/preload`

Pre-load a model into VRAM. Checks VRAM budget before loading.

The load uses the context size a request through the proxy gets (the model's
`default_num_ctx` in the registry, else `request_overrides.default_num_ctx`),
so the first real request does not reload the model. It sets no `keep_alive`,
so Ollama's own default applies (`OLLAMA_KEEP_ALIVE`, 5 minutes unless set):
a preloaded model unloads like any other once it goes idle. If the model is loaded
already, the answer is the same `200` and its idle time starts again, so a call every
few minutes keeps a model warm. In two cases the answer is the same, but the idle time
runs on:

- **A model that is loaded with another context size.** BASTION leaves it alone, because
  Ollama would load it anew. With no default size set (`default_num_ctx: null`), a model
  keeps the size it has and stays warm, as long as Ollama reports that size.
- **An embedding model.** Ollama refuses the request that would start its idle time again.

A preload waits while another model is being loaded, and for the answer that load was
for. It also lifts the hold of an earlier `POST /broker/unload`. If you set
`OLLAMA_KEEP_ALIVE` longer than the pin-detection window
(`scheduler.pin_detection.expires_horizon_seconds`, one hour by default), the scheduler treats every
load, preloads included, as a pin it will not evict. A request for a model that does
not fit beside a pinned one gets a 503 at once, with `reason_code: "swap_brake_shed"`,
the name of the pinned model and a `Retry-After`. See
[Troubleshooting](troubleshooting.md#a-model-is-refused-because-another-one-is-kept-loaded).

**Response (503 -- the card can't take it now):** `reason_code` is `gpu_unsafe` while
the card is over its heat or power limit, with a `Retry-After`, and `gpu_unreadable`
while it can't be read. A model that does not fit is a 409 with `vram_no_fit`.
`swap_brake_stall` means that the pause since the last model load is not over or that
the swap brake holds; the `Retry-After` says for how long. `swap_brake_shed` carries one
too: the models in use need more memory together than the card has.

**Response (502 -- Ollama refused the load):** the error carries Ollama's own
message and `reason_code: "ollama_refused_load"`; nothing stays booked. If Ollama
can't be reached, the `reason_code` is `ollama_unreachable`.

**Response (504 -- the load took too long):** `reason_code` is `load_timeout`. The
limit is `proxy.inference_timeout_seconds`, 300 seconds by default. Other models can't
be loaded while a preload runs, so a slow one holds up requests that need another model.

```bash
curl -X POST http://localhost:11434/broker/preload \
  -H "Content-Type: application/json" \
  -d '{"model": "mymodel:14b"}'
```

**Response (success):**
```json
{"status": "loaded", "model": "mymodel:14b"}
```

**Response (409 -- VRAM budget exceeded):**
```json
{"error": "Would exceed VRAM budget: 20.0GB loaded + 9.8GB requested = 29.8GB > 24.0GB limit", "reason_code": "vram_no_fit"}
```

**Without an answer from Ollama nothing is loaded:** the broker asks Ollama's `/api/ps` what the card holds already. When no answer comes, the preload is refused with a 502 and `ollama_unreachable`, because a load on top of an unknown state could go over the VRAM budget. Start or restart Ollama, then try again.

#### `POST /broker/unload`

Force-unload a model from VRAM. Sends `keep_alive: 0` to Ollama and polls until the model is confirmed removed.

BASTION then holds the model off the card for two minutes
(`scheduler.swap_brake.infeasible_window_seconds`). Otherwise the next request of the
program that kept it loaded would load it again at once. New requests for it get a
503 with `reason_code: "swap_brake_shed"`, a `Retry-After` and the reason, for example
`model 'mymodel:14b' was unloaded by an operator, held for 111 s`. Requests that
came while it was being unloaded get the same answer, and so does an agent's task. The
hold also ends when any other model is loaded or unloaded, and `POST /broker/preload`
lifts it. Unloading a model that is not loaded answers 200 and holds nothing.

A model with a running answer or an active lease is not unloaded: the answer is a 409.

```bash
curl -X POST http://localhost:11434/broker/unload \
  -H "Content-Type: application/json" \
  -d '{"model": "mymodel:14b"}'
```

**Response:**
```json
{"status": "unloaded", "model": "mymodel:14b"}
```

### Scheduler Control

The four routes in this section can stop the broker or switch off a protection.
When the management gate is on, each needs the management token in the
`X-Bastion-Management-Token` header from every caller, loopback included:

```bash
printf 'X-Bastion-Management-Token: %s\n' "$(sudo cat /etc/bastion/management-token)" |
  curl -H @- -X POST http://localhost:11434/broker/drain
```

The header goes in through a pipe on purpose. On curl's command line, every
process on the machine could read the token.

Without it the answer is `401`; with a wrong one, `403`; and `503` when the
configured hash is unusable. A call with the right token is never rate limited; one
without it counts like any other. The dashboard's `[d]` and `[s]` keys ask for the
token. With the gate off (the default) no token is needed. `/broker/status`
lists these routes under `management_gate.control_paths`. See
[Security, step 7](security.md#7-gate-model-management-and-the-safety-controls).

#### `POST /broker/drain`

Enter drain mode: finish processing the current queue but reject new requests. The drain is held as the operator's: the watchdog recovering from a fault does not lift it, only `/broker/resume` does.

```bash
curl -X POST http://localhost:11434/broker/drain
```

**Response:**
```json
{"status": "draining", "queue_depth": 5}
```

#### `POST /broker/resume`

Exit drain mode and resume normal scheduling. This lifts every drain, including one the watchdog started for a fault that is still present. That counts as an override of the faults present at that moment only. The watchdog drains again when a new fault appears (a GPU hang during an Ollama outage, or a driver mismatch becoming a hang), or when a fault comes back after a recovery. For a GPU fault the first good reading counts as the recovery, whoever took it. Hangs and failed `nvidia-smi` runs count as one GPU fault, so a card that flips between them does not undo the override.

```bash
curl -X POST http://localhost:11434/broker/resume
```

**Response:**
```json
{"status": "running"}
```

A resume also lifts the pause BASTION puts on new work while the GPU can't be read, at once, until a good reading arrives. The swap brake then refills at half speed.

When the resume overrode a live watchdog fault, the response says so:

```json
{"status": "running", "warning": "resumed during a watchdog fault: NVIDIA driver updated without reboot; reboot to restore GPU monitoring"}
```

#### `POST /broker/control/restart`

Gracefully restart the broker process (ADR-006). The broker answers
`202`, emits a `control_restart` audit record, lets running answers finish,
and re-execs itself in place. Replaces any need for a sudo/systemctl grant.

The port closes at once and opens again when the new process is up. In between,
new connections are refused. That takes a second or two when nothing runs, and
otherwise as long as the longest running answer, preload or download, up to
`proxy.inference_timeout_seconds`; what is not done by then is cut off with an
error. Requests that still wait get a 503 with `reason_code: "draining"`, and the
event streams of `/broker/snapshot/stream` end.

An agent's task that runs gets the same time if its answer can still be read: through an
event stream that is open, or after the restart when `persistence.persist_tasks` keeps it.
Any other task ends at once. A batch begins no new prompt. What is cut off, a prompt or a
whole task, fails with `The broker restarted before this task was finished`.

```bash
curl -X POST http://localhost:11434/broker/control/restart
```

**Response (202):**
```json
{"status": "restarting", "detail": "graceful shutdown, then re-exec"}
```

Returns `503` when the broker was not launched via `bastion` /
`python -m bastion` (no restart handler is registered — e.g. embedded in
tests or a custom ASGI host).

#### `POST /broker/swap-brake`

Override the swap brake, the limit on how fast models may be swapped, for a
limited time. `release: true` switches the brake off; `release: false` engages
it. `ttl_s` is how long the override lasts, and a release is capped by
`scheduler.swap_brake.force_release_max_ttl_seconds`. The pause set by
`scheduler.cooldown_seconds` holds in either case.

```bash
curl -X POST http://localhost:11434/broker/swap-brake -d '{"release": false, "ttl_s": 60}'
```

**Response**, with the time that really applies and the state of the brake:
```json
{
  "status": "force_engage",
  "ttl_s": 60.0,
  "snapshot": {
    "state": "closed",
    "reason": "closed",
    "cooloff_remaining_s": 0.0,
    "windowed_rate_per_min": 1.0,
    "force_engage_active": true,
    "force_release_active": false,
    "force_release_remaining_s": 0.0
  }
}
```

`status` is `force_release` for the other way. `state` is the brake's own and does not
change with the override. A `ttl_s` of 0 ends an override. One that is no number, or below
0, gets a 400. While auth is off, only a program on this machine may release the brake;
any other gets a 403 with `force_release_forbidden`.

### Watchdog

#### `GET /broker/watchdog`

Process monitor status: Ollama health and GPU responsiveness. The watchdog periodically pings Ollama and runs `nvidia-smi` to detect GPU lockups. When consecutive failures exceed the threshold, the scheduler is automatically paused.

```bash
curl http://localhost:11434/broker/watchdog
```

**Response:**
```json
{
  "ollama_state": "healthy",
  "gpu_state": "responsive",
  "ollama_latency_ms": 12.3,
  "gpu_query_latency_ms": 45.6,
  "last_check": 1709740800.0,
  "consecutive_ollama_failures": 0,
  "consecutive_gpu_timeouts": 0,
  "consecutive_gpu_failures": 0,
  "gpu_error": null,
  "scheduler_paused": false,
  "unhealthy_reason": null,
  "operator_override": false
}
```

**States:**

| Field | Values | Description |
|-------|--------|-------------|
| `ollama_state` | `healthy`, `unhealthy`, `unknown` | Ollama HTTP ping result |
| `gpu_state` | `responsive`, `timeout`, `driver_mismatch`, `failed`, `unavailable` | nvidia-smi query result: `timeout` means it hung (possible lockup); `driver_mismatch` means the NVIDIA driver was updated without a reboot; `failed` means it exited with another error, printed an error text instead of a reading, or is no longer installed |
| `gpu_error` | string or `null` | The first line nvidia-smi printed when it failed |
| `scheduler_paused` | `true`, `false` | Whether the watchdog has paused scheduling |
| `unhealthy_reason` | string or `null` | Why the watchdog paused scheduling |
| `operator_override` | `true`, `false` | An operator resumed scheduling during the current fault (see `/broker/resume`) |

When `consecutive_ollama_failures` reaches the failure threshold (default 3), or GPU timeouts plus failed runs together reach it, the watchdog drains the scheduler with `unhealthy_reason` as the drain reason. A driver mismatch drains too, because a new model load may not reach the GPU until you reboot, but it is reported as such, not as a lockup. When both recover, scheduling resumes.

### Health Probes (Kubernetes-compatible)

#### `GET /broker/livez`

Liveness probe. Returns `200 ok` if the process is alive.

```bash
curl http://localhost:11434/broker/livez
```

With `auth.enabled: true` both probes need the key, like the rest of `/broker`. A probe
from Kubernetes comes from outside the container, so without the key it gets a 401, and
Kubernetes would restart the container again and again. Send the key with it:

```yaml
livenessProbe:
  httpGet:
    path: /broker/livez
    port: 11434
    httpHeaders:
      - name: Authorization
        value: Bearer <the key>
```

#### `GET /broker/readyz`

Readiness probe. Returns `200 ok` if the scheduler is running and not draining, the proxy is initialized, the circuit breaker is not open, Ollama accepts connections, and the GPU can be read (or this host has none to read). Returns `503` with a reason otherwise, for example `not ready: draining (NVIDIA driver updated without reboot; reboot to restore GPU monitoring)`.

Treat the ready answer as a stable contract: `200` with the body exactly `ok`. Pre-flight checks in client tooling compare against that body, so a change to it breaks them.

```bash
curl http://localhost:11434/broker/readyz
```

### Intents: one priority for a group of requests

An intent gives its priority to every request that names it. That is all it does: BASTION
loads and reserves nothing for it, and the list of models does not change the order of the
work.

1. Declare the intent, and keep the `intent_id` from the answer.
2. Send the header `X-Broker-Intent: <intent_id>` with each request of the group. A request
   without the header gets nothing from the intent. `X-Broker-Priority` wins over it.

If a priority is all you want, `X-Broker-Priority` alone gives it, without a declaration.

#### `POST /broker/intent`

Send a list of models, or the name of a profile. The list works without any configuration.
Its priority is `agent`, which requests have anyway, so a list only shows others what you
are about to do.

```bash
curl -X POST http://localhost:11434/broker/intent \
  -H "Content-Type: application/json" \
  -d '{
    "model_sequence": ["llama3.1:8b", "nomic-embed-text"],
    "client_id": "my-agent",
    "estimated_requests": 10
  }'
```

A profile brings a priority of its own. It stands in the config, under
[`session_profiles`](configuration.md#session_profiles). A name that is not there gets a
404 with the names that are.

```bash
curl -X POST http://localhost:11434/broker/intent \
  -H "Content-Type: application/json" \
  -d '{
    "profile": "nightly_summary",
    "client_id": "my-pipeline",
    "estimated_requests": 20
  }'
```

`client_id` and `estimated_requests` are only recorded.

**Response:**
```json
{
  "intent_id": "a1b2c3d4e5f6",
  "resolved_priority": "background",
  "model_sequence": ["llama3.1:8b", "nomic-embed-text"],
  "estimated_requests": 20,
  "status": "registered"
}
```

Then name the intent in each request:

```bash
curl http://localhost:11434/api/generate \
  -H "X-Broker-Intent: a1b2c3d4e5f6" \
  -d '{"model": "llama3.1:8b", "prompt": "Hello"}'
```

#### `GET /broker/intents`

List all active intent declarations.

```bash
curl http://localhost:11434/broker/intents
```

**Response:**
```json
{
  "intents": {
    "a1b2c3d4e5f6": {
      "intent_id": "a1b2c3d4e5f6",
      "profile": "nightly_summary",
      "client_id": "my-pipeline",
      "estimated_requests": 20
    }
  },
  "total": 1
}
```

#### `POST /broker/intent/{intent_id}/complete`

Mark an intent as completed and remove it from the active set.

```bash
curl -X POST http://localhost:11434/broker/intent/a1b2c3d4e5f6/complete
```

**Response:**
```json
{"status": "completed", "intent_id": "a1b2c3d4e5f6"}
```

#### `DELETE /broker/intent/{intent_id}`

Cancel/delete an active intent.

An intent that is neither completed nor deleted ends by itself one hour after a
request last named it.

```bash
curl -X DELETE http://localhost:11434/broker/intent/a1b2c3d4e5f6
```

**Response:**
```json
{"status": "deleted", "intent_id": "a1b2c3d4e5f6"}
```

---

## A2A Routes (`/a2a/*`)

**This is not an A2A server.** These routes borrow ideas from the Agent2Agent protocol
(A2A): a card that says what is on offer, tasks with states, artifacts, and an event
stream. The messages are BASTION's own. A standard A2A client can't use them: it sends a
JSON-RPC call such as `message/send` to the address in the card, and gets a 405. Write
your program against this page instead.

The routes are off until you set `a2a.enabled: true`, and answer 501 until then.

**Authentication:** Send `Authorization: Bearer <a2a_token>` header. When `a2a.tokens` is empty in config, the rules are those of `/broker`: with `auth.enabled: true` the broker's own key is needed, except by programs on the same machine, and with auth off nothing is.

### Agent Card Discovery

#### `GET /.well-known/agent-card.json`

**No authentication required.** Tier 1 public agent card with generic info only. No model names, VRAM data, queue depth, or GPU info exposed.

```bash
curl http://localhost:11434/.well-known/agent-card.json
```

**Response:**
```json
{
  "name": "BASTION GPU Inference Broker",
  "description": "GPU inference broker with scheduling, batching, and model management",
  "url": "http://localhost:11434",
  "version": "0.7.0",
  "serviceEndpoint": "http://localhost:11434/a2a",
  "protocolVersion": "0.1",
  "capabilities": {"streaming": true, "pushNotifications": false},
  "skills": [
    {"id": "infer", "name": "Single Prompt Inference"},
    {"id": "batch_infer", "name": "Batch Inference"},
    {"id": "preload", "name": "Preload Model"},
    {"id": "status", "name": "Broker Status"}
  ],
  "securitySchemes": {
    "BearerToken": {
      "type": "http",
      "scheme": "bearer",
      "description": "A2A bearer token for task and extended card endpoints"
    }
  },
  "security": [{"BearerToken": []}]
}
```

While the routes are off, the card is still there. It then has no `url`, and its `skills`
are the two words `text-generation` and `embeddings`.

#### `GET /a2a/extended-card`

Tier 2 extended card. Requires A2A auth. Returns supported models, skill schemas, and availability status.

```bash
curl -H "Authorization: Bearer <token>" \
  http://localhost:11434/a2a/extended-card
```

**Response:** the public card, and this. Each entry in `skills` also gets a `description`,
an `inputSchema` and an `outputSchema`.
```json
{
  "availability": "available",
  "capabilities": {"streaming": true, "pushNotifications": false, "batch": true, "reservations": true},
  "supported_models": [
    {"name": "mymodel:8b", "vram_gb": 6.0, "default_num_ctx": 4096, "tags": ["chat"]}
  ]
}
```

### Task Management

#### `POST /a2a/tasks`

Create a new A2A task. Skill handlers run asynchronously.

```bash
curl -X POST http://localhost:11434/a2a/tasks \
  -H "Content-Type: application/json" \
  -d '{
    "skill_id": "infer",
    "params": {
      "model": "mymodel:8b",
      "prompt": "What is the speed of light?",
      "stream": false
    }
  }'
```

**Response (201 Created):**
```json
{
  "id": "a1b2c3d4e5f6",
  "contextId": "f6e5d4c3b2a1",
  "status": {"state": "submitted", "message": null},
  "artifacts": [],
  "created_at": 1709740800.0,
  "updated_at": 1709740800.0
}
```

**Available skill_id values:**

| skill_id | Required params | Optional params |
|----------|----------------|-----------------|
| `infer` | `model`, `prompt` | `system_prompt`, `options`, `stream` |
| `batch_infer` | `model`, `prompts` | `system_prompt`, `options` |
| `preload` | `model` | `num_requests`, `timeout_seconds` |
| `status` | (none) | (none) |

A 201 does not yet mean that the task will run. Check that the answer has an `id`, and
then look at `status.state`:

| What went wrong | What comes back with the 201 |
|---|---|
| No `skill_id`, or one that is not in the table above | A task that is `failed` from the start. `status.message` says why |
| Ollama can't be reached | An `error` instead of a task, as shown under [Error Responses](#error-responses) |
| The broker keeps `maxsize` tasks already ([`/a2a/stats`](#get-a2astats)) | `error` and `retry_after` instead of a task |

`preload` loads the model through the scheduler, at the same `num_ctx` the
proxy sends, and asks Ollama to keep it loaded for `timeout_seconds` (default
`a2a.reservation_timeout_seconds`), the lease's lifetime. A `timeout_seconds`
that is not a positive number, or is above `a2a.reservation_max_timeout_seconds`,
fails the task, and so does a model that is neither in the config nor installed.

`batch_infer` keeps its place on the card from the first prompt to the last. When its first
prompt had to load the model, all other requests wait until the batch is over. Between
two prompts it takes the rests a single request would have to wait for: the strain
governor's, `scheduler.min_inference_gap_seconds`, and a card over its limits. If it
has to rest longer than `proxy.queue_timeout_seconds`, the prompts that are left fail
with the reason.

`batch_infer` waits in line once, for its first prompt. The others go straight to
Ollama while the model stays loaded. One that would have to load it again waits in line
like the first. If Ollama answers a prompt with a 400 or a 404 and the model is not
loaded, the batch ends there, and the prompts after it get the same error unsent.

A task whose queued request the scheduler refuses (swept as stale, or a model
larger than the whole VRAM budget) fails with the reason, and nothing is sent
to Ollama.

A `batch_infer` task ends as `completed` also when some or all of its prompts failed.
Each entry in `results` has its own `status`, with the answer or the `error`, so a batch
that loses Ollama half-way keeps the answers it had.

#### `GET /a2a/tasks/{task_id}`

Get task status, artifacts, and results.

```bash
curl http://localhost:11434/a2a/tasks/a1b2c3d4e5f6
```

**Response:**
```json
{
  "id": "a1b2c3d4e5f6",
  "status": {"state": "completed", "message": null},
  "artifacts": [
    {
      "artifact_id": "result",
      "parts": [{"kind": "text", "text": "The speed of light is approximately 299,792,458 m/s."}],
      "metadata": {"model": "mymodel:8b", "eval_count": 42, "total_duration": 900000000}
    }
  ],
  "result_summary": "The speed of light is approximately 299,792,458 m/s."
}
```

**Task states:** `submitted` -> `working` -> `completed` | `failed` | `canceled`

While a task waits or runs, the answer has the fields that `POST /a2a/tasks` gave. When it
is over, the broker keeps only the result: `contextId`, `created_at` and `updated_at` are
gone, and `result_summary` holds the first 500 characters of the answer. A failed task has
the reason in `status.message`. After an hour (`a2a.task_ttl_seconds`) the task is
forgotten, and its id gives a 404.

What the result looks like depends on the skill:

| Skill | `artifact_id` | Kind of part | What it holds |
|---|---|---|---|
| `infer` | `result` | `text` | The answer |
| `batch_infer` | `batch-result` | `data` | `results` with `index`, `status` and `response` or `error` for each prompt, then `total`, `succeeded`, `failed` |
| `preload` | `reservation` | `data` | `lease_id` and `fencing_token` for the [lease](#lease-management), `reservation_id`, `model`, `num_requests`, `remaining_requests`, `expires_at`, `idle_timeout` |
| `status` | `status` | `data` | `queue_depth`, `queue_by_model`, `loaded_models`, `vram_state`, `current_model` |

#### `GET /a2a/tasks/{task_id}/stream`

SSE (Server-Sent Events) stream for real-time task status and artifact updates. Supports streaming inference tokens.
For a task that has ended, also in an earlier run of the broker, it sends the final status and closes.

```bash
curl -N http://localhost:11434/a2a/tasks/a1b2c3d4e5f6/stream
```

**Events:**
```
data: {"statusUpdate": {"taskId": "a1b2c3d4e5f6", "status": {"state": "working"}}}

data: {"artifactUpdate": {"taskId": "a1b2c3d4e5f6", "artifact": {"parts": [{"kind": "text", "text": "The "}]}}}

data: {"statusUpdate": {"taskId": "a1b2c3d4e5f6", "status": {"state": "completed"}, "final": true}}
```

A task without `stream: true` sends its whole answer as one `artifactUpdate` before the
final status. Heartbeats are sent as SSE comments (`: heartbeat`) every 15 seconds. The
stream of a task that is over sends its final status and ends.

#### `DELETE /a2a/tasks/{task_id}`

Cancel a task and its work: a request that waits leaves the queue, and an answer that runs is broken off in Ollama. Only works on tasks in `submitted` or `working` state.

```bash
curl -X DELETE http://localhost:11434/a2a/tasks/a1b2c3d4e5f6
```

**Response:**
```json
{"status": "canceled", "task_id": "a1b2c3d4e5f6"}
```

A task that is already over gets a 409.

### Task Store Statistics

#### `GET /a2a/stats`

How many tasks the broker keeps in memory.

```bash
curl http://localhost:11434/a2a/stats
```

**Response:**
```json
{
  "active_count": 3,
  "completed_count": 12,
  "tombstone_count": 0,
  "subscriber_count": 1,
  "pressure_level": "normal",
  "maxsize": 10000
}
```

| Field | What it counts |
|---|---|
| `active_count` | Tasks that wait or run, and those that were `failed` from the start |
| `completed_count` | Tasks that are over, with their result |
| `tombstone_count` | Tasks that are forgotten, but whose id the broker still knows |
| `subscriber_count` | Tasks that someone follows as a stream |
| `pressure_level` | `normal`, or `pressure` from 80 % of `maxsize` active tasks on; results are then kept for five minutes only. `overloaded` at 100 %: new tasks are refused |

### Lease Management

Leases provide model reservation with hybrid eviction triggers (request count, TTL, idle timeout, fencing tokens). Leases are created automatically when using the `preload` A2A skill and can be managed via heartbeat and release endpoints.

A lease keeps its model on the card until it ends: when you give it back, when its
lifetime is over (`timeout_seconds` of the preload), or after 60 seconds without a sign
of life. A heartbeat is one, and so is a request that goes through the queue for the
model, whoever sends it. While such a request waits or runs, the 60 seconds do not
count, so a long answer costs no lease. If you need the model later than that, send a
heartbeat at least once a minute. A lease that has ended does not come back.

#### `POST /a2a/leases/{lease_id}/heartbeat`

Touch a lease to keep it alive and reset the idle timeout. Requires the correct fencing token for zombie prevention -- stale heartbeats from old clients are rejected with `409`.

**Request body:**
```json
{"fencing_token": 1}
```

```bash
curl -X POST http://localhost:11434/a2a/leases/abc123/heartbeat \
  -H "Content-Type: application/json" \
  -d '{"fencing_token": 1}'
```

**Response (200):**
```json
{
  "lease_id": "abc123",
  "remaining_requests": 45,
  "state": "active"
}
```

**Response (400 -- missing fencing token):**
```json
{"error": "Missing fencing_token"}
```

**Response (409 -- stale token, or a lease that is over):**
```json
{"error": "Stale fencing token: got 1, expected 2"}
```

A lease id that the broker doesn't know, or not any more, is a 409 with `Lease not found`.

Fencing tokens are monotonically increasing integers assigned at lease creation. Each lease has a unique token, and heartbeat requests must provide the exact matching token. This prevents zombie leases from stale clients that may still be sending heartbeats after a lease has been recreated.

#### `DELETE /a2a/leases/{lease_id}`

Explicitly release a model lease, and the reservation made with it. The model becomes eligible for eviction by the scheduler once all active leases are released.

```bash
curl -X DELETE http://localhost:11434/a2a/leases/abc123
```

**Response:**
```json
{"status": "released", "lease_id": "abc123"}
```

A lease that is already over gets a 404.

---

## Error Responses

The broker's own errors are JSON, with the reason in `error`. A refused key or token,
an unknown path (404), a method the route does not have (405) and a query value of the
wrong type have it in `detail`. Under `/v1`, see the
[error envelope](#openai-compatible-routes--v1) there.

| Status | Meaning |
|--------|---------|
| 400 | Invalid request: bad JSON, a body that is not an object, a field that is missing or has the wrong type, a model name, `skill_id` or `contextId` of more than 256 characters, a path that is not in plain form |
| 401 | Authentication required or invalid token |
| 403 | Wrong management token, a refused `/v1` route, a page from another site, or a force-release of the swap brake from another machine without auth |
| 404 | Resource not found (task, profile, lease), or a model that is not installed |
| 409 | Conflict (VRAM budget exceeded, model in use, stale fencing token) |
| 413 | Request body too large (exceeds `proxy.max_request_body_bytes`), on `/api`, `/v1`, `/broker` and `/a2a` |
| 422 | A request marked `complex`, or a query value of the wrong type |
| 429 | Rate limit, too many wrong keys, or a pipeline that swaps models too often (`thrashing_detection.mode: strict`) |
| 500 | A fault in the broker, or an unload that failed |
| 501 | Feature not enabled (A2A disabled, metrics not installed) |
| 502 | Ollama can't be reached, or refused to load a model |
| 503 | Service unavailable (queue full, Ollama can't be reached, draining, not ready, or one of the reasons below) |
| 504 | Request timed out in scheduler queue, or Ollama sent nothing for `proxy.inference_timeout_seconds` |

Any other status, and any other body, is Ollama's own.

Some refusals also carry a `reason_code` (`code` in the envelope under `/v1`):

| `reason_code` | Status | Why |
|---------------|--------|-----|
| `draining` | 503 | The broker takes no new work. `reason` says why |
| `gpu_unreadable` | 503 | The card can't be read |
| `gpu_unsafe` | 503 | The card is too hot or draws too much power |
| `strain_cooldown_shed` | 503 | The card takes a longer rest after steady work. Off unless you turn it on ([`scheduler.strain_governor`](configuration.md#schedulerstrain_governor)) |
| `swap_brake_stall` | 503 | A preload too soon after another load |
| `swap_brake_shed` | 503 | The models in use need more memory together than the card has, so this one would only be swapped in and out |
| `vram_budget_exceeded` | 503 | The model is larger than the whole memory budget. Trying again does not help |
| `vram_no_fit` | 409 | A preload that does not fit now |
| `ollama_refused_load` | 502 | Ollama refused a preload |
| `ollama_unreachable` | 503 or 502 | Ollama does not answer. A queued request gets the 503, with a `Retry-After`, and any other the 502 |
| `inference_timeout` | 504 | Ollama sent nothing for `proxy.inference_timeout_seconds` |
| `load_timeout` | 504 | A preload took longer than that |
| `internal_error` | 500 | A fault in the broker |
| `stopped` | 503 | The broker ended this work itself, most often because it was stopped or restarted. The text says why. No `Retry-After` |
| `scheduler_unavailable` | 503 | A preload before the broker is ready |
| `force_release_forbidden` | 403 | See 403 above |
| `unscheduled_route` | 403 | A `/v1` route this broker refuses (`proxy.openai_unscheduled`) |
| `model_management` | 403 | Loading or deleting a model through `/v1/models` |

`gpu_unsafe`, `strain_cooldown_shed`, `swap_brake_stall`, `swap_brake_shed` and the 503
with `ollama_unreachable` come with a `Retry-After` header.

Error for an A2A task sent while Ollama can't be reached. It comes with a 201. The `status`
skill still works then, because it asks the broker alone:
```json
{
  "jsonrpc": "2.0",
  "error": {
    "code": -32050,
    "message": "Backend resource unavailable",
    "data": {
      "reason": "Ollama backend unavailable: BASTION can't reach it. Start Ollama at http://127.0.0.1:11435, then try again",
      "retryAfter": 5
    }
  }
}
```
