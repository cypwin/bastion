# Changelog

All notable changes to BASTION are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-24

### Upgrading from 0.6.0

```bash
pip install --upgrade bastion-broker
bastion --validate
```

`--validate` says what would stop the start, which settings do nothing and which models
don't fit. Then restart the broker and the dashboard together. A config from 0.6.0 still
loads, except for the cases under "If BASTION does not start".

#### Requests that worked and are refused now

- **A model larger than the memory budget gets a 503, on `/v1` as well.** 0.6.0 passed
  `/v1` straight to Ollama. The budget now also keeps `gpu.headroom_gb` free, 6 GB by
  default, so it is smaller for `/api` too. The code is `vram_budget_exceeded`.

  | Card | Room for models in 0.6.0 | In 0.7.0 | Set this under `gpu:` | Room then |
  |---|---|---|---|---|
  | 8 GB | 6 GB | 2 GB | `headroom_gb: 2` and `hardware_margin_gb: 1` | 6 GB |
  | 12 GB | 10 GB | 6 GB | `headroom_gb: 3` | 9 GB |
  | 16 GB | 14 GB | 10 GB | `headroom_gb: 4` | 12 GB |
  | 24 GB | 21.6 GB | 18 GB | | |
  | 32 GB | 28.8 GB | 26 GB | | |

  A model you don't declare is booked at 1.25 times its file size. Paste the output of
  `bastion --detect-models` into your config, or declare a smaller `vram_gb` for a model
  that may run partly from RAM.
- **Some `/v1` requests get a 400 from BASTION:** `n` or `best_of` above 1, `logprobs`, `echo`, several
  prompts in one request, token lists, and pictures given as a web address.
- **`proxy.openai_translation: false` sends `/v1` straight to Ollama again.** Then neither
  the queue nor the budget covers it.
- **A model loaded with a `keep_alive` of more than an hour is not unloaded for another
  one, now for `/v1` too.** `OLLAMA_KEEP_ALIVE` counts as well. A second model that doesn't
  fit beside it gets a 503. Use an hour or less.
- **A `keep_alive` of 0 makes every request a model load,** and those are now at least 8
  seconds apart, about five a minute. The end of a large burst gets a 504. A minute or
  more avoids that.
- **Other web pages and browser extensions get a 403.** Pages on `localhost` and desktop
  apps work. If you set `OLLAMA_ORIGINS`, copy its list to `server.allowed_origins`.
- **With `auth.enabled`, more callers need the key:** other machines on `/a2a` (unless you
  set `a2a.tokens`) and on `/broker/docs`, and everyone behind a reverse proxy on the same
  machine. If no key exists yet, only local programs get in, so run `bastion init`.
- **List your reverse proxy:** `rate_limit.trusted_proxies: ["127.0.0.1"]`. Otherwise all
  its callers share one rate limit and one lockout. With `auth.enabled` off, the default, a
  proxy still lets in everyone who reaches it.
- **`/api/embeddings`, `/v1/messages` and `/v1/responses` get a 503 while the card is too
  hot, over its power limit or can't be read.** At full load that can happen now and then.
  Try again after the seconds in `Retry-After`. `/api/embed` waits in line instead.

#### What changes without an error

- **`/v1` requests run with 4,096 tokens of context unless they name a size.** 0.6.0 left
  that to Ollama. Ollama cuts a longer prompt silently, so raise `default_num_ctx` for the
  model, and its `vram_gb` with it. For models you don't declare,
  `request_overrides.default_num_ctx` counts; `null` there leaves the size to Ollama.
- **`/v1` requests wait in line,** one at a time for each model, whatever
  `OLLAMA_NUM_PARALLEL` says. After 300 seconds they get a 504
  (`proxy.queue_timeout_seconds`).
- **`scheduler.cooldown_seconds` and `vram_gb` weigh more.** The cooldown is now kept, so a
  value above 8 slows model changes. With a `vram_gb` that is too high, two models that ran
  side by side may push each other out.
- **A `gpu-profile.yaml` from an old stress test can only tighten limits.** Its figures were
  never measured. Run `bastion --stress-test` again, or move the file away.
- **`POST /broker/preload` no longer keeps a model loaded for good.** It unloads after
  Ollama's idle time, 5 minutes by default. Preload it again every few minutes to keep it.
- **A stop ends running answers after 10 seconds**
  (`scheduler.shutdown_timeout_seconds`). Requests still in line get a 503.
- **With `persistence` on, rows older than 90 days are deleted at the start.** Set
  `persistence.keep_days: 0` to keep them.

#### If BASTION does not start

- **The config that 0.6.0 wrote after a `pip install` is still refused.** 0.6.0 did not start
  on it either, although its own `--init-config` made it. Under `server:`, change
  `host: "0.0.0.0"` to `"127.0.0.1"`. Or move the file away and run `--init-config` again.
- **A config that 0.6.0 never read may count now.** `$BASTION_CONFIG_DIR/broker.yaml` is
  looked for first, and `$XDG_CONFIG_HOME/bastion/broker.yaml` is read too.
- **Three mistakes now stop the start:** a setting that stands twice in one section, a 0 for
  `scheduler.max_queue_size` or `scheduler.max_concurrent_dispatches`, and an unknown word
  for `thrashing_detection.mode` or `telemetry.exporter`.

#### Scripts, monitors and service files

- **Model names are complete in metrics, audit events and `/broker/recent`:**
  `qwen3:latest`, no longer `qwen3`. Check your graphs and alerts.
- **`null` means "not known"** for `gpu_is_safe`, `size_vram` and `xid_count_since_start`.
- **`/broker/readyz` answers 503** also while BASTION drains, the card can't be read or
  Ollama is not there.
- **`POST /broker/preload` tells failures apart:** 409 when the model doesn't fit, 503 while
  the card or the swap limit holds it, 502 when Ollama refuses or is gone, 504 when it takes
  too long.
- **Copy the systemd unit again** if you use the old example for the system service; its
  audit log and database are now in `/var/lib/bastion`. The Docker Compose files need
  `BASTION_API_KEYS`.
- **Fan control from the dashboard needs `sudo scripts/install-fan-helper.sh`** from a
  checkout. Remove the old sudo rule; the script finds it.
- **Three lines from the 0.6.0 example config log a warning.** Delete `metrics_path`,
  `scrape_interval_seconds` and `otlp_endpoint_env`; they never did anything.

### Added

