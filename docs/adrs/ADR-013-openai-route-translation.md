# ADR-013: Translate the OpenAI routes into native calls so the scheduler governs them

**Status:** Accepted
**Date:** 2026-11-17, updated 2026-12-24
**Deciders:** BASTION maintainer
**Related:** ADR-012 (strain governor), the swap-velocity brake, the unified VRAM budget

## The short version

BASTION used to forward Ollama's OpenAI-compatible routes (`/v1/*`) untouched.
They skipped the queue, the VRAM ledger and the swap brake, and never got
`use_mmap: false` or the configured `num_ctx`. BASTION now rewrites
`/v1/chat/completions`, `/v1/completions` and `/v1/embeddings` as their native
twins, schedules them like any `/api` request, and rewrites the answer back into
the OpenAI shape.

Bad news first. **BASTION now owns a slice of the OpenAI surface:** the answer
shape, tool calls and server-sent events. A field it cannot express natively is
refused with a 400 rather than dropped. Other `/v1` paths that load models
(`/v1/messages`, `/v1/responses`) are still forwarded unscheduled, and their
answers, streams included, are passed on as Ollama sends them. The requests are
counted, logged, and reported on `/broker/status`, and an operator can refuse
them instead.

## Words first

| Term | Plain meaning |
|---|---|
| Native API | Ollama's `/api/chat`, `/api/generate` and `/api/embed`; the only routes that accept an `options` object |
| OpenAI routes | Ollama's OpenAI-compatible `/v1/*` routes |
| Translation | Rewriting an OpenAI request as a native one, and the native answer back into the OpenAI shape |
| Hidden reload | Ollama reloading a model that is already loaded because a request's runner options differ, which the scheduler does not see as a swap |

## Context

**A `/v1` request was a side door around every gate.** One `/v1` call for a
long-context model tag loaded its full built-in context, with no VRAM booking to
cover it.

Scheduling those requests untouched would not have closed the door. Ollama's
OpenAI layer has no field for `num_ctx` or `use_mmap`. Ollama reloads a loaded
model when a request's context size differs from the loaded copy's, and also
when its memory-map option does. So a `/v1` request for a model that
`/api` had loaded would trigger a hidden reload at the Modelfile context, outside
the booking.

Streaming over `/v1` was also broken: passthrough buffered the reply and wrapped
the event stream in a JSON object.

## Decision

**Translate the three inference routes and run them through the existing
scheduled path.** The translation lives in `bastion/openai_compat.py`, as pure
functions plus one stream translator. The proxy rejoins its `/api` path at the
point where the body is parsed, so model routing, thrashing checks, option
injection, the strain and latch sheds, the queue grant and the circuit breaker
all apply unchanged.

| Client path | Native twin | Stream default |
|---|---|---|
| `/v1/chat/completions` | `/api/chat` | off (OpenAI's default) |
| `/v1/completions` | `/api/generate` | off |
| `/v1/embeddings` | `/api/embed` | never streams |
| `GET /v1/models`, `GET /v1/models/{id}` | unchanged, passthrough | — |

Rules the translation follows:

- **Fields map the way Ollama's own OpenAI layer maps them,** with one exception:
  absent sampling fields stay absent, so the model's defaults apply.
- **What an agent sends back is kept** (added 2026-12-24): the `reasoning` of an
  earlier turn goes on as `thinking`, and a tool result keeps its name and call id.
- **What that layer drops is passed on where Ollama has a place for it** (added
  2026-12-23): `top_k`, `min_p`, `typical_p` (deprecated in Ollama), `repeat_penalty`,
  `repeat_last_n`, and the thinking switch in `chat_template_kwargs`. Clients written
  for llama.cpp or vLLM send these. Anything else that is dropped is named in the
  log, once. A sampling field or a `max_tokens` that is not a number is a 400.
- **`/v1/models` can only be read** (added 2026-12-23). Ollama only lists models
  there, and llama-server manages them under `/models`, without the `/v1`. POST, PUT
  and DELETE get a 403.
- **A field whose silent drop would change the answer's shape is a 400:**
  `n` > 1, `best_of` > 1, `echo`, `logprobs`, more than one prompt, and
  token-array input.
- **The broker never fetches a URL for a client.** Images must arrive as base64
  `data:` URIs.
- **Texts are joined, and pictures keep their place** (added 2026-12-24). A native
  message holds its pictures apart from its text, so in "before: picture, after:
  picture" the model could not tell which is which. Each picture in a user's message
  therefore becomes a native message of its own, as in Ollama's layer. That layer gives
  every text a message too. The broker does not, because Ollama 0.33.3 then loses part
  of the request: its qwen3-coder renderer reads only the first system message, and a
  model with a prompt template loses the tool call of an assistant turn cut in two.
- **`keep_alive` is not forwarded.** Ollama accepts it on `/v1/chat/completions` since
  version 0.35, but `-1` would pin the model.
- **A non-standard `options` object is honoured.** It merges with the injected
  options and the client's value wins, as on `/api`. This is how a
  long-context client asks for a larger `num_ctx`.
- **Errors use OpenAI's envelope,** `{"error": {"message", "type", "param",
  "code"}}`, with BASTION's `reason_code` as `code`. Status codes and
  `Retry-After` are kept, so the OpenAI SDK's own retry honours them.
- **The stream translator holds at most one partial NDJSON line.** It never
  buffers a reply, and it hands each native line to the inference tap before
  translating it.

Two config keys under `proxy:`:

| Key | Default | Effect |
|---|---|---|
| `openai_translation` | `true` | `false` restores the old passthrough for every `/v1` route; `--validate` warns |
| `openai_unscheduled` | `passthrough` | `refuse` answers other `/v1` inference paths with a 403 naming the scheduled routes; a 403, because SDKs retry every 503 |

## Consequences

- **A `/v1` client now gets the configured `num_ctx`,** the same one `/api` clients
  get, instead of the size Ollama would choose. The default is 4096 tokens, and
  Ollama cuts a longer prompt without an error. A client that needs more sends
  `options.num_ctx`; an operator raises `default_num_ctx`.
- Sampling differs from Ollama's own layer when a request names no `temperature` or
  `top_p`: that layer sets each to 1.0 (seen in Ollama 0.33.3); BASTION leaves them
  to the model.
- `/broker/recent` and the audit trail record the client's `/v1` path; the
  scheduler and the VRAM ledger see the native one.
- `/broker/status` gains an `openai_routes` block, with a `warning` while any
  `/v1` traffic went around the scheduler.

## Alternatives considered

| Option | Why not |
|---|---|
| Schedule `/v1` untouched | Cannot inject `use_mmap` or `num_ctx`; the hidden reloads stay, and the booking is the wrong size |
| Refuse `/v1` inference | Closes the gap by breaking every OpenAI-SDK client |
| Refuse `/v1/messages` and `/v1/responses` by default | Breaks the coding agents that use them; offered as `openai_unscheduled: refuse` instead |
