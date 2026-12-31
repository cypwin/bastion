# BASTION

![CI](https://github.com/cypwin/bastion/actions/workflows/ci.yml/badge.svg?event=push)
![PyPI](https://img.shields.io/pypi/v/bastion-broker)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)
![repo status: Active](https://www.repostatus.org/badges/latest/active.svg)

**One queue in front of one graphics card, for several programs that all want
to run local language models.**

BASTION is a proxy that sits on [Ollama](https://ollama.com)'s usual port. Your programs
keep talking to "Ollama", and most need no changes; [Defaults](#defaults-you-can-change)
and [Limits](#limits) name the exceptions. BASTION decides which request runs next,
whether a model fits, and how often one model may replace another on the card (a swap).
When it can't read the card, it stops sending work and says so.

**It is for you if several programs share one card through Ollama,** and you want
priorities, a fixed memory budget and a limit on swaps. It is built to keep a shared card
steady, not to make it faster. It is a personal project by one developer, tested on one
machine.

![The BASTION dashboard: queue, loaded models, memory ledger and alerts](https://raw.githubusercontent.com/cypwin/bastion/main/docs/demo/dashboard-standard.png)

*The dashboard with staged figures: one model has no room, 23 requests wait, and the first
line says why.*

## Why it exists

I ran several coding agents and Python pipelines against one Ollama on an RTX 5090. When
several models took turns on the card, the machine rebooted without warning. BASTION began
as the brake for that.

**It did not end the story, and I can't tell you the cause.** In June 2026 the machine
locked up during a burst of swaps with BASTION running, so BASTION got a hard limit on
them. No failure on record since came during such a burst. But hard reboots came back in
August and September, still with BASTION running. Most came within two minutes of loading
one model, while it answered short requests back to back.

So I can show what BASTION limits. I can't show that it ever prevented a crash.
[Crash mitigation](https://github.com/cypwin/bastion/blob/main/docs/crash-prevention.md)
has every failure, the runs that passed, and the test still to do.

## Try it

You need Linux, Python 3.11+, Ollama and an NVIDIA card.

**First, without changing anything.** BASTION listens on a spare port, and your Ollama
stays where it is:

```bash
python3 -m venv ~/bastion-try
~/bastion-try/bin/pip install bastion-broker

BASTION_CONFIG_DIR=~/bastion-try/config \
BASTION_DATA_DIR=~/bastion-try/data \
~/bastion-try/bin/bastion --port 11500 --ollama-port 11434
```

In another terminal, name a model you have:

```bash
OLLAMA_HOST=127.0.0.1:11500 ollama run llama3.1:8b "Hello"
```

BASTION keeps 6 GB of the card free by default. If your card has 16 GB or less, set a
smaller figure first: `headroom_gb: 4` for 16 GB, `3` for 12 GB, and `2` together with
`hardware_margin_gb: 1` for 8 GB. The
[getting started guide](https://github.com/cypwin/bastion/blob/main/docs/getting-started.md#try-it-first-without-changing-anything)
says where to put it, and how to remove everything again.

**Then for real.** BASTION takes Ollama's port and Ollama moves over by one, so your
programs go through the queue:

```bash
python3 -m venv ~/bastion-env && source ~/bastion-env/bin/activate
pip install bastion-broker

sudo mkdir -p /etc/systemd/system/ollama.service.d/
printf '[Service]\nEnvironment="OLLAMA_HOST=127.0.0.1:11435"\n' |
  sudo tee /etc/systemd/system/ollama.service.d/zz-bastion-port.conf
sudo systemctl daemon-reload && sudo systemctl restart ollama

bastion --init-config
bastion --detect-models
bastion --validate
bastion
```

The last four lines write `~/.config/bastion/broker.yaml`, print your models to paste into
it, say what would go wrong, and start BASTION on 127.0.0.1:11434. Then use Ollama as
before. Run the `source` line again in every new terminal.

While BASTION is not running, nothing answers on port 11434, and your programs can't reach
Ollama. The [getting started guide](https://github.com/cypwin/bastion/blob/main/docs/getting-started.md) goes step by step. It shows
how to run BASTION as a service and
[how to go back](https://github.com/cypwin/bastion/blob/main/docs/getting-started.md#going-back).

For the dashboard, `pip install "bastion-broker[dashboard]"` and run `bastion-dashboard`.
When the machine is slow, `bastion diagnose` shows what uses the CPU and RAM, and why.

## How it works

```
  ollama run · coding agents · Python scripts · curl
                       │
                       │  port 11434, as before
                       ▼
  ┌──────────────────────────────────────────────────┐
  │ BASTION                                          │
  │   queue       one line per model, by priority    │
  │   budget      does this model fit right now?     │
  │   brakes      swap rate · rests · heat and power │
  │   status      dashboard · /broker/* · Prometheus │
  └──────────────────────────────────────────────────┘
                       │
                       │  port 11435
                       ▼
                    Ollama ──── one NVIDIA card
```

1. A request joins the line for its model. Requests for the loaded model go
   first, which saves swaps. Waiting raises a request's priority, but a model that
   is kept busy can still hold up a swap.
2. Before a model loads, BASTION books its memory. The budget keeps a safety
   margin. How much to leave for other programs is a setting.
3. Queued requests load one model at a time. If swaps come too fast, new ones wait.
4. Answers stream straight through, without being held back.

A program that should go first, or wait, says so with the header
[`X-Broker-Priority`](https://github.com/cypwin/bastion/blob/main/docs/api.md#headers),
from `interactive` down to `background`. The
[architecture guide](https://github.com/cypwin/bastion/blob/main/docs/architecture.md) has the full picture.

## Defaults you can change

BASTION starts careful. Each of these is a setting in `~/.config/bastion/broker.yaml`:

| Out of the box | To change it |
|---|---|
| A request that names no context size gets 4,096 tokens, even if the model file or Ollama's settings say more. **Ollama cuts a longer prompt without an error** | `default_num_ctx`, for each model |
| 6 GB of the card stay free as a safety margin | `gpu.headroom_gb`: 4 for a 16 GB card, 3 for 12 GB. For other programs on the card, add `gpu.non_ollama_reserve_gb` |
| A model bigger than the rest of the card is refused, not run half from normal memory | Give it a `vram_gb` that fits, and Ollama splits it |
| Three models may answer at the same time | `scheduler.max_concurrent_dispatches` |
| Model loads are at least 8 seconds apart, and fewer when many come in a row | `min_spacing_seconds` and `refill_per_minute`, under `scheduler.swap_brake` |
| No new work above 83 °C, or above the card's own power limit | `gpu.max_temperature_c`, `gpu.max_power_watts` |
| Half a second of rest about every 20 seconds under steady work | `scheduler.strain_governor` |
| A request waits up to five minutes for its turn, then it gets a 504 | `proxy.queue_timeout_seconds` |
| Only programs on this machine can connect | `server.host`, together with `auth.enabled` |

For example, more context for one model. It needs more memory then, so raise both:

```yaml
models:
  "llama3.1:8b":
    default_num_ctx: 16384
    vram_gb: 8             # an estimate; nvidia-smi shows what it really takes
```

Then run `bastion --validate` and restart BASTION. `--validate` also names the models whose
model file asks for more context than they get. The
[configuration guide](https://github.com/cypwin/bastion/blob/main/docs/configuration.md#the-ten-settings-people-change)
starts with the ten settings that people change, and has all the others.

## Limits

These stay, whatever you set:

- **One request at a time for each model,** whatever `OLLAMA_NUM_PARALLEL` says. And while a
  model that has just been loaded gives its first answer, all other requests wait.
- **Some routes skip the queue:** the old `/api/embeddings`, and every `/v1` route that runs
  a model other than chat, completions and embeddings, such as `/v1/messages` and
  `/v1/responses`. They still work, unless the card can't be read, is too hot or is over its
  power limit. But they have no place in line and no booking, and `default_num_ctx` does not
  reach them: set `num_ctx` in the model file. If you would rather refuse the `/v1` ones, set
  `proxy.openai_unscheduled: refuse`.
- **One NVIDIA card, on Linux.** With several cards, BASTION looks after
  [the one you name](https://github.com/cypwin/bastion/blob/main/docs/configuration.md#several-cards).
- **Ollama only, for now.** The aim is one door to the card for any model server, with
  llama.cpp first. Nothing of that is built yet.
- **One machine, one developer.** The defaults were chosen on one RTX 5090, as cautious
  guesses. Your card may need others. There is no published benchmark, no outside security
  audit and no support promise.

What is wrong in the present version, and what you can do about it, is under
[Known issues](https://github.com/cypwin/bastion/blob/main/KNOWN_ISSUES.md).

## When another tool fits better

- **One person, one card:** Ollama alone. It queues requests, and it splits a model that is
  too big between the card and normal memory.
- **Many requests at once for one model:** [vLLM](https://github.com/vllm-project/vllm),
  or Ollama with `OLLAMA_NUM_PARALLEL` set.
- **llama.cpp or vLLM servers that start and stop on demand:**
  [llama-swap](https://github.com/mostlygeek/llama-swap).
- **Several machines:** [GPUStack](https://github.com/gpustack/gpustack) or
  [Ray Serve](https://docs.ray.io/en/latest/serve/index.html).

Several small projects also queue work for one shared card.
[Other tools](https://github.com/cypwin/bastion/blob/main/docs/other-tools.md) lists the ones I know of.

## Security

BASTION is for one machine or a trusted network, not the open internet.

- It listens on this machine only. It refuses to start on any other address until
  you turn on authentication.
- Ollama has no login of its own, so any local program can delete or replace a
  model. A token closes that on BASTION's port, together with the restart, drain and
  brake controls. It is off by default, and `bastion --validate` tells you so.
  Ollama's own port needs a firewall rule.
- There is no built-in TLS. Put a reverse proxy in front for remote use.

Report a vulnerability through a
[private advisory](https://github.com/cypwin/bastion/security/advisories/new).
The [security guide](https://github.com/cypwin/bastion/blob/main/docs/security.md) has the full model.

## What is worth reading in the code

- **A failed reading is not a safe one.** `nvidia-smi` used to fail into an empty
  status, which exceeds no limit, so the scheduler took it for safe. Now the
  answer can also be "unknown", and unknown stops new work.
  ([ADR-014](https://github.com/cypwin/bastion/blob/main/docs/adrs/ADR-014-unreadable-gpu-is-unknown.md),
  [`health.py`](https://github.com/cypwin/bastion/blob/main/src/bastion/health.py))
- **Memory is booked before a model loads.** The check and the booking happen in
  one step, so two loads can't both see the same free space.
  ([`vram.py`](https://github.com/cypwin/bastion/blob/main/src/bastion/vram.py))
- **The swap brake counts its own swaps.** It works when every sensor is dark,
  because it doesn't use one. ([`swapbrake.py`](https://github.com/cypwin/bastion/blob/main/src/bastion/swapbrake.py))
- **Security checks are tested where they act.** A review got past the token check
  with an oddly encoded address, while every unit test passed. The tests now look
  at the request that leaves the proxy.
  ([`management_gate.py`](https://github.com/cypwin/bastion/blob/main/src/bastion/management_gate.py),
  [its tests](https://github.com/cypwin/bastion/blob/main/tests/test_management_gate_wire.py))
- **OpenAI-style requests go through the same queue.** Chat, completion and
  embedding calls are translated into Ollama's own. The other `/v1` routes don't
  go through it yet; see [Limits](#limits).
  ([ADR-013](https://github.com/cypwin/bastion/blob/main/docs/adrs/ADR-013-openai-route-translation.md))

The [decision records](https://github.com/cypwin/bastion/tree/main/docs/adrs/) say what was chosen, what it costs, and what
was turned down.

## Documentation

[Getting started](https://github.com/cypwin/bastion/blob/main/docs/getting-started.md) ·
[Configuration](https://github.com/cypwin/bastion/blob/main/docs/configuration.md) ·
[Architecture](https://github.com/cypwin/bastion/blob/main/docs/architecture.md) ·
[Decision records](https://github.com/cypwin/bastion/tree/main/docs/adrs/) ·
[Crash mitigation](https://github.com/cypwin/bastion/blob/main/docs/crash-prevention.md) ·
[API](https://github.com/cypwin/bastion/blob/main/docs/api.md) ·
[Hardware](https://github.com/cypwin/bastion/blob/main/docs/hardware-guide.md) ·
[Security](https://github.com/cypwin/bastion/blob/main/docs/security.md) ·
[Operations](https://github.com/cypwin/bastion/blob/main/docs/operations.md) ·
[Deployment](https://github.com/cypwin/bastion/blob/main/docs/deployment.md) ·
[Troubleshooting](https://github.com/cypwin/bastion/blob/main/docs/troubleshooting.md) ·
[Other tools](https://github.com/cypwin/bastion/blob/main/docs/other-tools.md)

Optional parts install as extras: `dashboard`, `metrics` (Prometheus) and
`persistence` (SQLite). The interface for other agents (A2A) needs no extra; it is
off until you set `a2a.enabled: true`.

## About this project

- **Status:** active, beta. Settings and admin routes may still change between
  versions; the [changelog](https://github.com/cypwin/bastion/blob/main/CHANGELOG.md) says how.
- **Help:** GitHub Issues, as time allows. Please include `bastion --version`,
  your card and driver, and how to reproduce the problem.
- **Contributing:** small, focused pull requests are welcome. See
  [CONTRIBUTING.md](https://github.com/cypwin/bastion/blob/main/CONTRIBUTING.md).
- **AI assistance:** most of the code and documentation is written with AI tools. I decide
  what goes in.
- **The name:** the package is `bastion-broker`, the command is `bastion`. It has
  nothing to do with the 2011 game or with SSH bastion hosts.

MIT License. See [LICENSE](https://github.com/cypwin/bastion/blob/main/LICENSE).
