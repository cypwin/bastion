# Operations Guide

## Starting and Stopping

### Start

```bash
# Direct
bastion

# With config
bastion --config path/to/broker.yaml

# Two-port mode: /broker and /a2a answer only on the second port
bastion --admin-port 9999

# Via systemd
sudo systemctl start bastion
```

Verify BASTION is running:

```bash
curl http://localhost:11434/broker/status
```

In two-port mode, `/broker` and `/a2a` answer 404 on port 11434. Use the admin port for
every `/broker` address on this page, in health probes too. Tell the tools as well:
`bastion-dashboard --admin-url http://localhost:9999` and
`bastion diagnose --url http://localhost:9999`. `bastion --stress-test` and
`scripts/launch_dashboard.sh` work only with a single port.

### Graceful Shutdown

BASTION handles SIGTERM gracefully:

1. Closes its port, so new connections are refused
2. Answers every request that still waits with a 503, and ends the snapshot event streams. An agent's task goes on only if its answer can still be read, through an open event stream or from the database after a restart. A batch begins no new prompt
3. Lets running answers finish, for `scheduler.shutdown_timeout_seconds` (10 seconds) at most. What is not done by then is cut off with an error that says so. That goes for downloads and preloads too
4. Exits

```bash
sudo systemctl stop bastion      # if it runs as a service
```

If you started it by hand, press Ctrl+C in its terminal. From another terminal:

```bash
pkill -f 'python[0-9.]* (-m |[^ ]*/)bastion( |$)'
```

That sends SIGTERM. It leaves the dashboard open. Don't use it on a service, because
systemd starts the broker again.

The systemd service has `TimeoutStopSec=15`. If shutdown takes longer than 15 seconds, systemd sends SIGKILL. If you raise `shutdown_timeout_seconds`, raise `TimeoutStopSec` as well, and keep it a few seconds higher.

A restart through `POST /broker/control/restart` or the dashboard's `[s]` key works the same way, but running answers get `proxy.inference_timeout_seconds` (5 minutes).

With persistence on, the last changes are written to the database before the broker
exits. If another program has the database locked, the broker waits at most about 8
seconds more. It then drops the changes that are left and says in the log how many there were.

### Safe Restart

To restart without cutting off a running answer, ask the broker itself:

```bash
# With the management gate on, add the X-Bastion-Management-Token header
# (see api.md, Scheduler Control)
curl -X POST http://localhost:11434/broker/control/restart
```

It lets the answers in progress finish. Then it starts again, with the current code and
config. This is not free of downtime: until it is back, new requests are refused, and a
long answer makes that wait longer.

A changed systemd unit takes effect only with `sudo systemctl restart bastion`, which
gives running answers no more than `scheduler.shutdown_timeout_seconds`. So drain first:

```bash
# 1. Refuse new requests from now on (the same header here)
curl -X POST http://localhost:11434/broker/drain

# 2. Wait until total (waiting) and inflight_total (running) are both 0.
#    queue_depth in /broker/status is not enough: it leaves out what is running
watch -n2 'curl -s http://localhost:11434/broker/queue | python3 -m json.tool | grep total'

# 3. Then restart
sudo systemctl daemon-reload
sudo systemctl restart bastion
```

## Monitoring

### Key Health Endpoints

| Endpoint | What It Tells You | Check Frequency |
|----------|------------------|----------------|
| `GET /broker/health` | Is BASTION alive? | Every 30s |
| `GET /broker/livez` | Liveness probe (Kubernetes) | Every 10s |
| `GET /broker/readyz` | Readiness probe (Kubernetes) | Every 10s |
| `GET /broker/status` | Queue depth, GPU state, circuit breaker, swap rate | Every 60s |

### Broker Status

```bash
curl -s http://localhost:11434/broker/status | python3 -m json.tool
```

Key fields in the response:

| Field | Description | Alert When |
|-------|-------------|------------|
| `queue_depth` | Total requests waiting | > 50 sustained |
| `total_model_swaps` | Lifetime swap count | Climbs by 4 or more a minute, which BASTION itself calls `warn` |
| `failed_model_swaps` | Swaps whose first request came back with an error, or whose client left before the answer began | Rising |
| `gpu.temperature_c` | Current GPU temp | > 80C |
| `gpu.vram_used_mb` | VRAM in use | > 90% of budget |
| `state` | `running` / `draining` / `stopped` | Not `running` |
| `swap_rate_level` | `normal` / `warn` / `critical` | `warn` or `critical` |
| `circuit_breaker.state` | `closed` / `open` / `half_open` | `open` |

### Prometheus Metrics

Available at `GET /broker/metrics` (requires `pip install "bastion-broker[metrics]"`).

| Metric | Type | Description |
|--------|------|-------------|
| `bastion_requests_total` | Counter | Total requests served |
| `bastion_queue_depth` | Gauge | Current queue depth (by model) |
| `bastion_model_swap_total` | Counter | Total model swap operations |
| `bastion_vram_used_bytes` | Gauge | Memory that the loaded models hold on the card |
| `bastion_gpu_temperature_celsius` | Gauge | GPU temperature |
| `bastion_request_duration_seconds` | Histogram | From the arrival of a request to the last byte of its answer, time in the queue included (labels: endpoint, model, tier) |
| `bastion_request_queue_wait_seconds` | Histogram | Time spent waiting in queue (labels: priority, model) |