- **The OpenAI routes go through the queue.** `/v1/chat/completions`, `/v1/completions` and
  `/v1/embeddings` get the same line, memory check and swap limit as `/api`. Extra fields
  that llama.cpp and vLLM clients send, such as `top_k`, work too.
  `proxy.openai_unscheduled: refuse` closes the other `/v1` routes that run a model.
- **A token can guard your models and the safety controls.** Set
  `BASTION_MANAGEMENT_TOKEN_SHA256`, and every pull, push, delete, copy and create, and
  every restart, drain, resume and brake override, needs the token. That holds for programs
  on the same machine too. It is off by default.
- **See what uses the CPU and RAM, and why.** `[c]` in the dashboard lists the busiest
  programs, with who started them. `bastion diagnose` prints the same in a terminal, also
  without a broker.
- **Four warnings about the machine:** a model runs from RAM, RAM is short, the system
  ended a program for lack of RAM, or another program holds the card's memory.
- **`--validate` says what will run.** It shows the limits in force, the models that don't
  fit, and those that get less context than their model file sets.
- **`gpu.index` chooses the card to watch** when there are several. BASTION watches one
  card only.
- **A Protection box in the dashboard** shows what holds model loads back and for how long.
  `/broker/status` says the same, and gains `gpu_state`, `failed_model_swaps`,
  `openai_routes` and more.
- **`--api-key-file` and `BASTION_API_KEY`** for the dashboard and `bastion diagnose`. Every
  local user can read a key given with `--api-key`.
- **`docs/configuration.md` lists every setting.** `--init-config` writes a short file with
  the ten that people change.
- **More settings:** `a2a.reservation_max_timeout_seconds` limits how long an agent may hold
  a model, and `scheduler.min_inference_gap_seconds` adds a pause between answers. There is
  also `bastion --version`.

### Changed

- **New work stops when the card can't be read.** 0.6.0 took a failed `nvidia-smi` for a
  safe card and went on for about half a minute. Now two failed readings in a row pause new
  work, and one stops a model load. After an NVIDIA driver update that lasts until you
  reboot. `gpu.hardware_gate_fail_mode: open` runs without readings.
- **The card gets short rests under steady work.** After 30 seconds without a break, BASTION
  holds the next request for half a second, about every 20 seconds.
  `scheduler.strain_governor.enabled: false` turns that off.
- **While requests wait, the card is read about once a second,** no longer 8 to 18 times. A
  card that is lost or too hot may be noticed up to a second later. A model load still takes
  its own reading.
- **The dashboard's first line says whether work flows, and if not, why:** WORKING, WAITING,
  STOPPED or NO BROKER. Alerts come right below it, and every dialog starts on Cancel.
- **The dashboard's fan curve only runs the fan faster than the card would.** The card gets
  its fan back when a reading is missing, a write fails or you quit. With several cards or a
  broker elsewhere the curve is off.
- **Requests may be up to 100 MB,** no longer 10 (`proxy.max_request_body_bytes`). A chat
  sends its pictures again with every turn.
- **Config mistakes are named.** A misspelled key gets a likely correction, and a setting
  without effect is listed, at the start and by `--validate`. An error is one sentence, no
  longer a traceback.
- **`bastion --stress-test` writes only what it measured.** It copied limits from a table
  before. It now writes the swap rate the card held, and only if it found a limit.
- **`persist_queue` no longer runs old requests after a restart.** The log names what was
  waiting.
- **The Docker example starts on the first try, and only with a key.** Ollama has no port on
  the host there. The container's user has the fixed number 999.
- **The base install brings `psutil`, and the `a2a` extra installs nothing.** Without
  `psutil`, 0.6.0 logged an error every two seconds. The interface for agents is built in.
- **Metrics keep to fixed labels.** Made-up paths and models count as `other`, and
  `bastion_request_duration_seconds` runs to the last byte. `bastion_a2a_queue_depth` is
  gone; nothing ever set it.
- **BASTION is not described as a cure for crashes.** The machine it was written for rebooted
  again with BASTION running, and the cause is not known. The README and
  `docs/crash-prevention.md` say what the logs show.
- **`bastion-client` sends a key and no longer repeats a slow request.** Install it from a
  checkout; it is not on PyPI.

### Fixed

#### Requests and answers

- **Half an answer no longer looks like a whole one.** When Ollama's answer breaks off, a
  `/v1` client now gets an error before the end.
- **`/v1` answers stream.** 0.6.0 wrapped them in one piece of JSON with status 200, on
  `/v1/messages` and `/v1/responses` too, so coding agents showed nothing.
- **Work ends with its client.** A request whose client had gone still ran to its end, and a
  client that stopped reading could block everyone for six minutes. A long stream no longer
  loses its model halfway.
- **A mistyped model name no longer unloads the model in use.** A model that isn't installed
  gets Ollama's 404 at once. `ollama stop` and `ollama rm` unload nothing else either.
- **One broken model no longer shuts out the others.** Five errors in a row used to block
  every program for half a minute. Now only a failed connection to Ollama counts.
- **Without Ollama a request is refused within seconds,** with what to do. An answer that
  takes too long gets a 504 that names the setting. Work goes on soon after Ollama is back.
- **What Ollama answers arrives as it was sent.** A failed `ollama pull` without streaming is
  an error again, and `HEAD` requests work. A wrong type of field is a 400, no longer a 500.
- **Field names count in any case, and `null` counts as not set,** as in Ollama. Requests
  from C# programs and from LangChain missed BASTION's defaults.
- **Large downloads and imports go through.** They have no time limit, and a model file is no
  longer read into memory first.

#### Models and memory

- **Every model load by a request in the queue counts as a swap,** except one that only a new
  `num_ctx` causes. Loads after Ollama had dropped a model by itself went unchecked before.
- **A model that doesn't fit is refused every time,** or waits with the reason. It used to be
  loaded on the third try when another program held the memory.
- **Making room unloads no more than it has to.** An unload gets time to show, and a failed
  reading or a card that is too hot stops the unloading.
- **A nearly full card no longer holds up the model that fills it.** Above 95 % of the card's
  memory every request waited, until Ollama dropped the model by itself.
- **The swap limit can't stay shut for good.** After a long pause with work in the queue, no
  model was loaded any more until a restart.
- **Two large models used in turn are both served.** One was refused as too large after about
  three rounds.
- **A loaded model counts for at least its declared size,** or its file size. Ollama's figure
  can be far too low.
