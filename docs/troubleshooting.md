# Troubleshooting

## BASTION Won't Start

### "Address already in use" on port 11434

**Symptom:** `BASTION does not start: Ollama itself listens on port 11434`, or `port 11434 is in use by another program`.

**Cause:** Another process (likely Ollama) is using port 11434.

**Fix:** Move Ollama to port 11435 first. See [Getting Started: Move Ollama to Port 11435](getting-started.md#3-move-ollama-to-port-11435).

To check what is using the port (`sudo` shows the programs of other users, too):

```bash
sudo ss -tlnp | grep :11434
```

### "The config file ... can't be used"

**Cause:** A value of the wrong kind, a line that is not YAML, or a key that stands there twice. The message names the setting or the line.

**Fix:** Correct it, then run `bastion --validate`. If it says that a key stands there twice, put both parts into one.

### "No config file found"

**Symptom:** Warning at startup, BASTION uses defaults.

**Cause:** No `broker.yaml` in any of the search paths.

**Fix:** Generate a config:

```bash
bastion --init-config
bastion --detect-models
```

Then restart BASTION.

### Python version too old

**Symptom:** `SyntaxError` or `ImportError` on startup.

**Cause:** BASTION requires Python 3.11+.

**Fix:** Check your version: `python --version`. Install Python 3.11+ or use a virtual environment.

## Ollama Connection Issues

### "Ollama unreachable" / circuit breaker OPEN

**Symptom:** Requests return 503 with "Ollama backend unavailable: BASTION can't reach it", or "BASTION is draining and takes no new work: Ollama unreachable". `/broker/status` may show circuit breaker state `open`.

**Cause:** Ollama is not running or not listening on the configured port.

**Fix:**

1. Check if Ollama is running: `systemctl status ollama`
2. Verify the port: `curl http://localhost:11435`
3. Check your config matches: look at `ollama.port` in `broker.yaml`
4. If Ollama crashed, restart it: `sudo systemctl restart ollama`

BASTION needs no restart. It takes requests again within about ten seconds of Ollama's return.

### "Ollama sent nothing for 300 s"

**Symptom:** A request returns 504 and names `proxy.inference_timeout_seconds`.

**Cause:** With `"stream": false` Ollama sends nothing until the whole answer is ready,
so the limit applies to the whole answer. A long answer on a slow or partly offloaded
model can take longer. Ollama on its own has no such limit.

**Fix:** Ask for a streamed answer; then the limit applies only to each pause between
two pieces. Or raise `proxy.inference_timeout_seconds` in `broker.yaml` and restart BASTION.

### A browser front end can't connect

**Symptom:** A web app or browser extension says that it can't reach Ollama, and the
browser's console names CORS or a 403. Programs such as `curl` and `ollama` work.

**Cause:** BASTION answers only the pages Ollama lets in by default: those on
`localhost` and `127.0.0.1`, and apps such as `app://` and `tauri://`. A page served
from another machine and a browser extension are not among them. `OLLAMA_ORIGINS` on
Ollama does not change that.

**Fix:** The broker's log names the page it refused. If it is yours, add it to the
config and restart BASTION:

```yaml
server:
  allowed_origins:
    - "http://192.168.1.20:3000"
    - "chrome-extension://*"
```

If the log calls the page `null`, it was opened from a file or sits in a sandboxed
frame. It has no name that you could add. Open it from an `http://localhost` address
instead, for example with `python3 -m http.server --bind 127.0.0.1` in its folder.

### Port 11435 blocked (nftables)

**Symptom:** BASTION starts but can't reach Ollama. `curl http://localhost:11435` returns connection refused even though Ollama is running.

**Cause:** Someone added the [firewall rule](security.md#nftables-port-lockdown) for this port. It lets in only programs that run under the group `bastion`. Being a member of that group is not enough, because your programs run under your login group.

**Fix:** Run BASTION under the group:

- By hand: `sg bastion -c "bastion"`. You have to be a member: `sudo usermod -aG bastion $USER`.
- As the system service: take the `#` away from `Group=bastion` in `/etc/systemd/system/bastion.service`, then run `sudo systemctl daemon-reload` and `sudo systemctl restart bastion`.
- The user service can't run under another group. Use the system service, or drop the rule: `sudo nft delete table inet bastion_guard`.

## GPU Issues

### GPU not detected

**Symptom:** `bastion --validate` shows `[FAIL] NVIDIA GPU: nvidia-smi not found`.

**Cause:** NVIDIA drivers not installed or nvidia-smi not in PATH.

**Fix:**

```bash
# Check if nvidia-smi is available
nvidia-smi

# Install drivers (Ubuntu)
sudo apt install nvidia-driver-560

# After installation, reboot
sudo reboot
```

### "needs more VRAM than the whole budget"

**Symptom:** A request gets a 503 with the code `vram_budget_exceeded`. The message gives the size BASTION books for the model, and what it has for models.

**Cause:** The model is larger than the card less the headroom. This is usual on cards below 24 GB with the default `headroom_gb: 6`.

**Fix:** Run `bastion --validate`. The line `Model sizes` names every installed model that does not fit and the settings to change. The [hardware guide](hardware-guide.md#configuration-by-gpu-size) has the figures for each card size.

### VRAM exhausted / model won't load

**Symptom:** Requests for a model that is not loaded wait, and after `proxy.queue_timeout_seconds` (5 minutes by default) they get a 504. `/broker/status` shows VRAM near the budget limit. Or a request is refused within seconds, with a 503 and the code `vram_budget_exceeded`.

**Cause:** Other models hold the memory, and the request waits for room. With `vram_budget_exceeded` the model is larger than the whole budget, so waiting does not help: use a smaller model, or lower the headroom as in step 3.

**Fix:**

1. Check loaded models: `curl http://localhost:11434/broker/status | python3 -m json.tool`
2. Unload unused models:
   ```bash
   curl -X POST http://localhost:11434/broker/unload \
     -H "Content-Type: application/json" \
     -d '{"model": "unused-model:latest"}'
   ```
3. Lower the headroom if models that would fit are unloaded too often. A higher headroom leaves even less room:
   ```yaml
   gpu:
     headroom_gb: 4   # reduce from default 6 for more usable VRAM
   ```

### A model waits, and `stall_reason` is `card_full` or `budget_full`

**Symptom:** `/broker/queue` shows one of the two as `stall_reason`, and `stall_detail` gives the numbers.

**Cause:** There is too little room for this model, and unloading every idle model would not make enough, so BASTION unloads nothing.

| `stall_reason` | What is full | Usual cause |
|---|---|---|
| `card_full` | the card's free memory | another program holds it |
| `budget_full` | BASTION's own budget: `total_vram_gb` less the headroom | a busy model, or one that is always kept loaded |

If a busy model holds the room, the request keeps its place in line and goes ahead when that model is done. If nothing BASTION can unload would make room, it loads other models that do fit meanwhile.

**Fix:** For `card_full`, see what holds the memory with `nvidia-smi`, and stop it. For `budget_full`, wait, ask for a smaller model, or lower `gpu.headroom_gb` if the card has memory to spare. If the message says that `always_allowed` keeps a model loaded, take that line out of the config and the models take turns. The request goes ahead by itself once there is room.

### A model is refused because another one is kept loaded

**Symptom:** A 503 that says a model "does not fit beside" another one, "which Ollama was told to keep loaded".

**Cause:** BASTION takes a `keep_alive` of more than an hour, or of `-1`, as an order to keep that model loaded, and does not unload it for another. `OLLAMA_KEEP_ALIVE=24h` on the server gives every model such a `keep_alive`, so the first one that loads keeps out all that don't fit beside it. Ollama on its own would swap them.

**Fix:** Any of these:

1. Unload the model that is named: `curl -X POST http://localhost:11434/broker/unload -d '{"model": "NAME"}'`
2. Take `OLLAMA_KEEP_ALIVE` out of Ollama's service, or set it to an hour or less, and restart Ollama. If a program sends the long `keep_alive`, change it there.
3. To let BASTION swap such models too, set `scheduler.pin_detection.expires_horizon_seconds` to more than your `keep_alive`, for example `90000` for 24 hours. A `keep_alive` of `-1` still counts as an order.

The refused model is let in again about a second after the named one is gone, or after a request has given it a shorter `keep_alive`.

### Requests for one model are slow, and a burst ends in 504

**Symptom:** Requests for the same model get through one at a time, 8 seconds apart or more. When many come at once, the last ones get a 504 that says "every request is a load".

**Cause:** A `keep_alive` of 0, in the request or as `OLLAMA_KEEP_ALIVE=0` on the server. Ollama then drops the model after every answer, so every request loads it again. BASTION keeps model loads at least 8 seconds apart and lets about five through in a minute (`scheduler.swap_brake`). What waits longer than `proxy.queue_timeout_seconds`, 300 seconds unless set, gets the 504.

**Fix:** Use a `keep_alive` of a minute or more. To free the card when a job is done, send the 0 with its last request only.

### GPU too hot or over its power limit / scheduling paused

**Symptom:** Requests queue but no inference happens, and the log says "GPU unsafe". Or a request is refused with a 503 and the code `gpu_unsafe`. The dashboard's top line says STOPPED, and its Safety row names the figure and the limit.

**Cause:** The card is hotter than `gpu.max_temperature_c` (default: 83C) or draws more than `gpu.max_power_watts`. Queued requests wait until it is back under both. Meanwhile `/broker/queue` shows `gpu_unsafe` as `stall_reason`, with the figure and the limit in `stall_detail`. A card that gets too hot while BASTION unloads idle models to make room loses no more of them. Requests to `/v1/messages`, `/v1/responses` and `/api/embeddings` skip the queue, so they are refused at once; send them again after the time in `Retry-After`.

**Fix:**

1. Check current temperature and power: `nvidia-smi`
2. Improve cooling (fans, airflow)
3. Or raise the threshold, here or in `max_power_watts`, if your GPU is rated for more:
   ```yaml
   gpu:
     max_temperature_c: 87
   ```

### Nothing runs, and `gpu_state` is `unknown`

**Symptom:** Requests wait. `/broker/status` shows `gpu_state: "unknown"`, `stall_reason: "gpu_unknown"`. The dashboard's top line says STOPPED, and its Safety row UNKNOWN.

**Cause:** `nvidia-smi` fails, so BASTION can't tell whether the card is safe and pauses new work. `gpu_state_reason` holds nvidia-smi's own words.

**Fix:**

1. `Driver/library version mismatch`: the NVIDIA driver was updated without a reboot. Reboot.
2. `Unable to determine the device handle ... Unknown Error` or `GPU is lost`: the card dropped off the bus. Reboot, and see [Crash Mitigation](crash-prevention.md).
3. To run without readings until then: `POST /broker/resume`. On a host where `nvidia-smi` never works, set `gpu.hardware_gate_fail_mode: open`.

### nvidia-smi timeouts / GPU lockup

**Symptom:** Logs show `GPU query timed out`. New work pauses at the second failed reading, and three consecutive failures trigger automatic drain.

**Cause:** GPU driver is wedged, often a precursor to crashes.

**Fix:**

1. Check GPU status: `nvidia-smi`
2. If nvidia-smi hangs, the driver is wedged. Restart Ollama: `sudo systemctl restart ollama`
3. If it happens again, watch `total_model_swaps` in `/broker/status`. If it keeps climbing, two or more models are taking turns on the card, and grouping the work by model helps. See [Crash Mitigation](crash-prevention.md).

## Queue and Performance

### A chat forgets how it began, or an answer ignores part of a long text

**Symptom:** Short prompts work. In a long chat the model forgets its first instructions, or it misses a part of a long document. There is no error. Without BASTION the same program does better.

**Cause:** The prompt is longer than the context the model runs with, and Ollama cuts what does not fit. BASTION sends a context of 4,096 tokens with a request that names none, also when the model file or `OLLAMA_CONTEXT_LENGTH` sets more. It does so on `/api` and on `/v1/chat/completions`, `/v1/completions` and `/v1/embeddings`.

**Fix:** First see which route the program uses. The steps for a coding agent on `/v1/messages` or `/v1/responses` are at the end. For the routes above, raise the size for that model, and its memory with it. `bastion --validate` names the models that get less than their own:

```yaml
models:
  "llama3.1:8b":
    vram_gb: 9.0
    default_num_ctx: 32768
```

For models not listed there, set `request_overrides.default_num_ctx`. Restart BASTION afterwards. A program can also ask for itself, with `"options": {"num_ctx": 32768}`.

On `/v1/messages`, `/v1/responses` and `/api/embeddings`, and for an agent task (`/a2a`) that names no size, `default_num_ctx` has no effect. BASTION sends no size there, so Ollama's own settings count. Set `PARAMETER num_ctx 32768` in the model file and run `ollama create` again. Or set `OLLAMA_CONTEXT_LENGTH=32768` in Ollama's environment and restart Ollama.

### Queue growing / requests timing out

**Symptom:** Queue depth keeps increasing. Requests return 504 after timeout.

**Cause:** Requests arriving faster than they can be served, or model swaps taking too long.

**Fix:**

1. Check queue depth: `curl http://localhost:11434/broker/status`
2. If the queue is backed up with different models, batch your requests by model. Preloading
   (below) loads a model at the context your requests use, but no longer pins it, so the next
   swap may evict it again:
   ```bash
   curl -X POST http://localhost:11434/broker/preload \
     -H "Content-Type: application/json" \
     -d '{"model": "llama3.1:8b"}'
   ```
3. Reduce `proxy.queue_timeout_seconds` if you prefer fast failures over queueing
4. Scale to a larger GPU or reduce concurrent clients

### Priority not being applied

**Symptom:** Background requests are served before interactive ones.

**Cause:** Priority header not set by the client.

**Fix:** Set the priority header on requests:

```bash
curl http://localhost:11434/api/generate \
  -H "X-Broker-Priority: interactive" \
  -d '{"model": "llama3.1:8b", "prompt": "hello"}'
```

Valid tiers: `interactive` (100), `agent` (50), `pipeline` (25), `background` (10).

### Streaming not working (buffered responses)

**Symptom:** Response arrives all at once instead of streaming token by token.

**Cause:** A reverse proxy or middleware is buffering the response.

**Fix:**

1. If using nginx, add: `proxy_buffering off;`
2. If using Caddy, streaming works by default
3. Ensure `"stream": true` is set in the request body (Ollama defaults to streaming)
4. Check that BASTION is not behind a proxy that buffers Server-Sent Events

### "Request body too large" (413)

**Symptom:** A request with a large picture is refused. Or a chat with pictures works for a while, and then every new message fails.

**Cause:** The request is larger than `proxy.max_request_body_bytes` (default: 100 MB). Chat programs send all earlier pictures again with every turn.

**Fix:** Start a new chat, or raise the limit. BASTION holds a request in memory while it waits, so don't go higher than you need:

```yaml
proxy:
  max_request_body_bytes: 209715200   # 200 MB
```

## Authentication and Rate Limiting

### Auth failures (401 Unauthorized)

**Symptom:** Requests return `401 Unauthorized`.

**Cause:** Authentication is enabled but the request lacks a valid API key.

**Fix:** Set the `Authorization: Bearer <your-api-key>` header on every
request. BASTION does not support query-parameter authentication.

```bash
curl -H "Authorization: Bearer $API_KEY" http://localhost:11434/broker/status
```

1. Check `auth.api_keys` in your `broker.yaml` matches the key you are using
2. To disable auth: set `auth.enabled: false` in config

### `ollama` says that you need to be signed in

**Symptom:** `ollama run` says "You need to be signed in to Ollama to run Cloud models", or
`ollama list` says "something went wrong, please see the ollama server logs for details".

**Cause:** BASTION wants its key, and the `ollama` command has no way to send it. Your
Ollama account and Ollama's logs have nothing to do with it. With `auth.enabled`, BASTION
asks other machines for the key. With `auth.require_auth_loopback` as well, it also asks
programs on its own machine.

**Fix:** Use a program that can send a key. From another machine, an SSH tunnel works too,
unless `auth.require_auth_loopback` is on. See
[Security](security.md#using-bastion-from-another-machine).

### Rate limited (429 responses)

**Symptom:** Requests return `429 Too Many Requests`.

**Cause:** Per-IP rate limit exceeded.

**Fix:**

1. Wait and retry (the `Retry-After` header indicates how long)
2. Increase the limit in config:
   ```yaml
   rate_limit:
     enabled: true
     requests_per_minute: 120   # default is 60
     burst: 20                  # default is 10
   ```
3. To disable rate limiting: set `rate_limit.enabled: false`
4. Behind a reverse proxy, all callers share one limit until the proxy is in
   `rate_limit.trusted_proxies`. The lockout after wrong tokens, also a 429, is shared
   in the same way. If the proxy runs on the broker's machine, its callers also share
   the limit with the programs there, so strangers can cause a 429 for a local program.
   See [Security, step 3](security.md#list-the-proxy-in-trusted_proxies)

## Dashboard

### Dashboard won't launch

**Symptom:** `The dashboard needs one more package.`

**Cause:** The dashboard is an optional part of the package.

**Fix:**

```bash
pip install "bastion-broker[dashboard]"

# in a source checkout
pip install -e ".[dashboard]"
```

### Dashboard says "the broker wants a key"

**Cause:** The broker asks for a key: it runs on another machine, or `auth.require_auth_loopback` is on.

**Fix:** Give the dashboard the key. `bastion diagnose` takes it the same way.

```bash
bastion-dashboard --api-key-file ~/.config/bastion/token
```

The variable `BASTION_API_KEY` works too. `--api-key` takes the key itself, but then every user of the machine can read it in the process list.

### Desktop app: terminal flashes open then closes

**Symptom:** Double-clicking the BASTION Dashboard desktop entry opens a terminal
that vanishes instantly; running the dashboard from your shell works fine.

**Cause:** GUI `.desktop` launches do **not** load your shell's `~/.bashrc`, so
conda is never initialised and `python` may not be on PATH.

**Fix:** `scripts/launch_dashboard.sh` now auto-detects a conda env that has the
dashboard deps and, on failure, stays open and prints what to do. To pin a
specific env, set `BASTION_CONDA_ENV=<env>` — re-running
`scripts/install-desktop.sh` from the activated env bakes this into the launcher
automatically. See
[Deployment → Desktop Launcher](deployment.md#desktop-launcher).

## Persistence

### Persistence database errors

**Symptom:** Errors about SQLite database on startup.

**Cause:** Database file is corrupted or permissions are wrong.

**Fix:**

1. Check the database path: `~/.local/share/bastion/bastion.db`, or `/var/lib/bastion/bastion.db` with the system service
2. Verify permissions: `ls -la ~/.local/share/bastion/`
3. If corrupted, remove and let BASTION recreate:
   ```bash
   mv ~/.local/share/bastion/bastion.db ~/.local/share/bastion/bastion.db.bak
   ```
4. To disable persistence: set `persistence.enabled: false` in config

## Two-Port Mode

### Two-port mode not working

**Symptom:** Admin endpoints (`/broker/*`) not accessible on the admin port.

**Cause:** Admin port not configured or firewall blocking.

**Fix:**

1. Start with `--admin-port`:
   ```bash
   bastion --admin-port 9999
   ```
2. Or set in config:
   ```yaml
   server:
     admin_port: 9999
   ```
3. Verify: `curl http://localhost:9999/broker/status`
4. Check firewall allows the admin port