An unknown path, and a model that is neither declared nor installed, are counted as
`other`. See [the API reference](api.md#get-brokermetrics).

### Reading the Dashboard

The top line answers one question: does work flow, and if not, why?

| Word | What it means |
|------|---------------|
| `●` WORKING | Answers are being written, a model is loading, or there is nothing to do |
| `▲` WAITING | Requests are held back and go on by themselves: a rest for the card, a pause between model loads, or no room for a model |
| `■` STOPPED | BASTION takes on no new work until something changes: the card can't be read or is over a limit, the broker is draining, or Ollama does not answer |
| `✕` NO BROKER | Nothing answers at the address, or what answers is no broker |
| `✕` NO ACCESS, BROKER ERROR | A broker answers, and refuses, fails, or sends something the dashboard can't read. The line says what to do about a missing key |

The reason beside the word comes from the broker. For WAITING it is followed by how many
requests wait, and for how long the reason has lasted. A longer rest for the card shows the
time that is left instead. At most two models are named, and a long name loses its beginning.

**Alerts** appear right under the top lines, and only when there are any. The memory alert
compares what the models hold with the budget for models. It leaves out what other programs
hold on the card, because `gpu.non_ollama_reserve_gb` has taken that off the budget.

**Protection** shows what BASTION does to spare the card. The compact layout leaves it out; its
top line still says when a protection holds work back. When the broker stops answering, this
box and the Safety row show "no data", and not what they said last.

| Row | What it says |
|-----|--------------|
| Swap brake | Whether the brake holds model loads back now and for how much longer, or which models it refuses for now, and how many loads and unloads the last minute had. Red when it is off. An older broker sends only the brake's state, and the row shows that |
| Strain | The rests that the strain governor adds after long work |
| Pinned | Models that a program asked Ollama to keep loaded. BASTION does not unload them to make room |

**Limits and colours.** The limits for heat, power and the models' memory come from the
broker. A figure turns yellow within 8 °C of the heat limit, and red above a limit.

**Trends** have a fixed scale, so a small change looks small. A full block means that the
value is at its limit or above it.

| Trend | A full block means |
|-------|--------------------|
| VRAM | The whole card is in use |
| Temp, Power | The broker's limit. Temp starts at 20 °C |
| CPU | 100 % |
| Down, Up | 125 MB/s, a gigabit line |
| Queue | 50 requests |
| p50, p95 | 60 seconds |
| Requests, swaps | 60 requests or 10 loads and unloads a minute |
| Ollama's answer time | 500 ms |

**Dialogs** start on Cancel, so one Enter too many does nothing. The list behind `[g]` marks
the model server, the broker and the programs that draw your desktop.

### What Uses the CPU and RAM

```bash
# the busiest programs, and four warnings
bastion diagnose
# the story of one process
bastion diagnose 8123
```

In the dashboard, the CPU panel lists the five busiest programs, and `[c]` opens the
full list. Both read the machine you are sitting at. If the broker runs on another
machine or in a container, they say so, and the list shows no models. The warnings about
models and the card are then about the broker's machine, and begin with that.

| Column | What it means |
|--------|---------------|
| Program | A service, an app, a terminal tab, or a model. "In no program" is the kernel, the card's driver, and what can't be seen |
| Processes | The PID, or how many processes the group has |
| Cores | Cores in use now. The first reading shows none, because a rate needs two |
| RAM | Private memory plus what the program shares or maps. Mapped files are free for the taking, so the rows can add up to more than the machine uses. A star marks Ollama's own figure |
| Card | Memory on the card |
| CPU time | Since the program started, processes that have ended included |

| Warning | It speaks when |
|---------|----------------|
| A model runs from RAM | 1 GB of it, and 5 %, is off the card. The CPU does that part of the work, which is slow |
| RAM is short | Less than 10 % or 4 GB is left, whichever is less, or programs wait for memory 10 % of the time |
| The system ended a program | The kernel ended one for lack of RAM, also when its service has restarted since. It does not count programs ended by `systemd-oomd` |
| Another program holds the card | Programs outside Ollama hold 1 GB more than `gpu.non_ollama_reserve_gb` |

`diagnose` marks each check `[!]`, `[ok]` or `[?]`. The last one means "not checked", for
example because the broker did not answer. It never means "fine".

**Secrets.** Command lines are shown on your screen only, and never leave over BASTION's
port. Values that look like a password, a key or a token are replaced by `(hidden)`, an
address loses its login and query, and an argument with spaces is cut to its first word.
What follows a `-p` is shown only when it is a port, a number or a path.
That covers the usual forms, not every possible one: a password that stands alone, as in
`rabbitmqctl change_password me abc`, can't be told from any other word. So look before
you share a screenshot.

### What to Watch

| Signal | Normal | Concerning | Critical |
|--------|--------|------------|----------|
| Queue depth | 0-10 | 10-50 | > 50 |
| Swap rate | < 2/min | 2-4/min | > 4/min |
| GPU temp | < 70C | 70-80C | > 80C |
| VRAM usage | < 80% | 80-90% | > 90% |
| Circuit breaker | closed | half_open | open |

## Queue Management

### Viewing the Queue

```bash
curl -s http://localhost:11434/broker/queue | python3 -m json.tool
```

### Drain Mode

Enter drain mode to stop accepting new requests while completing in-flight work:

```bash
# Enter drain mode
curl -X POST http://localhost:11434/broker/drain

# Check status (state will show "draining")
curl -s http://localhost:11434/broker/status | python3 -m json.tool | grep state

# Exit drain mode (resume accepting requests)
curl -X POST http://localhost:11434/broker/resume
```

To exit drain mode, POST to `/broker/resume` (drain is not a toggle).

When the management gate is on, drain and resume need the management token in the `X-Bastion-Management-Token` header, and so do restart and the swap-brake override. See [API, Scheduler Control](api.md#scheduler-control).

The watchdog drains on its own when Ollama or the GPU fails its checks, and lifts that drain when they recover. It never lifts yours. A resume during a live fault overrides the faults present at that moment only; the response carries a `warning`, and the watchdog drains again if a new fault appears or one comes back after a recovery.

### Preloading Models

Pre-load a model into VRAM to reduce first-request latency:

```bash
curl -X POST http://localhost:11434/broker/preload \
  -H "Content-Type: application/json" \
  -d '{"model": "llama3.1:8b"}'
```

Preloading counts against the VRAM budget. Only preload models you expect to use soon.

### Unloading Models

Free VRAM by unloading an idle model:

```bash
curl -X POST http://localhost:11434/broker/unload \
  -H "Content-Type: application/json" \
  -d '{"model": "llama3.1:8b"}'
```

A model that is answering a request or has an active lease is not unloaded; you get a 409.

After an unload, new requests for that model get a 503 for two minutes, with the reason `unloaded by an operator`. To use the model again sooner, preload it. See [API, `POST /broker/unload`](api.md#post-brokerunload).

## Model Management

### Adding a Model

1. Pull the model with Ollama: `ollama pull <model>`
2. Run `bastion --detect-models` to get the YAML config
3. Add the model entry to your `broker.yaml`
4. Restart BASTION. It reads the file only at start

> **Importing a local GGUF (`ollama create`) through the broker.** Blob uploads
> to `/api/blobs/*` are exempt from the request-body cap and streamed straight
> through, so `ollama create` of a multi-GB model works without pausing BASTION,
> on port 11434 as usual. If you added the optional firewall rule from the
> [Security Guide](security.md#nftables-port-lockdown), a direct import on port 11435 is
> refused. Without that rule, port 11435 is open to every program on this machine.

### Removing a Model

1. Unload the model: `POST /broker/unload`
2. Remove it from `broker.yaml`
3. Optionally remove from Ollama: `ollama rm <model>`
4. Restart BASTION

## Log Locations

| Log | Location | Format |
|-----|----------|--------|
| Application | stdout / systemd journal | Text |
| Audit | `~/.local/share/bastion/bastion-audit.jsonl` | JSONL |
| VRAM journal | `~/.local/share/bastion/bastion-vram-journal.jsonl` | JSONL |
| Persistence DB | `~/.local/share/bastion/bastion.db` | SQLite |

The system service (`bastion.service.example`) may not write to the home folder. It keeps
the last three in `/var/lib/bastion`.

Override data directory with `BASTION_DATA_DIR` environment variable.

## Calibrated GPU Profile

`bastion --stress-test` saves a profile as `gpu-profile.yaml` in
`$BASTION_CONFIG_DIR`, else in `~/.config/bastion/`. BASTION reads it at every
start, with or without a `broker.yaml`, but only from its own config folder. If it runs as
another user or in a container, copy the file there; its log names the profile when it
starts.

**A profile can only tighten a limit.** That holds for your own values and for the
defaults. The log names each value that a profile changed, and each one it would
have loosened, with both figures. An environment variable such as
`BASTION_GPU_MAX_TEMP_C` still has the last word.

The test writes one limit, and only if it found one: the swap rate your card really
held (`safe_swap_rate_per_min`). It lowers `scheduler.swap_brake.refill_per_minute`
and the two `scheduler.swap_rate_*_threshold` values.

**Profiles from 0.6.0 and older** also hold a swap rate, a number of models, a
temperature and a headroom that were never measured. They can no longer
loosen anything, but they can still tighten. Run the test again to replace such a
file, or move it away. If one of these figures tightens a limit, the test shows both
values and asks before it drops the figure. If you relied on one, answer no, or set it
in `broker.yaml`. The `cooldown_seconds` in such a file is not used. It comes from the
time the card took to cool down, and `scheduler.cooldown_seconds` stays as you set it.

To re-calibrate after hardware changes, move the old profile away, restart BASTION,
and run `bastion --stress-test` again. With the old profile in force, its swap rate
holds the test back, and a test that never swaps faster keeps that rate. A run that
finishes writes a new profile; a run that stops early leaves the old one.
