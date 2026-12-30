# Configuration Reference

BASTION runs without a config file. The ten settings that people change come first. Below
them, every setting has a row, section by section.

## The ten settings people change

`bastion --init-config` writes a file with these ten.

| Setting | Default | What it does | Change it when |
|---------|---------|--------------|----------------|
| [`ollama.port`](#ollama) | `11435` | The port Ollama listens on. BASTION passes the requests on to it | Your Ollama listens on another port. If it runs on another machine, set `ollama.host` too |
| [`server.host`](#server) | `"127.0.0.1"` | The address BASTION listens on. The default lets in programs on this machine only | Other machines should use it. Write `"0.0.0.0"` and turn on `auth.enabled`; without a key BASTION refuses to start |
| [`server.port`](#server) | `11434` | The port BASTION listens on. It is Ollama's usual one, so that programs need no change | You try BASTION beside an Ollama that keeps 11434 |
| [`auth.enabled`](#auth) | `false` | Asks callers from other machines for a key. `bastion init` makes one | You change `server.host` |
| [`gpu.headroom_gb`](#gpu) | `6.0` | GB of the card's memory that models never get | The card has less than 24 GB. Try 4 with 16 GB, 3 with 12 GB and 2 with 8 GB. With 8 GB, set `gpu.hardware_margin_gb: 1` as well |
| [`gpu.non_ollama_reserve_gb`](#gpu) | `0.0` | GB that other programs hold on the card | A desktop, a game, or speech, picture or training software shares the card |
| [`gpu.max_temperature_c`](#gpu) | `83` | Above this temperature, in °C, no new work starts | You want to keep the card cooler: lower it |
| [`scheduler.swap_brake.min_spacing_seconds`](#schedulerswap_brake) | `8.0` | Least pause between two model loads, in seconds. It sets the wait for the first two or three loads. When more follow soon, `refill_per_minute` in the same section does: with its default, a swap that has to unload another model takes 24 seconds | Switching models takes too long: lower it. If only one of your models fits on the card at a time, or you switch all day, raise `refill_per_minute` too. No test has shown which values are safe |
| [`request_overrides.default_num_ctx`](#request_overrides) | `4096` | Context size, in tokens, for a request that names none. Ollama cuts a longer prompt without an error. A model listed under `models` uses the size in its own entry instead, or 4096 if the entry has none | You have long chats or long documents. For a listed model, change its entry. A larger context takes more memory |
| [`models`](#models) | `{}` | The memory each model needs. A model that is not listed is booked at an estimate from the size of its file | BASTION refuses a model that would fit, or one model needs a context size of its own. `bastion --detect-models` prints the section |

## Config File Location

BASTION searches for config in this order:

1. `--config` CLI flag (highest priority)
2. `$BASTION_CONFIG_DIR/broker.yaml`, when that variable is set
3. `config/broker.yaml` under the folder you start BASTION in
4. `broker.yaml` in that same folder
5. `/etc/bastion/broker.yaml` (Linux only). The Docker image keeps its config here.
6. `$XDG_CONFIG_HOME/bastion/broker.yaml`, when that variable is set (an empty
   variable counts as not set, here and in 2.)
7. `~/.config/bastion/broker.yaml`, whatever the two variables say. If BASTION
   may not read that folder, it logs a warning and starts on its defaults.

Generate a starter config: `bastion --init-config`. It writes to
`$BASTION_CONFIG_DIR`, else to `$XDG_CONFIG_HOME/bastion/`, else to
`~/.config/bastion/`.

A key BASTION does not know does nothing. The broker names such keys in its log
at startup, and `bastion --validate` lists them with a likely correction. Both also
name a key that older versions had and that has no effect.

`--init-config` makes the file readable for your account only (mode 0600), because
API keys can go in there. A config you write yourself needs `chmod 600` once it
holds a key.

A file it can't use stops the start: a value of the wrong kind, a line that is not
YAML, or the same key twice in one section. The message names the file and the
setting or line. A section with nothing in it, because every line is commented out,
keeps its defaults. If a section stands there twice and one of the two is empty, as in
`models: {}`, the other one counts, and the log names the line to delete. This holds
for sections only: an empty list such as `trusted_hosts: []` is a value of its own.

## Environment Variable Overrides

Environment variables override the config file, and also a [calibrated GPU
profile](operations.md#calibrated-gpu-profile). Useful for Docker/systemd.

| Variable | Config Path | Type | Example |
|----------|------------|------|---------|
| `BASTION_OLLAMA_HOST` | `ollama.host` | string | `"192.168.1.10"` |
| `BASTION_OLLAMA_PORT` | `ollama.port` | int | `11435` |
| `BASTION_PORT` | `server.port` | int | `11434` |
| `BASTION_ADMIN_PORT` | `server.admin_port` | int | `9999` |
| `BASTION_GPU_TOTAL_VRAM_GB` | `gpu.total_vram_gb` | float | `24.0` |
| `BASTION_GPU_MAX_TEMP_C` | `gpu.max_temperature_c` | int | `83` |
| `BASTION_GPU_MAX_POWER_W` | `gpu.max_power_watts` | float | `300` |
| `BASTION_AUTH_ENABLED` | `auth.enabled` | bool | `true` |
| `BASTION_API_KEYS` | `auth.api_keys` | csv | `"key1,key2"` |
| `BASTION_MANAGEMENT_TOKEN_SHA256` | `auth.management_token_sha256` | string | the hash, 64 hex digits |
| `BASTION_AUDIT_TIER` | `audit.tier` | int | `2` |
| `BASTION_PERSISTENCE_ENABLED` | `persistence.enabled` | bool | `true` |
| `BASTION_PERSISTENCE_DB_PATH` | `persistence.database_path` | string | `"/data/bastion.db"` |

`http_proxy`, `all_proxy` and the other proxy variables have no effect on BASTION.
It always connects to Ollama directly, and so do its dashboard and tools when they
connect to the broker.

## Configuration Sections

Every setting that does something has a row here. `headroom_gb` in the section `gpu` is
`gpu.headroom_gb`, and in the file it stands under `gpu:`.

- **Units.** The end of a name gives the unit: `_seconds` or `_s`, `_gb` (1 GB is 1024 MB,
  as `nvidia-smi` counts), `_bytes`, `_c` for °C, `_watts`, `_pct` for per cent. For other
  numbers the text names it.
- **When to change one.** The text says so where there is a reason. Leave the others alone
  unless you are looking into a problem.

### ollama

Where Ollama is, and how long BASTION waits for its short answers.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `host` | string | `"127.0.0.1"` | Where Ollama runs. Change it when Ollama is in a container or on another machine. BASTION watches the card of its own machine all the same |
| `port` | int | `11435` | The port Ollama listens on. Its usual one, 11434, is BASTION's |
| `api_timeout_seconds` | float | `5.0` | How long Ollama may take to say which models are loaded, and to answer the check that it is alive. Raise it if a busy machine makes Ollama answer later |
| `unload_timeout_seconds` | float | `10.0` | How long BASTION waits until Ollama has let go of a model. After that the model counts as still loaded. Raise it if the log often says that a model is still in `/api/ps` |

### server

BASTION server settings.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `host` | string | `"127.0.0.1"` | Bind address. Loopback-only by default (ADR-006); a non-loopback bind refuses to start unless `auth.enabled: true`. An empty value means every interface. `--host` wins over it, and `--port` over `port`. |
| `port` | int | `11434` | Listen port (standard Ollama port) |
| `admin_port` | int | `0` | Admin+A2A port. `0` = disabled (single-port mode). Set to a different port to enable two-port mode. `/broker` and `/a2a` then exist only on that port; see [Operations](operations.md#start) for what that changes. |
| `public_url` | string | `null` | Full external URL for A2A agent card advertisement. Use when BASTION runs behind a reverse proxy or on a specific IP and you want third-party agents to discover the correct endpoint. Defaults to `http://localhost:<port>` when unset. |
| `trusted_hosts` | list[str] | `[]` | Extra hostnames accepted by the DNS-rebinding guard. Loopback names, the bind host, and the `public_url` host are always accepted; on loopback binds any other `Host` header is rejected with 400. On other binds the list, once it has an entry, does the same, so add the LAN address that clients use. |
| `allowed_origins` | list[str] | `[]` | Web pages and browser extensions that may use `/api` and `/v1`, on top of the ones Ollama lets in by default. Written like `OLLAMA_ORIGINS`: `"https://chat.example"`, with `*` for any part, or `"*"` for every page. See [Security](security.md#web-pages-and-browser-front-ends). |

### gpu

GPU safety thresholds. Set `total_vram_gb` to `0` to auto-detect from nvidia-smi.
When the card can't be read at start-up, 8 GB and 300 W stand in until the first
good reading. On a host without `nvidia-smi` they stay.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `index` | int | `0` | Which NVIDIA card to watch, by the number `nvidia-smi` gives it. See [Several cards](#several-cards). |
| `total_vram_gb` | float | `0.0` | Total GPU VRAM. `0` = auto-detect. A card that does not report its size counts as 8 GB until you set this. |
| `headroom_gb` | float | `6.0` | Safety cushion kept free on the card (CUDA overhead, KV-cache growth) |
| `hardware_margin_gb` | float | `2.0` | A model is loaded only when `nvidia-smi` shows its size and this much more as free. It is also the least that the budget keeps free, however low `headroom_gb` is. Lower it to 1 on an 8 GB card |
| `max_temperature_c` | int | `83` | Above this temperature queued work waits, and a request that skips the queue gets a 503 |
| `max_power_watts` | float | `300.0` | The same for the power the card draws. Detected from the card when unset. Lower it to hold new work back earlier |
| `default_vram_estimate_gb` | float | `10.0` | What a model that is not listed under `models` is booked at when Ollama does not give the size of its file, or when `estimate_from_disk_size` is off. A listed model with a similar name goes first |
| `estimate_from_disk_size` | bool | `true` | Book such a model at the size of its file times `disk_size_vram_factor`. If the estimate is wrong for one model, list that model instead of turning this off |
| `disk_size_vram_factor` | float | `1.25` | That factor. The part above 1 stands for the context and working memory. Raise it if unlisted models often turn out larger than booked |
| `nvidia_smi_timeout_seconds` | int | `5` | Time limit for one GPU reading, shared by the scheduler and the watchdog. A card that does not answer in time counts as unreadable. Raise it if `nvidia-smi` is slow on your machine |
| `hardware_gate_fail_mode` | `closed_on_swap` \| `open` | `closed_on_swap` | What to do when the card can't be read. `closed_on_swap` refuses model loads at once and pauses all new work after a second failed reading ([ADR-014](adrs/ADR-014-unreadable-gpu-is-unknown.md)). `open` holds nothing back; the state is still reported as `unknown` |
| `hardware_gate_miss_degrade_after` | int | `3` | On a host that gives no free-VRAM figure, let a model swap through after this many tries and leave the guard to the swap brake |
| `non_ollama_reserve_gb` | float | `0.0` | VRAM held by non-Ollama GPU processes |
| `vram_drift_warn_pct` | float | `15.0` | Report a model when Ollama's figure for it differs from what is booked by this much |
| `vram_drift_warn_min_gb` | float | `1.0` | ...and by at least this many GB (both thresholds must trip) |

<a id="several-cards"></a>
### Several cards

BASTION watches one card. Its size is the budget, and its heat and
power are the limits. Nothing covers the others. With more than one NVIDIA card the log
says at the start which one is watched, and so does `bastion --validate`. If that is not
the card Ollama works on:

1. Run `nvidia-smi -L`. It lists each card with its number and its UUID.
2. Set `gpu.index` to the number of the card for the models, and restart BASTION.
3. Keep Ollama on that card: set `CUDA_VISIBLE_DEVICES=GPU-…` with its UUID in Ollama's
   environment, and restart Ollama. Use the UUID, because Ollama may count the cards in
   another order.

The numbers can change when you add or move a card.

**One budget for every gate.** BASTION computes a single figure and uses it
everywhere: the reservation ledger that decides each load, eviction,
admission, the pinned-model check, the usage alert, and `/broker/status`.

```
max_vram_gb = total_vram_gb - max(headroom_gb, hardware_margin_gb) - non_ollama_reserve_gb
```

On a 32 GB card with 3.5 GB headroom and a 3.5 GB desktop reserve, that is
25 GB for Ollama models. A model larger than the whole budget is refused
outright; the broker does not evict anything for it.

**`non_ollama_reserve_gb`** covers VRAM that Ollama's `/api/ps` cannot see: the
desktop compositor, and any other CUDA workload sharing the card (local speech,
vision, or training jobs). Without a reserve the budget counts those bytes as
free. The dashboard's VRAM Ledger panel reports the live figure on its
`Δ outside` row — size the reserve from that.

**Declared vs reported.** `models[].vram_gb` is what a model is booked at before
it loads. Once it is loaded, Ollama reports a `size_vram` for it, and the
dashboard's **Declared** column shows both figures side by side.

- Ollama reports more: the ledger books that, and a warning asks you to raise the
  config entry. Decisions taken before the model loads still use the declared number.
- Ollama reports less: the booking stays at the declared size. `size_vram` is added
  up from log lines. It leaves parts out, and with a draft model it can be a few per
  cent of the truth. So don't declare less because of it; go by what `nvidia-smi`
  shows for the process.

A size that is declared too high has a price. Two models that would fit side by side
are then swapped each time they are used in turn. The log names such models once, with
"would fit by Ollama's figures". If `nvidia-smi` agrees with Ollama, declare less.

A model without a config entry is booked at an estimate from the size of its file.
Once it is loaded, the booking follows Ollama's figure, but not below the size of
the file. A file larger than the whole budget is the exception: such a model runs
partly from normal memory, so Ollama's figure stands.

### scheduler

Scheduling algorithm parameters.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `cooldown_seconds` | float | `2.0` | Least pause between the end of one model load, its first answer included, and the start of the next. `swap_brake.min_spacing_seconds` (8 s) holds as well, and the longer one counts |
| `model_affinity_bonus` | float | `10.0` | Priority points for a request whose model is at work already. Raise it for fewer swaps, lower it if other models wait too long |
| `aging_rate` | float | `2.0` | Priority points a request gains per second of waiting. Raise it if requests with a low priority wait too long |
| `max_queue_size` | int | `512` | How many requests may wait. One more gets a 503 |
| `residency_cache_ttl_seconds` | float | `1.0` | How long BASTION goes by Ollama's last list of loaded models before it asks again |
| `ollama_max_loaded_models` | int | `4` | How many models may stay loaded together. When there are more, a swap first unloads some that are not at work |
| `loop_interval_seconds` | float | `0.1` | How often the scheduler looks for work when nothing wakes it |
| `error_backoff_seconds` | float | `1.0` | Pause after an error inside the scheduler |
| `gpu_unsafe_backoff_seconds` | float | `5.0` | Wait before the next check when the GPU is over a limit, and the `Retry-After` of a request refused for it. A card that can't be read is tried again after one second |
| `shutdown_timeout_seconds` | float | `10.0` | How long running answers may go on after a stop signal. Keep it below the `TimeoutStopSec` of your service |
| `swap_rate_window_seconds` | float | `60.0` | The time over which swaps are counted for the next two settings |
| `swap_rate_warn_threshold` | int | `4` | With this many swaps in the window, the rate counts as `warn` |
| `swap_rate_critical_threshold` | int | `6` | With this many, it counts as `critical`. The hard limit is the [swap brake](#schedulerswap_brake) |
| `swap_rate_warn_cooldown_seconds` | float | `5.0` | The pause at warn level |
| `swap_rate_critical_cooldown_seconds` | float | `10.0` | The pause at critical level |
| `max_concurrent_dispatches` | int | `3` | How many models may answer at the same time. Each answers one request at a time. Lower it to 1 if two models at work make the card too hot |
| `concurrent_dispatch_delay_seconds` | float | `0.1` | How long a model waits after another one has started. It never waits for its own last request, and nobody waits when nothing runs any more |
| `min_inference_gap_seconds` | float | `0.0` | Pause between one answer and the next request to a loaded model. `0` means none. Every request pays for it, so look at the [strain governor](#schedulerstrain_governor) first ([ADR-011](adrs/ADR-011-duty-cycle-pacer.md)) |
| `queue_ttl_seconds` | float | `600.0` | A request that has waited this long is dropped with a 504. BASTION looks once a minute. `proxy.queue_timeout_seconds` usually ends the wait first, so raise the two together |

### scheduler.swap_brake

A hard limit on how often BASTION loads models. It counts BASTION's own loads, so it
works when the card can't be read. Switching between two models that are both loaded is
no load.

It keeps a pause between two loads. For the longer run it keeps a store of tokens. A load
needs a token, and the store fills up slowly. So a few loads may come close together, and
many may not. With the defaults that is about 2.5 swaps a minute over time, when each swap
has to unload another model first. When loads keep finding the store empty, the brake stops
them for a while. Then it lets one through as a trial.

The defaults are a cautious guess. No test has shown that they are safe, or that lower
limits are needed ([Crash Mitigation](crash-prevention.md)).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | `false` takes the limit away. Do that to find out whether the brake is what makes you wait |
| `min_spacing_seconds` | float | `8.0` | Least pause between two loads. Lower it if even the first switches take too long. When more follow soon, `refill_per_minute` sets the wait. Raise it if your machine fails while models are switched |
| `bucket_capacity` | float | `3.0` | How many tokens the store holds. Raise it for a job that loads several models in a row and then stays with them |
| `refill_per_minute` | float | `5.0` | How many tokens come back in a minute. This limits the swaps over time. Raise it if you switch models all day, or if only one of them fits on the card at a time |
| `count_evictions` | bool | `true` | An unload by BASTION costs a token too, so a swap costs two. With `false` only loads cost one |
| `cooloff_seconds` | float | `30.0` | How long the brake stops loads that keep finding the store empty |
| `cooloff_backoff_max_seconds` | float | `60.0` | When that happens again soon, the stop is twice as long each time, up to this |
| `min_state_hold_seconds` | float | `5.0` | How long loads must have found the store empty before the brake stops them, and the least time it stays in one state |
| `release_rate_per_minute` | float | `3.0` | After the trial load, the brake goes back to normal once the loads and unloads of the last minute are down to this number |
| `infeasible_evict_reload_threshold` | int | `3` | Another program may keep loading a model again that BASTION has unloaded. After this many times BASTION lets it stay, and refuses the model that wanted the place. This counts when Ollama does not say how long a model stays loaded (`expires_at` in its `/api/ps`). When it does, BASTION goes by that; see [pin detection](#schedulerpin_detection) |
| `infeasible_window_seconds` | float | `120.0` | The time in which these are counted. It is also how long the refused model gets a 503 with `swap_brake_shed`, unless other models leave or enter the card before, and how long a model stays off the card after `POST /broker/unload` |
| `degraded_refill_factor` | float | `0.5` | While the card gives no figure for its free memory, tokens come back at this share of the usual speed |
| `force_release_max_ttl_seconds` | float | `600.0` | The longest time for which [`POST /broker/swap-brake`](api.md#post-brokerswap-brake) can switch the brake off |

### scheduler.strain_governor

Rests for the card under steady work. The swap brake does nothing about a model that is
loaded and gets one request after another. This does.

- **Short rests are on.** After 30 seconds of steady work, BASTION holds the next request
  for half a second, and does so again about every 20 seconds. A running answer is never
  cut.
- **Longer rests are off.** `cooldown_after_busy_seconds` turns them on. After that much
  steady work the card then rests for `cooldown_seconds`. New requests get a 503 with
  `strain_cooldown_shed` and a `Retry-After`.

One machine crashed several times under such work. Nobody has shown that rests prevent it
([ADR-012](adrs/ADR-012-gpu-strain-governor.md)).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | `false` turns both kinds of rest off. Do that when a long batch must not lose the time |
| `idle_reset_seconds` | float | `2.0` | A break longer than this ends the steady work, and the count starts again |
| `pace_after_busy_seconds` | float | `30.0` | Steady work before the first short rest |
| `pace_period_seconds` | float | `20.0` | Steady work between two short rests |
| `pace_rest_seconds` | float | `0.5` | Length of a short rest. `0` means none. Keep it below `idle_reset_seconds`, or each rest starts the count again |
| `power_aware` | bool | `true` | Begin the short rests earlier when the card draws a lot of power. Without a power reading this does nothing |
| `pace_power_fraction` | float | `0.9` | What counts as a lot, as a share of `gpu.max_power_watts` |
| `pace_power_seconds` | float | `15.0` | After this long at such power the short rests begin, and they come at least this often |
| `cooldown_after_busy_seconds` | float | `0.0` | Steady work before a longer rest. `0` means none. Set it on a machine that fails under steady work; no value has been tested against a crash |
| `cooldown_seconds` | float | `5.0` | Length of a longer rest |
| `shed_on_cooldown` | bool | `true` | Refuse new requests during a longer rest. With `false` they wait in the queue |
| `shed_retry_after_seconds` | float | `0.0` | The `Retry-After` of such a refusal. `0` gives the time that is left of the rest |

### scheduler.pin_detection

A program can tell Ollama to keep a model loaded (`keep_alive: -1`). BASTION does not
unload such a model, and refuses another one that does not fit beside it.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | With `false` the other model is not refused. It waits for the place, and its requests end with a 504 if the first model stays |
| `expires_horizon_seconds` | float | `3600.0` | A model that Ollama is to keep for longer than this counts as such a model. If you set `OLLAMA_KEEP_ALIVE` to an hour or more, raise this above it, or every model counts |

### proxy

Proxy routing and timeout settings.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `inference_timeout_seconds` | float | `300.0` | How long Ollama may send nothing before the client gets a 504. For an answer that is not streamed this is the limit for the whole answer, and in a stream it counts from the last piece. It is also the limit for a load through `/broker/preload`, and for how long running answers may go on in a restart through the API. The wait for Ollama's answer to a pull, push or create has no limit |
| `connect_timeout_seconds` | float | `10.0` | How long to wait for a connection to Ollama. Raise it if Ollama is at the end of a slow network |
| `queue_timeout_seconds` | float | `300.0` | How long a request may wait in the queue before it gets a 504. Raise it if requests wait behind long answers |
| `max_request_body_bytes` | int | `104857600` | Max request body size (100 MB), on `/broker` and `/a2a` too. A larger body gets a 413 and is not held in memory. A chat sends all its pictures again with every turn |
| `body_limit_exempt_paths` | set | `{"/api/blobs", "/api/create"}` | Paths without a size limit. The two import routes are also passed to Ollama as they arrive; any other path listed here is read whole, and an inference route still waits in the queue |
| `scheduled_endpoints` | set | `{"/api/generate", "/api/chat", "/api/embed"}` | Routes that wait in the queue. Leave them in: outside the queue nothing checks the memory or limits the swaps |
| `passthrough_endpoints` | set | `{"/api/pull", "/api/show", "/api/tags", "/api/ps", "/api/delete", "/api/copy", "/api/create", "/api/blobs", "/v1/models"}` | Endpoints forwarded directly to Ollama, and the ones still served during a drain. A route listed here is not held back for the card either, so list none that runs a model |
| `openai_translation` | bool | `true` | Schedule `/v1/chat/completions`, `/v1/completions` and `/v1/embeddings` by rewriting them as native calls (ADR-013). `false` forwards every `/v1` route unscheduled, and `--validate` warns |
| `openai_unscheduled` | `"passthrough"` \| `"refuse"` | `"passthrough"` | Other `/v1` inference paths (`/v1/messages`, `/v1/responses`): forward them unscheduled and count them on `/broker/status`, or answer 403 (not 503, which SDKs retry) |

### priorities

How many points a request starts with, by its tier. More points go first, both among the
requests for one model and when BASTION chooses the model to load next. A waiting request
gains `scheduler.aging_rate` points per second, so the distance between two tiers is a
time: with the defaults, an `agent` request that has waited 25 seconds is level with a new
`interactive` one. Move two tiers apart if the upper one has to wait too often.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `interactive` | float | `100.0` | User-facing: `ollama run`, IDE integrations |
| `agent` | float | `50.0` | AI agent frameworks, A2A clients |
| `pipeline` | float | `25.0` | Batch extraction and ingestion |
| `background` | float | `10.0` | Overnight jobs, consolidation tasks |

A request names its tier in a header: `X-Broker-Priority: pipeline`. Without it, a request
with `X-Broker-Intent` gets the tier of its [session profile](#session_profiles), the
`ollama` command gets `interactive`, and everything else gets `agent`.

### models

Known model metadata. Map of model name to configuration:

```yaml
models:
  llama3.1:8b:
    vram_gb: 5.8
    default_num_ctx: 4096
    tags: ["general"]
  mistral:7b:
    vram_gb: 5.1
    default_num_ctx: 4096
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `vram_gb` | float | required | GB the model takes on the card, its context included. Raise it when the log says that Ollama reports more |
| `default_num_ctx` | int | `4096` | Context size, in tokens, for a request that names none. An entry without this field stands for 4096, also when `request_overrides.default_num_ctx` is higher; `0` takes the value from there. A larger size needs a larger `vram_gb` |
| `tags` | list[str] | `[]` | Words of your own. They are shown with the model and change nothing |
| `always_allowed` | bool | `false` | Never evict this model. It must still fit the VRAM budget |

`always_allowed` keeps a model on the card once it is there. It gives no extra
room: a model larger than the whole budget is refused with a 503 all the same.
While it is loaded it counts against the budget, so expect a permanently smaller
budget for everything else. On a small card that can be too little for a chat model,
which then waits until it times out. `bastion --validate` names such models.
`bastion --detect-models` does not set it.

Use `bastion --detect-models` to auto-generate this section. It asks the Ollama that
the config names. Its `vram_gb` is the size of the model file times
`gpu.disk_size_vram_factor` (1.25), which is what BASTION books for a model that is
not listed. Cloud models are left out, because they do not use the card.

### request_overrides

Overrides BASTION adds to an Ollama request that does not already set them.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `use_mmap` | bool | `false` | `false` adds `use_mmap: false` to requests that leave it unset: proxied requests, the agent interface and both preload routes. A request's own value is kept; `true` adds nothing. Hypothesized crash mitigation, one machine; see [Crash Mitigation](crash-prevention.md) |
| `default_num_ctx` | int \| None | `4096` | Context size, in tokens, for a model that is not listed under `models`. BASTION sends it with preloads and with requests on `/api` and the translated `/v1` routes that name none, and it wins over the model file and over `OLLAMA_CONTEXT_LENGTH`. Ollama cuts a longer prompt without an error. Routes that skip the queue (`/v1/messages`, `/v1/responses`, `/api/embeddings`) and agent tasks don't get it, nor the size under `models`. `null` sends nothing: Ollama chooses the size, and the memory BASTION books may be too small for it |

### auth

Authentication configuration.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Ask callers from other machines for a key. Programs on this machine get in without one. Turn it on before other machines can reach BASTION |
| `api_keys` | list[str] | `[]` | Keys that count besides the one that `bastion init` makes. Use them to give each program or person a key of its own |
| `require_auth_loopback` | bool | `false` | Ask programs on this machine for the key too. It needs `enabled: true` and a key. Turn it on when several people share the machine. The `ollama` command can't send a key, so it then stops working through BASTION |
| `lockout.enabled` | bool | `true` | Refuse an address for a while after too many wrong tokens in a row |
| `lockout.threshold` | int | `5` | Wrong tokens in a row before the lockout |
| `lockout.window_seconds` | float | `30.0` | How long the lockout lasts. For whose address counts, see [`trusted_proxies`](#whose-address-counts) |
| `management_token_sha256` | string \| null | `null` | SHA-256 (hex) of the token that model management (pull, push, delete, copy, create, blob uploads) and the safety controls (restart, drain, resume, swap brake) require from every caller, loopback included. `null` leaves them open. The `BASTION_MANAGEMENT_TOKEN_SHA256` environment variable wins over this field. See [Security, step 7](security.md#7-gate-model-management-and-the-safety-controls) |

### rate_limit

How many requests one address may send. One over the limit gets a 429 with a `Retry-After`.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Turn it on when machines you don't control can reach BASTION |
| `requests_per_minute` | int | `60` | How many requests a minute an address may send over time. `0` switches the limit off |
| `burst` | int | `10` | How many may come at once before that rate counts. Raise it for programs that send many small requests together |
| `trusted_proxies` | list[str] | `[]` | IPs of reverse proxies whose `X-Forwarded-For` is believed. The lockout after wrong tokens uses this list too, also while `enabled` is false. A network such as `10.0.0.0/24` is accepted, but then every machine in it is believed, so list single addresses. Example: `["10.0.0.1"]` |

#### Whose address counts

The rate limit and the lockout (`auth.lockout`) count per address.

| The connection comes from | The address that counts |
|---------------------------|-------------------------|
| An address that is not in `trusted_proxies` | That address. `X-Forwarded-For` is ignored, so making up addresses does not help |
| An address in `trusted_proxies` | The one in `X-Forwarded-For`: from the right, the first that is not itself in the list. Without the header, the proxy's own |

So all callers behind a proxy that is not listed share one limit and one lockout.
If that proxy runs on the broker's machine, they share them with the local programs
too: a stranger without a key can use up the limit, and the local programs then get a
429. (Local programs meet the lockout only when `auth.require_auth_loopback` is on.)
The log and the audit records name the address that counts.
The environment variable `FORWARDED_ALLOW_IPS`, which the web server under BASTION
reads by default, has no effect. See
[Security, step 3](security.md#list-the-proxy-in-trusted_proxies) for an example and
for what listing `127.0.0.1` gives up.

### circuit_breaker

Three-state circuit breaker for backend failures.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | Refuse requests at once while Ollama can't be reached. With `false` each one tries for itself |
| `failure_threshold` | int | `5` | Failed connections to Ollama in a row to trip open. An error status from Ollama does not count |
| `recovery_timeout` | float | `30.0` | Seconds before requests go through again. An answer from Ollama to BASTION's own question ends the wait early |

### audit

Tiered audit logging.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `tier` | int | `2` | What is kept of an agent's `infer` task: 1 = no content, 2 = hashes of prompt and answer, 3 = hashes and full text |
| `content_hashing` | bool | `true` | `false` leaves the hashes out, at every tier |

The tiers matter for agent (A2A) `infer` tasks whose answer is not streamed.
Ordinary `/api` and `/v1` requests are logged without content at every tier; see
[Security, step 6](security.md#6-audit-log-security) for the fields.

### persistence

Optional SQLite persistence.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Keep audit events and agent tasks in a database. Turn it on if they should outlast a restart. Needs `pip install "bastion-broker[persistence]"` |
| `database_path` | string | `""` | The database file. Empty means `bastion.db` in the data folder, which is `~/.local/share/bastion` unless you moved it |
| `persist_audit` | bool | `true` | Persist audit events |
| `persist_tasks` | bool | `true` | Keep agent (A2A) tasks for `a2a.task_ttl_seconds`, so that a result can still be read after a restart. A task the restart cut off is marked `failed`. The database holds the answers as plain text, but not the prompts |
| `persist_queue` | bool | `false` | Keep a record of the waiting requests, so that the log can name what was lost when the broker stopped. They are not run again: their clients are gone |
| `keep_days` | int | `90` | At start-up, delete audit events and finished queue entries older than this. `0` keeps everything. Agent tasks go sooner, after `a2a.task_ttl_seconds` |

### telemetry

OpenTelemetry tracing of agent (A2A) tasks: one span when a task comes in, one while
it runs. Ordinary requests are not traced. Needs `opentelemetry-api` and
`opentelemetry-sdk`, and `opentelemetry-exporter-otlp` for `"otlp"`; the log says so
when they are missing.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Turn it on if you collect traces |
| `exporter` | string | `"none"` | Where the traces go: `"none"`, `"console"` (the program's output) or `"otlp"` (a collector) |
| `endpoint` | string | `""` | The address of the collector, such as `"http://localhost:4317"` |
| `service_name` | string | `"bastion"` | The name BASTION has in the traces. Change it if you run more than one |

### a2a

A2A (Agent-to-Agent) interface.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Turn the agent interface on `/a2a` on |
| `tokens` | list[str] | `[]` | Bearer tokens for A2A auth. Empty: with `auth.enabled`, the broker's own key opens `/a2a`; without it, `/a2a` is open to every program on this machine |
| `reservation_max_requests` | int | `100` | The most requests for which an agent may reserve a model |
| `reservation_timeout_seconds` | float | `600.0` | Lease TTL (10 minutes). A lease without a heartbeat or a request for its model ends after one minute |
| `reservation_max_timeout_seconds` | float | `3600.0` | The longest TTL an agent may ask for (1 hour). A task that asks for more fails. A larger `reservation_timeout_seconds` raises it |
| `task_ttl_seconds` | float | `3600.0` | How long the answer of a finished task can be fetched |
| `max_batch_size` | int | `50` | The most prompts in one `batch_infer` task |

### session_profiles

A name for a group of requests, and the priority they share. BASTION loads and reserves
nothing in advance. The list of models does not change the order of the work either.

```yaml
session_profiles:
  nightly_summary:
    model_sequence: ["llama3.1:8b", "nomic-embed-text"]
    default_priority: background
    description: "Summaries, written overnight"
```

To use a profile, send its name to [`POST /broker/intent`](api.md#post-brokerintent). Then
send the `intent_id` from the answer with each request, in the header `X-Broker-Intent`. A
request without that header gets nothing from the profile. If a priority is all you want,
the header `X-Broker-Priority: background` gives it without a profile.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `model_sequence` | list[str] | required | The models the group uses. They appear in the answer to `POST /broker/intent` and in the log |
| `default_priority` | string | `agent` | The tier of its requests: `interactive`, `agent`, `pipeline` or `background` |
| `description` | string | `""` | A note for whoever reads the file |

### complexity_routing

Complexity-based model routing.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | Read the `X-Task-Complexity` header. `false` ignores it |
| `routes` | dict | `{}` | The model for each level, such as `{simple: "qwen3:1.7b"}` |
| `override_explicit` | bool | `false` | When `false` (default), an explicit `model` in the request body **wins** — the route only fills in for requests that omit the model, and the skip is recorded as `complexity-<level>-skipped-explicit-model` in response headers and the audit log. Set `true` to restore the original force-route behavior (route model replaces the client's choice). |

Clients set complexity via header: `X-Task-Complexity: simple`. While this
section is enabled, a request marked `complex` is refused with a 422.

A request marked `complex` is refused with a 422 while `enabled` is true. There is no
other choice for it; set `enabled: false` to have the header ignored.

### thrashing_detection

Notices a program that keeps switching between models. It sees only requests that name
their program in the `X-Agent-ID` header, and does nothing for the rest.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `true` | `false` looks at no program |
| `mode` | string | `"warn"` | `"warn"` counts it, writes it to the audit log and adds an `X-Swap-Penalty-Warning` header to the answer. `"strict"` also refuses the program's requests with a 429 |
| `window_size` | int | `12` | How many of a program's last requests are looked at |
| `warn_swap_ratio` | float | `0.5` | The share of a program's last requests that ask for another model than the one before. From this share on it gets a warning |
| `halt_swap_ratio` | float | `0.75` | From this share on, `"strict"` refuses the program |
| `cooloff_seconds` | int | `30` | How long such a program is refused, also given as `Retry-After`. After that it starts afresh |
| `min_requests_before_eval` | int | `6` | How many requests a program must have sent before it is judged |

### observability

How BASTION samples the machine for the dashboard and for `GET /broker/snapshot`. None of
these settings holds work back.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `snapshot_interval_s` | float | `2.0` | Time between two samples, 0.25 at least. Raise it to save a little work on a small machine |
| `slow_tick_interval_s` | float | `30.0` | Time between two samples of what takes longer to read: why the card slows down, the traffic on its bus, and its errors |
| `snapshot_stream_enabled` | bool | `true` | Send the samples as a stream on `/broker/snapshot/stream`. With `false` that route answers 501 |
| `process_watchlist` | list[str] | `[]` | Programs that the dashboard always shows, by name or as `"pid:1234"` |
| `churn_threshold` | int | `5` | How many new processes between two slow samples are worth a note |
| `rapl_domain_path` | string \| null | `null` | Where to read the processor's power. `null` looks in the usual places. Set it if `cpu_package_watts` is missing from the snapshot |
| `storage_device_filter` | list[str] \| null | `null` | Watch only these disks, such as `["nvme0n1"]`. `null` watches all |

### observability.correlation

What counts as unusual when BASTION compares the samples, and where it shows:

- `/broker/correlation/risk` gives the risk figure.
- `/broker/correlation/contentions` lists a busy disk or short memory, but only if a
  request was waiting in the queue at that moment. While none waits, nothing is added.
- `/broker/snapshot` holds the latest events, under `correlation`. A busy processor is
  reported only there.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `ring_maxlen` | int | `512` | How many events stay in memory |
| `ring_tail_in_snapshot` | int | `32` | How many of the latest are part of a snapshot |
| `contention_block_write_mb_s_threshold` | float | `200.0` | MB written per second from which a disk counts as busy. Try half to two thirds of what your disk can do |
| `contention_psi_threshold` | float | `20.0` | Memory counts as short when programs waited for it during this much of the last ten seconds, in per cent |
| `contention_cpu_psi_threshold` | float | `60.0` | The same for the processor. Shown only in `/broker/snapshot` |
| `contention_hysteresis_ticks` | int | `2` | How many samples in a row must show a busy disk or short memory before it is listed as a contention |
| `cpu_safe_ceiling_c` | float | `85.0` | How hot the processor may get. The distance to it goes into the risk figure. Set it to what the maker allows |
| `gpu_safe_ceiling_c` | float \| null | `null` | The same for the card. `null` takes `gpu.max_temperature_c`. Only when you set a value is a card close to it reported as an event |
| `risk_weights` | dict | `{vram_headroom: 0.25, thermal_headroom: 0.20, swap_rate: 0.25, thrashing: 0.20, memory_psi: 0.10}` | How much each part counts in the risk figure. A part that can't be measured is left out |

## Preset Configurations

To list your models, paste what `bastion --detect-models` prints at the end.

### Minimal (8 GB GPU, single user)

```yaml
ollama:
  port: 11435

server:
  port: 11434

gpu:
  total_vram_gb: 0       # auto-detect
  headroom_gb: 2
  hardware_margin_gb: 1  # with the default 2, an 8B model waits until it times out

scheduler:
  cooldown_seconds: 3.0
  max_concurrent_dispatches: 1
```

### Standard (24 GB GPU, multiple agents)

```yaml
ollama:
  port: 11435

server:
  port: 11434

gpu:
  total_vram_gb: 0
  headroom_gb: 6

scheduler:
  cooldown_seconds: 2.0
  max_concurrent_dispatches: 3

priorities:
  interactive: 100
  agent: 50
  pipeline: 25
  background: 10
```

### Production (24+ GB GPU, systemd, persistence)

```yaml
ollama:
  port: 11435

server:
  host: "127.0.0.1"     # localhost only
  port: 11434

gpu:
  total_vram_gb: 0
  headroom_gb: 6

scheduler:
  cooldown_seconds: 2.0
  max_concurrent_dispatches: 3

auth:
  enabled: true
  api_keys:
    - "change-me-to-a-real-key"

rate_limit:
  enabled: true
  requests_per_minute: 120
  burst: 20

persistence:
  enabled: true

audit:
  tier: 2
```

## Settings without effect

Older versions took these settings, and an old config may still hold them. They do nothing.
BASTION starts all the same, and you can delete the lines.

| Old setting | What to do instead |
|-------------|--------------------|
| `gpu.power_headroom_pct` | Lower `gpu.max_power_watts` |
| `scheduler.swap_brake.shed_when_infeasible` | Nothing. A model that can't get its place is always refused with a 503 |
| `persistence.queue_recovery_ttl` | Nothing. Waiting requests are not run again after a restart |
| `complexity_routing.complex_action` | Nothing. A request marked `complex` is always refused with a 422 |
| `observability.ecc_enabled` | Nothing. BASTION does not read the card's memory errors |
| `observability.cpu_sensor_name` | Nothing. BASTION finds the sensor by itself |
| `observability.disk_mount_labels` | Nothing. BASTION finds the disks by itself |
| `observability.psi_io_full_warn_pct` | Nothing. The dashboard has no warning for programs that wait for the disk |
| `observability.psi_io_full_crit_pct` | Nothing, for the same reason |