- **Two spellings of a model are one model.** `qwen3` and `qwen3:latest` counted as a swap on
  every call.
- **`total_vram_gb: 0` finds the size of the card.** With that line from the example, 0.6.0
  worked with 0 GB. A card that can't be read at the start is measured later.
- **A busy model gets its next request at once,** and Ollama's cloud models don't wait for the
  card.

#### Start, stop and service

- **The first start after `pip install` works.** `--init-config` writes a config that listens
  on this machine only.
- **A start that can't work says why in one sentence,** as when Ollama still has port 11434.
  `--validate` says the same.
- **`--detect-models` prints a section you can paste as it is.** It asks the Ollama that your
  config names, and books what the broker would book.
- **A stop no longer hangs.** 0.6.0 worked through its whole queue first.
- **A proxy in the environment no longer breaks BASTION.** With `http_proxy` set, 0.6.0 sent
  prompts to that proxy.
- **A long model load no longer makes systemd restart the broker.** The example units start
  after the documented steps, and stop trying when they can't.
- **`--host` and `--port` count everywhere,** also for the checks on who may connect.
- **`telemetry` and `audit.content_hashing: false` work.** Neither had any effect.
- **A drained broker says so, and why.** `/broker/health` called it healthy. The watchdog no
  longer lifts a drain that you set.

#### Agents (A2A)

- **An agent's task ends when it is cancelled, refused or done,** and frees the card then.
  With `persistence` on, its result can be read, also after a restart; 0.6.0 lost it.
- **A batch takes the same rests as single requests,** and keeps its finished answers when
  Ollama stops.
- **A model that an agent keeps no longer blocks the others.** While a big model waited for
  its place, small ones that fit beside it waited too, for up to five minutes.
- **`preload` loads the model,** any that is installed. A lease ends after a minute without a
  heartbeat or a request.

#### Dashboard and guides

- **Fan control works with current NVIDIA drivers,** and a refused write is no longer reported
  as done. A speed picked in `[f]` is now the least the curve asks for, and with the curve
  off it stays.
- **`[p]` lists the installed models, and `[g]` ends the program you picked or nothing.** `[p]`
  always said that there was nothing to load.
- **The Safety row, the limits and the memory figures come from the broker.** The row always
  said OK. An answer that can't be read no longer ends the dashboard.
- **The setup guides work in the order they are written.** They leave your own Ollama settings
  alone, start with a try that changes nothing, and end with the way back.

### Security

- **A web page can no longer unload your model.** A picture tag on any page was enough. On a
  network address, a page whose name was made to point at your machine now needs the key.
- **A request through a reverse proxy is not local.** With the nginx example from the old
  security guide, its callers got in without a key although `auth.enabled` was on. A made-up
  `X-Forwarded-For` no longer escapes the rate limit or the lockout either.
- **`auth.enabled` without a key lets nobody in from outside.** Until `bastion init` had run,
  it let everyone in. The agent routes and `/broker/docs` now ask for the key too.
- **The port no longer hands out command lines or prompts.** `/broker/processes` could show a
  key in a program's title. `/broker/status` showed prompts at audit tier 3.
- **Log, database and new configs are private to your account.** The audit log became readable
  for every local user when it rotated. Run `chmod 600` on an older config with keys in it.
- **`persist_queue` no longer stores prompts.** The next start with `persistence` on
  clears those that 0.6.0 stored. If you switched it off, remove `bastion.db` yourself.
- **The fan helper no longer needs sudo rights on files you can edit.** The old rule gave root
  to any program running as you. `sudo scripts/install-fan-helper.sh --scan-legacy` finds it.
- **A restart from the dashboard runs no Python files from the current folder.** A `queue.py`
  there used to run in place of BASTION's own.
- **BASTION's key is no longer passed on to Ollama.**
- **A name sent by a client can't write into the log or control the dashboard's terminal.**
- **Paths and `Host` headers must be in plain form,** or get a 400. A doubled slash, or one at
  the end, is redirected. `/v1/models` can only be read.

## [0.6.0] - 2026-08-07

First stable release. Consolidates the ADR-006 authentication model, the
swap-velocity circuit breaker, and the DNS-rebinding guard onto a loopback-by-
default broker, and makes the VRAM ledger accurate for models the config never
declared. Security posture and the crash-mitigation claim are documented
honestly (n=1) in the README and `docs/crash-prevention.md`.

> **Supersedes two prepared-but-unpublished versions.** `0.5.0a3` (2026-06-27)
> and `0.5.0` (2026-07-04) were written up here — and `0.5.0` tagged — but
> neither was ever uploaded. The last artifact published to PyPI before this
> release was `0.5.0a2` (2026-06-23). Their changes ship here rather than
> remaining as dated headings for releases nobody could install.

### Added

#### VRAM estimation from disk size

- **Undeclared models are sized from their on-disk size** instead of falling
  straight through to a flat constant. `_estimate_vram` now resolves in order:
  a declared `models[<name>].vram_gb` → the `/api/tags` disk size scaled by
  `gpu.disk_size_vram_factor` (default 1.25) → the flat
  `gpu.default_vram_estimate_gb`. A declared entry always wins, so explicit
  config is never overridden by the heuristic, and
  `gpu.estimate_from_disk_size: false` restores the previous behaviour. The
  `/api/tags` refresh happens only when a model is absent from the registry
  **and** its size is not cached, leaving the admission path and the residency
  poll untouched.
- **Estimate drift is reported.** `size_vram` from `/api/ps` was read every
  poll and discarded; it is now compared against what the ledger booked and
  reported once per model, gated behind both a percentage floor
  (`gpu.vram_drift_warn_pct`, 15%) and an absolute one
  (`gpu.vram_drift_warn_min_gb`, 1 GB) so ordinary variance stays quiet. A
  registry entry over-declaring by 1.7 GB on a 7.5 GB model drifts 22.7%, so a
  looser percentage floor would have sat silently through exactly the case the
  check exists for. The message names the
  direction — over-booked and under-booked are not the same failure — and, for
  an undeclared model, names the config entry that would fix it.
- Both paths fail open: a failed `/api/tags` fetch degrades to the flat
  estimate and never affects admission.
- **The ledger trues bookings up to measured size.** The swap path books the
  declared size because nothing better exists before a model is resident; once
  `/api/ps` reports the real `size_vram`, `reconcile()` rewrites the booking to
  match (audited as `vram_trueup`, ignored below a 64 MB noise floor). A stale
  registry entry no longer distorts the budget for the whole residency.
- `gpu.non_ollama_reserve_gb`, `gpu.vram_drift_warn_pct` and
  `gpu.vram_drift_warn_min_gb` are documented in `docs/configuration.md`.

#### Dashboard: declared vs measured VRAM

- **Declared-vs-measured VRAM is a figure on the dashboard**, not just a log
  line. `LoadedModel` now carries `declared_vram_gb` (the `models[].vram_gb`
  from config, `null` when undeclared), and the **Models Loaded** panel gains a
  `Declared` column showing the config figure with the signed gap against what
  Ollama actually measured. Under-declared is coloured louder than
  over-declared: it is the direction that lets admission approve a load the card
  cannot hold.

#### Swap-velocity circuit breaker (`SwapBrake`)

- **`SwapBrake` core** (`circuitbreaker.py`/scheduler) — a per-swap go/no-go gate combining a **minimum-spacing floor** between loads, a **token bucket** bounding load burst depth, and a **closed/open/half-open state machine** with a single half-open probe. The brake now owns the swap go/no-go decision; the legacy cooldown still enforces and publishes the swap-rate gauge. Addresses the 2026-06-26 swap-storm lockup, where a hard GPU lockup was traced to swap **velocity** (an unbounded burst of back-to-back model loads), not steady-state VRAM over-commit: BASTION previously gated swap *state* (does it fit?) but never swap *rate* (how fast are we loading?).
- **Pin-aware infeasible latch (F4)** — BASTION **never evicts an externally pinned model** (a caller's `keep_alive=-1` / lease). When a queued model can only be satisfied by evicting a pin, the *candidate* is latched **infeasible**, the proxy returns **503**, and the brake sheds it — instead of fighting the caller's pin with `keep_alive=0` (the exact behaviour that fed the storm). A behavioural evict↔reload oscillation detector provides a version-independent fingerprint of an externally pinned working set.
- **Single load chokepoint** — both `/broker/preload` routes now funnel through the scheduler-owned **load serializer** with the brake's authoritative `acquire()` + `record_load()` running *inside* it, closing the TOCTOU window where a direct `keep_alive:-1` load could bypass the brake.
- **`POST /broker/swap-brake`** — auto-expiring admin override to force-open/force-close the brake; brake snapshot (state, tokens, infeasible latch, pinned set) is exposed on **`GET /broker/status`**.
- **GPU power gauges** — `check_gpu_safe` now publishes power draw + cap; the calibrated GPU profile is mapped onto `swap_brake` with **only-tighten** semantics and a staleness guard, so a measured profile can lower but never raise the safe burst depth.
- **Config** — `SwapBrakeConfig` + `PinDetectionConfig` nested under `SchedulerConfig`; `GPUConfig` hardware-gate + power knobs; documented in `config/broker.example.yaml`.
- **Observability** — additive Prometheus gauges/counters for the brake (spacing waits, token level, shed/infeasible counts, swap-rate); `BrokerStatus` brake/pin/hardware fields; `LoadedModel.expires_at` + `size_vram` for pin detection and for the measured-vs-booked reconciliation the VRAM ledger reports.
- **Stress calibrator** — `stress.py` emits `safe_burst_depth`; admission throttle hook lets the rate limiter shed brake-rejected hot-retriers rather than CPU busy-loop.

### Changed

- **The dashboard's CPU-triggered fan curve defaults on.** It previously
  started disabled, so the thermal protection sat idle until someone found
  `[f]`. The capability is already gated behind deliberate system setup —
  `fan_control_available()` requires a source install with `scripts/`,
  nvidia-settings, X11, and either sudo NOPASSWD or Coolbits — so anyone it can
  affect has opted in at the OS level, and `_check_auto_fan()` returns
  immediately for everyone else. `bastion-dashboard --no-auto-fan` starts a
  session with it off; `[f]` still toggles it at any time.
- Scheduler swap timing moved to a **monotonic clock**; cold-swap VRAM reservation fails **closed** on a transient `nvidia-smi` miss (blind on the dangerous path = stop), degrading to the velocity brake only after K consecutive misses.
- **`always_allowed` governs admission only, not accounting.** Such models are
  still never refused and never evicted, but they are counted in the VRAM
  ledger while resident — `reconcile()` imports them, and `can_load_model()`
  includes them in the loaded total. Excluding them made the flag mean "this
  model occupies no VRAM", which under-counted real residency in the
  over-commit direction. Expect a permanently smaller budget for other models
  in exchange for an honest one.

### Fixed
- **The ledger is reconciled on idle ticks, not only on ticks with work.**
  `_process_tick` returned on `queue.is_empty` before reaching `reconcile()`,
  and Ollama's `keep_alive` timers expire *after* the work that loaded the
  models drains — so the ticks that most needed to release a stale booking
  were exactly the ones that skipped it. An idle broker held a phantom
  allocation (observed: 15.6 GB of a 32 GB card with nothing resident) until
  the next request arrived and quietly healed it. Every caller reading the
  budget outside a tick — `/broker/status`, `/broker/preload`, A2A lease
  admission — saw the understated figure and could refuse a load there was
  room for. Reconciliation now runs before both bail-outs, so a persistently
  unsafe GPU cannot starve it either; the residency cache TTL still bounds it
  to one `/api/ps` per second.
- **`Δ booking` derives its tolerance from the ledger's own true-up policy.**
  `reconcile()` deliberately leaves a per-model booking within
  `VRAM_TRUE_UP_MIN_BYTES` (64 MB) of Ollama's measured size alone, so with N
  models resident the total can sit up to N × that away while every individual
  booking is correct by design. The panel compared against a flat 50 MB floor —
  smaller than a single model's tolerance — and captioned the difference as a
  red `UNDER-booked`, accusing the ledger of following its own policy. The real
  figure is still shown; only the caption and styling change.
- **The fan modal's auto-trigger line wraps instead of clipping.** At 74 cells
  against 54 of dialog content, and with `Label` defaulting to `width: auto`,
  the line ended mid-word at `GPU-s` — hiding both the GPU-safe floor and the
  speed actually applied. The screen documenting the thresholds was the one
  screen that would not show them.
- **The VRAM Ledger panel does not let opposite-sign errors cancel.** It
  reports `Ollama`, `Δ booking` (booked vs Ollama) and `Δ outside` (hardware vs
  Ollama) rather than one net measured − booked figure: a ledger over-booking
  by 1.7 GB against 1.5 GB of VRAM held outside Ollama nets to −0.2 GB, which
  reads as a rounding artifact rather than as two unrelated errors. The net
  figure is retained only as a fallback when residency is unknown.
- **The watchdog's `Checked` row rendered in UTC** while every other clock on
  the dashboard rendered local time, making a healthy watchdog look a full
  timezone offset stale next to the request trace.
- `release()` of a committed reservation now frees what the model is actually
  booked at rather than what was originally reserved, so a booking trued down
  since commit cannot drift `allocated` below the truth.
- **`:latest`-normalised model names resolve against the registry.** Ollama
  reports `foo` and `foo:latest` interchangeably; the VRAM estimator matched
  only the literal string, so a model declared one way and reported the other
  silently took the default estimate instead of its configured size.
- **The dashboard's help overlay no longer swallows its own key bindings.**
  The overlay captured the keys it was documenting, so the one screen that
  tells you which keys exist was the one screen where they did not work.
- **A negative measured-vs-booked delta is labelled over-booking, not
  unledgered bytes.** The sign flips the meaning: bytes resident that the
  ledger never booked, versus reservations larger than what is physically
  there. One caption for both directions described the second case wrongly.
- **Every VRAM percentage names its denominator.** The ledger panel, the GPU
  panel, and the alert panel each divide by something different; all three are
  correct and they routinely disagree, so an unqualified `%` read as a
  contradiction between panels.
- **The ledger's bar names its numerator too.** It was labelled `Usage` while
  showing ledger *bookings*, so a model resident but never booked — loaded
  outside the scheduler, or still awaiting `reconcile()` import — left the bar
  reading 0% against a visibly busy GPU. It is now `Booked`, and the
  unledgered remainder is shaded on the bar so the ledger's narrower view
  cannot be mistaken for an idle card. `Safety` also renders in GB like every
  other byte row, instead of being the panel's lone MB value.
- **The demo load generator reads `loaded_models` as objects**, not strings.
- **Failed dispatches are no longer forwarded to Ollama.** A grant event set
  by the dispatch-error cleanup path carried no marker, so the waiting proxy
  handler treated the failure as a real grant and forwarded anyway (same
  unmarked-grant class as the v0.5.0a1 swept-request fix). The event is now
  marked `rejected` and the proxy answers **502**.
- **Swap-brake review fixes** (pre-merge review, 2026-07-02): the F4
  infeasible latch now survives the residency delta caused by the admin
  force-unload it pairs with (it previously self-cleared on the next
  scheduler tick, letting the caller's `keep_alive=-1` re-pin proceed);
  `/broker/preload` now gates through `reserve(is_swap=True)` so the F5
  cold-swap fail-closed path covers preloads; the proxy's latched-infeasible
  fast-shed applies the same rate-limit admission coupling as the preload
  funnel (a shed is never a faster retry path); admin unloads debit the
  brake's token bucket like internal evictions; and the swap-brake
  force-release remote-guard now recognizes the ADR-006 on-disk token as
  enforced auth (token-only setups no longer 403 valid remote overrides).

### Security
- **ADR-006 auth model implemented** (see `docs/adrs/ADR-006-auth-model.md`).
  `bastion init` issues a 256-bit bearer token at `~/.config/bastion/token`
  (mode 0600, owner-checked, read from file only — never env or CLI);
  `/broker/*` and `/a2a/*` accept it via constant-time compare alongside the
  existing `auth.api_keys`. Loopback requests stay exempt unless
  `auth.require_auth_loopback: true`; repeated failures trip a per-IP 30s
  lockout (`auth.lockout`). **A non-loopback bind refuses to start while
  auth is disabled** — the fatal error includes the remediation.
  *Correction, 2026-12-24: the broker does not check the owner or the mode of the token
  file. `bastion init` creates it with mode 0600, but a file that other accounts can read
  is not refused. If yours was ever open to them, run `bastion init --rotate`.*
- **Default bind is now loopback-only** (`server.host: "127.0.0.1"`). LAN
  exposure is a deliberate, auth-gated decision instead of the default.
- **DNS-rebinding guard.** Requests with a foreign `Host` header are
  rejected on loopback binds (allowlist: loopback names, the bind host, the
  `public_url` host, plus `server.trusted_hosts`), and cross-origin browser
  requests to `/broker/*`/`/a2a/*` are rejected via `Origin` validation.
  Kernel loopback routing alone is not a security boundary against
  in-browser attackers (cf. Ollama CVE-2024-28224).
- **Dashboard restart no longer uses sudo.** New auth-gated, audit-logged
  `POST /broker/control/restart` (202) gracefully drains the broker and
  re-execs it in place; the dashboard's `[s]` key posts it via the admin
  client. The sudoers template is retired and a user-mode systemd unit
  (`systemd/bastion-user.service.example`, `loginctl enable-linger`) ships
  for fully unprivileged operation.

### Documentation
- `docs/security.md` — threat model and hardening guide rewritten for the
  ADR-006 defaults (token auth, loopback exemption semantics, rebinding
  guard, no-sudo restart path).
- `docs/getting-started.md` — `bastion init` documented as a first-run step;
  `docs/configuration.md` — `server.host` default and `server.trusted_hosts`
  documented; `systemd/README.md` — user-service setup is the recommended
  path.
- the swap-velocity circuit-breaker design spec — full F1–F6 design spec, including the §9 post-implementation review follow-ups (F1–F5 + preload wedge) and §9.2 nice-to-haves (NH1–NH6).
- A stale `LoadedModel` comment is corrected, and the gap between what the
  ledger books and what `nvidia-smi` measures is explained where the ledger is
  defined rather than only where it is rendered.
- RTX-5090 crash numerics scrubbed from shipped docstrings/comments (consumer-GPU-forensics framing) with a provenance guard test.

## [0.5.0a2] - 2026-06-23

_Pre-release (alpha). Packaging/tooling fixes on top of `0.5.0a1`; no runtime broker changes. Still excluded from `pip install bastion-broker` by default (PEP 440 pre-release)._

### Fixed
- **Desktop-app launch is now robust and self-diagnosing.** `scripts/launch_dashboard.sh` no longer hard-codes a conda environment path: it auto-detects the interpreter (active `$CONDA_PREFIX` → `conda run` → repo-relative venv → `python3` on `PATH`), so the launcher works regardless of where the environment lives. Failures are now surfaced visibly (the terminal no longer flashes and closes silently) — the launcher reports the unresolved interpreter or import error and pauses so it can be read. Root cause of the GUI launcher closing immediately on machines whose env path differed from the build host's.

### Added
- `scripts/install-desktop.sh` — installs the dashboard as a desktop application from `packaging/bastion-dashboard.desktop.in`, resolving the interpreter at install time and writing a portable `.desktop` entry. Replaces the brittle hand-rolled heredoc previously documented in the deployment guide (which was the exact pattern that broke). The installer warns when the conda env is not active, because GUI launches do not load `~/.bashrc`.
- `tests/test_desktop_launcher.py` — 13 hermetic tests covering interpreter resolution order, error surfacing, and `.desktop` generation.

### Documentation
- `docs/deployment.md` — Step 4 now uses `scripts/install-desktop.sh`; adds the env-resolution step to "What the launcher does" and a callout on why the conda env must be active at install time.
- `docs/troubleshooting.md` — new "desktop app flashes then closes" entry.
- `README.md` — Dashboard section points to the desktop-app installer.

## [0.5.0a1] - 2026-06-19

_Pre-release (alpha). Reserves the PyPI name and ships the inference-correlated observability work below for early testing. Excluded from `pip install bastion-broker` by default (PEP 440 pre-release); the stable `0.5.0` follows after live-host validation._

### Changed
- **`GPUBackend.query_processes()` is now `async`** (breaking protocol change). It was synchronous (`subprocess.run`); it now uses `asyncio.create_subprocess_exec` like `query_status` so it never blocks the asyncio event loop for up to 5s when polled from the machine-snapshot loop. Custom `GPUBackend` implementations must update the signature to `async def query_processes(self) -> list[dict[str, str]]`. A new async `query_process_utilization()` (per-PID `nvidia-smi pmon` sm/mem/enc/dec util) is added to the protocol; `StubBackend` returns `[]`. The Textual `SystemDataCollector.query_gpu_processes()` wrapper keeps its synchronous call contract by driving the coroutine to completion.
- `DELETE /a2a/tasks/{id}` on an already-terminal task now returns **409 Conflict** instead of 404 — 404 is reserved for tasks that never existed (or whose state was evicted). Client retry logic can now distinguish the two.
- A2A invalid live-task state transitions are logged at WARNING (was DEBUG); the already-compacted case stays at DEBUG.
- `audit.emit()` before `init_audit_logger()` buffers events in a bounded ring (256) with a WARNING and flushes them on init, instead of silently dropping them.

### Added

#### Inference-Correlated Observatory (observability expansion, Phases 1–4)

Turns BASTION's single-chokepoint vantage point (proxy + scheduler + the only process that sees GPU, host, and token stream at once) into a correlated observatory. Design: the observability-expansion design spec (rev. 3, hardware/model-portable). All signals degrade gracefully (`None`/`[]`) on non-NVIDIA / no-GPU / no-PSI / no-RAPL hosts; per-process data stays on TUI+JSON surfaces only (never a Prometheus label).

- **Unified `MachineSnapshot` data model** (`models.py`) — one canonical Pydantic v2 snapshot per tick joining broker, GPU (fast + slow path), host contention, per-process attribution, stream-tapped inference throughput, and correlation-engine outputs. All new fields are `Optional`/`None`-default (backward-compatible).
- **`GET /broker/snapshot`** (`?history=N` capped at 60, `?include_ring=true`) plus a monotonic-anchored `_machine_snapshot_loop` (fast 2 s / slow 10–30 s two-cadence collection). Registered in **both** the public and admin app factories.
- **GPU device signals via the `GPUBackend` protocol seam** — `NvidiaBackend.query_status()` extended to ~16 nvidia-smi fields populating 11 new `GPUStatus` signals (compute/memory utilization, SM/gr/mem clocks, fan-speed read, GDDR memory-junction temp, PCIe gen/width + computed `pcie_downgraded`), plus new async slow-path methods (`query_throttle_reasons`, `query_xid_errors` with bounded rising-edge dedup, `query_pcie_throughput`, `query_process_utilization` pmon). `StubBackend` returns the empty contract for every one.
- **Host contention collectors** — PSI (`/proc/pressure/*`), swap in/out rate, block-device util/await via a portable base-device regex (`nvme*`/`sd*`/`vd*`/`mmcblk*`), CPU package power via RAPL (Intel **and** AMD probe order), and OOM-kill counter/rate. Exposed via **`GET /broker/contention`** and `ContentionPanel`.
- **`GET /broker/gpu/extended`** — slow-path GPU signals (throttle reasons, PCIe tx/rx, recent Xid events) on a separate endpoint to keep the 2 s fast path free of 30 s-stale data.
- **Always-on process attribution** — own-PID registry (bastion/ollama roles), top-N by CPU/IO, watchlist, churn events, and per-PID GPU utilization (pmon). Exposed via **`GET /broker/processes`** and `ProcessAttributionPanel` (GPU section shows `(no GPU)` on StubBackend). No Prometheus labels by rule.
- **Inference stream tap** (`inference_tap.py`, `InferenceTapCollector`) — non-buffering O(1) tap on the streaming proxy path capturing TTFT, prefill/decode tokens-per-sec (ns→s with cache-hit divide-by-zero guard), and context-window utilization, for any model Ollama runs. `record_recent_request()` gained six `None`-default keyword params (existing callers unaffected).
- **Correlation engine** (`correlation.py`) — an in-memory, bounded, purely passive engine embedded in the snapshot loop (zero new background tasks/IO): a 512-entry monotonic `CorrelationRing`, additive stall-reason enrichment, a `ContentionEventDetector` (coincidence join — a host spike counts only when it coincides with an inference stall, with 2-tick hysteresis), a composite forward-looking `RiskIndex` (5 weighted, independently-degrading components), and CPU↔GPU `ThermalCoupling` derived from the shared fan curve. Exposed via **`GET /broker/correlation/risk`** and **`/broker/correlation/contentions`** + `CorrelationPanel`.
- **New Prometheus metrics** (`metrics.py`, all bounded-label or label-less) — `bastion_vram_reconcile_stale_total`, `bastion_vram_reconcile_import_total`, `bastion_vram_ledger_drift_mb{gpu_index}`, `bastion_risk_index`, `bastion_risk_dominant_factor_total{factor}`, `bastion_contention_events_total{kind}`, `bastion_thermal_coupling_active`, `bastion_thermal_headroom_celsius`. Three previously-dead metrics are now emitted: `bastion_gpu_temperature_celsius` (fast tick, skipped not zeroed on `None`), `bastion_cooldown_waits_total`, `bastion_model_swap_duration_seconds{model}` (both swap branches).
- **Audit cursor API** — `audit.get_events_since(cursor)` public accessor + monotonic `_event_seq` (replaces a private-deque reach-in; stable across ring wraps), consumed by the correlation engine.
- **SSE `/broker/snapshot/stream`** — external `StreamingResponse` push surface, shipped 501-disabled behind a config flag with an 8-client cap; dedupes the pre-existing `_sse_wrapper` debt. Supersedes the never-built `/broker/status/stream`. The TUI keeps polling.
- **CI cardinality lint** (`scripts/check_metric_cardinality.py`) — AST-parses `metrics.py` and fails on any `labelnames` outside the permitted-set `{model, resource, device, op, reason, kind, factor, xid_code, gpu_index}` (+ legacy bounded labels). Validates label **names**, never **values** (a `device="sda"` series is as valid as `device="nvme0n1"`).
- **Governance docs** — ADR-005-B (records MCP `broker_snapshot_v1` as ADR-005 gating event #1 and the deferral of the subscriber/pub-sub bus; MCP blocked on `mcp_adapter` v0.5 per ADR-007), an ADR-009 addendum (observability expansion as the TUI-instrumentation baseline reference), a metric-freeze proposal (freeze the new names + label sets at v0.6), and a Grafana panel catalogue (intent only, gated on the Vision C base dashboard / `dashboards/grafana/` dir — no JSON authored).
- `ThrashingDetectionConfig` docstring portability fix — "RTX 5090 crash data" replaced with consumer-GPU-forensics framing and server-GPU (A100/H100) tuning guidance.

#### Other

- `A2AHandler.try_create_lease(model, ...)` — atomic check-and-create for single-grant-per-model lease semantics (closes the `has_active_lease` → `create_lease` TOCTOU window). `create_lease` remains unconditional for multi-lease use.
- Dashboard `BastionClient` logs failed admin-API GETs at DEBUG with endpoint and exception type (previously swallowed silently; empty panels were indistinguishable from outages).

### Fixed
- `TaskStore.create` enforces its asyncio-single-loop contract: calls from a foreign thread raise `RuntimeError` instead of silently racing on the unlocked active store.
- `VRAMManager.reconcile()` and `status()` reclaim expired reservations inside the ledger lock (same discipline as `reserve()`); `status()` is now async.
- Scheduler re-checks the GPU-hot gate immediately before swap dispatch (releasing the VRAM reservation on abort) — a GPU transitioning hot during the swap window is no longer unprotected.
- Upstream Ollama 5xx is forwarded with its real status in both streaming and non-streaming proxy paths (a streamed 500 was previously masked as 200), connect failures map to 502 without leaking scheduler slots, and upstream ≥500 now counts toward the circuit breaker instead of recording success.
- `CircuitBreakerTransport` counts all `httpx.TransportError` subclasses toward the breaker (previously only `ConnectError`/`ConnectTimeout`/`ReadTimeout`; `RemoteProtocolError`, `PoolTimeout`, `WriteError` etc. bypassed it).
- Queue sweeps are rejections, not grants: a request swept as stale now gets 504 from the proxy instead of being forwarded to Ollama as if the scheduler had granted it.

## [0.4.1] - 2026-06-12

### Added
- `GET /broker/latency` — per-model latency percentiles (p50/p95/p99 for end-to-end duration and queue-wait) over a rolling window. Query param `window_s` (default 300, clamped `[10, 3600]`). Aggregation logic factored into `bastion.latency_aggregator.aggregate_latency` and unit-tested independently. Models with fewer than 3 samples in the window are omitted from `per_model`; the `overall` bucket aggregates all in-window samples.
- `GET /broker/catalog` — registered models from `broker.yaml` enriched with VRAMTracker residency state and a computed `is_evictable` flag (loaded AND not the scheduler's `current_model` AND not `always_allowed`). Stays queryable during `/api/ps` outages — `residency_state` flips to `"unknown"` and `loaded_count` collapses to 0 rather than 500ing.
- `GET /broker/version` — stable build identity (`version`, `git_sha`, `boot_time_unix`, `boot_time_iso`) so A2A clients can pin the SHA at batch start and detect mid-batch redeploys/restarts.
- `BastionClient.get_latency(window_s)` / `BastionClient.get_catalog()` async wrappers in the dashboard client.
- `BrokerConfig._loaded_from` (`PrivateAttr`) + public `loaded_from` property recording the resolved path of the loaded `broker.yaml`; surfaced as `registry_source` in `/broker/catalog` (home directory redacted to `~`).
- State-unknown indicators: `vram_state` on `/broker/status` and the A2A `status` skill, `residency_state` on `/broker/catalog` — `"unknown"` marks loaded-model lists as placeholders during Ollama outages, distinguishable from verified-empty.
- `streaming` flag on `/broker/recent` samples.

### Changed
- **VRAM state-unknown sentinel (fail-closed admission).** `VRAMTracker.get_loaded_models()` now returns `None` when `/api/ps` is unreachable instead of an empty list. `can_load_model()` and `POST /broker/preload` refuse loads during the outage ("Cannot determine VRAM state…"), the scheduler tick bails out instead of dispatching on missing residency data, and eviction refuses to unload on unknown state — including stopping mid-loop if state becomes unknown between unloads.
- **Proxy enqueue error contract:** unexpected enqueue exceptions now return `500 "Internal broker error"` instead of `503 "Broker queue full"`; 503 is reserved for genuine queue-full backpressure. Client retry logic should branch on the status code.
- Scheduler unload gate: failed/deferred unloads no longer count as eviction progress (`_unload_model` → bool).
- **Latency samples are recorded at true completion with real status codes.** Streaming requests record after the last byte (durations now reflect full stream time instead of ~0), and `status_code` carries the actual outcome (upstream errors, 502 backend failures) — `error_rate` in `/broker/latency` is meaningful instead of structurally zero.
- Registry name matching is tag-aware (`name` ≡ `name:latest`) in reconcile import exclusion, `can_load_model` accounting, eviction filters, and catalog residency — prevents an `always_allowed` model resident under a tagged name from being imported into the budget or evicted.
- `ResidencyCache` stale-OK preservation is bounded (default 30 s grace): after that, consecutive `/api/ps` failures surface state-unknown instead of serving an arbitrarily old residency picture.
- **`ResidencyCache` debounces residency declassification (flicker hold).** Ollama's `/api/ps` returns partial views under concurrent inference — a busy, resident model can be missing from 1–2 consecutive polls while serving warm requests. A previously-resident model now stays classified resident until missing from 2 consecutive successful refreshes, eliminating phantom scheduler swaps (`total_model_swaps` counting swaps from a model to itself), spurious 2 s cooldowns that serialized concurrent dispatch, thrashing-detector noise, and reconcile ledger churn. BASTION-initiated unloads bypass the hold (`invalidate()` makes the next read authoritative).
- nvidia-smi reserve() backstop logs a warning when it fails open (no reading) instead of being silent.
- `_detect_git_sha` only trusts `git rev-parse` when the package root itself is a checkout (prevents reporting an unrelated enclosing repo's SHA) and debug-logs failures instead of swallowing them.
- `_recent_requests` ring buffer maxlen bumped from 50 → 500. Prereq for stable per-model p95 in `/broker/latency`. Memory overhead ≈ 50 KB.
- `/broker/recent` documentation updated to reflect the 500-sample buffer and its new role feeding the latency aggregator.
- **Complexity routing no longer force-routes over an explicit client model.** New `complexity_routing.override_explicit` flag (default `false`): the route model only fills in for requests that omit `model`; an explicit `model` in the request body wins. Skipped routes are recorded with reason `complexity-<level>-skipped-explicit-model` in response headers and the audit log. Set `override_explicit: true` to restore the original force-route behavior. Root cause of a 2026-06-10 overnight-run incident (explicit instruct model silently replaced by a thinking-capable route target).
- `request_complete` audit events now include `routing_reason`, and `routing_applied` is `true` only when the model was actually changed.

- **Dashboard auto-fan trigger is now a four-band escalation curve with a GPU-safe floor** (was a single 80 °C → 90 % trigger with 70 °C reset). The CPU temperature engages and releases the override: 60 °C → 30 %, 70 °C → 50 %, 80 °C → 90 %, over 85 °C → 100 %, back to BIOS auto below the curve; escalation is immediate, de-escalation applies 5 °C hysteresis per band. Because a manual override suspends the GPU's own VBIOS fan curve (`GPUFanControlState=1`), the **GPU temperature acts as a floor while the override is active** — the applied duty is never below what the GPU's band demands, so a CPU-derived 30 % can no longer undercool a hot GPU. Releasing to auto hands control straight back to the firmware curve. The fan modal shows the curve and the currently applied band.
- Dashboard Alerts panel now shows the raise time (HH:MM:SS) per alert.
- **Request source attribution.** `/broker/recent` samples and the dashboard Request Trace gain a `source` field/column: the client's declared `X-Agent-ID` header when present, else the User-Agent product token (`ollama/0.5.1` → `ollama`), else `-`. Declared identity only — no process-level sniffing.
- E2e stress suite (`tests/test_e2e_stress.py`) is now opt-in via `BASTION_E2E=1`. The suite evicts every loaded model from the broker it targets; the gate makes a plain `pytest tests/` incapable of hitting a production instance by accident.

### Fixed
- Thrashing **warn** verdict on a request without complexity routing no longer breaks the request: `routing_meta` carrying only `_thrashing_warn` raised `KeyError` in response-header construction and audit emission (surfaced as a proxy error instead of the advisory `X-Swap-Penalty-Warning` header).
- A2A `status` skill no longer fails with a swallowed `TypeError` when VRAM state is unknown (Ollama outage) — it now answers with an empty list and `vram_state: "unknown"`.
- `/broker/latency` clamps the reported window at 0 when a sample carries a future timestamp (backwards wall-clock step) instead of failing response validation.

## [0.4.0] - 2026-04-23

### Added
- `--validate` CLI flag for pre-flight system checks (Python, GPU, Ollama, config, permissions)
- `--stress-test` CLI flag for GPU stress calibration with 5-phase ramp-up
- GPU profile table (`gpu_profiles.py`) with known-safe defaults for 13 named NVIDIA GPUs + a conservative fallback
- Calibrated GPU profile loading at startup (`gpu-profile.yaml`)
- Documentation suite: getting-started, hardware guide, configuration reference, troubleshooting, operations, security

### Changed
- README rewritten for public release (prerequisites, quickstart, documentation table)
- CHANGELOG cleaned of internal session tags
- Crash prevention guide rewritten as technical reference (removed investigation narrative)
- Internal development artifacts archived to `_archive/`
- VRAM budget in e2e stress tests raised from 26 GB to 28 GB (4 GB headroom on 32 GB GPU)

### Fixed
- E2e stress tests failing due to VRAM state leaking between tests (added cleanup)

## [0.3.0] - 2026-04-06

### Added
- GPU auto-detection via nvidia-smi (VRAM, TDP, GPU name)
- `--init-config` CLI flag to generate a starter configuration
- `--detect-models` CLI flag to discover installed Ollama models
- Platform-aware directory resolution (XDG on Linux)
- GPU backend abstraction with automatic NVIDIA detection
- Environment variable overrides for Docker/CI configuration
- Graceful degradation for optional features (fan control, metrics, tracing)
- Complexity-based model routing with response headers
- Per-agent thrashing detection (warn and strict modes)

### Changed
- GPU VRAM defaults to auto-detect (was hardcoded)
- Conservative power defaults (300W, was hardware-specific)
- Audit and VRAM journal paths moved to XDG data directory

## [0.2.0] - 2026-03-31

### Added
- 14-panel TUI dashboard with real-time GPU monitoring
- GPU fan control with temperature-triggered auto mode
- Interactive model management (preload/unload/drain)

### Fixed
- Stale VRAM ledger entries causing queue growth under concurrent load

## [0.1.0] - 2026-03-15

### Added
- Transparent Ollama proxy with `use_mmap: false` injection
- Affinity queue with per-model sub-queues and priority tiers
- VRAM tracking via nvidia-smi and Ollama `/api/ps` fusion
- Scheduler with cooldown enforcement and swap rate limiting
- Admin API for status, queue view, preload/unload, health
- A2A agent interface with task lifecycle and model leases
- Prometheus metrics and OpenTelemetry tracing (optional)
- Tiered JSONL audit logging with content hashing
- API key authentication and per-IP rate limiting
- Three-state circuit breaker for backend failures
- Health probes (`/broker/livez`, `/broker/readyz`)
- Systemd service files and watchdog integration
