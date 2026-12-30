# BASTION

![CI](https://github.com/cypwin/bastion/actions/workflows/ci.yml/badge.svg?event=push)
![PyPI](https://img.shields.io/pypi/v/bastion-broker)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)
![repo status: Active](https://www.repostatus.org/badges/latest/active.svg)

**One queue in front of one graphics card, for several programs that all want
to run local language models.**

BASTION is a proxy that sits on [Ollama](https://ollama.com)'s usual port. Your
programs keep talking to "Ollama", and most need no changes; [Limits](#limits)
names the exceptions. BASTION decides which request runs next, whether a model
fits, and how fast models may be swapped. When it can't read the card, it stops
sending work and says so.

Ollama has a queue of its own. BASTION adds priorities, a fixed memory budget and a
limit on swaps. It is built to keep a shared card steady, not to make it faster. It is
a personal project by one developer, tested on one machine.

![The BASTION dashboard: queue, loaded models, memory ledger and alerts](https://raw.githubusercontent.com/cypwin/bastion/main/docs/demo/dashboard-standard.png)

*The dashboard with staged figures: one model has no room, 23 requests wait, and the first
line says why.*

## Why it exists

I ran several coding agents and Python pipelines against one Ollama on an RTX
5090. When they asked for different models in quick succession, the machine
rebooted without warning. BASTION began as the brake for that.

**It did not end the story, and I can't tell you the cause.** This is what
happened, on one machine:

| When (2026) | What failed | What I added |
|---|---|---|
| February, March | Eight hard reboots in four days, while several models took turns on the card. Before the last three, almost every request forced a swap | A queue that groups requests by model, and a memory budget |
| June | A lock-up during a burst of swaps, with BASTION running | A hard limit on the swap rate that needs no sensor |
| August | A hard reboot while three loaded models shared the work. The last model load was more than 17 minutes earlier | Nothing at first |
| September | Five hard reboots, and twice the system lost contact with the card. One model was answering short requests back to back | Short rests under steady work, and a check that notices a missing card |

From June on BASTION was running each time, and its limits did not stop the
failures. None on record since June came during a burst of swaps. But six of the seven
September failures came within about 90 seconds of loading the model, three of them
right after a swap.

My tests say more about the kind of work than about the cause. Every failure in
September came under short requests back to back: a fixed introduction with a short new
text after it, an answer of 40 to 65 tokens, and the next request at once. With longer
answers the same model passed every run on record. It served 673 requests in 46 minutes,
and later ran for five minutes twice at normal clocks. The run with the clock locked
lower and the one through llama.cpp in December used long answers too, so neither says
much. A new cable, another socket on the power supply, a newer driver and a slower PCIe
link did not end the failures.

I believe the card is sound, and I suspect the way that model ran on CUDA. Against
that, the same model passed all those runs, and the August reboot came with three
others. NVIDIA's list of causes for a lost card names the PCIe link, the card and the
driver, and no program. The card was never replaced.

One open lead from outside is the power supply. Three owners of the same supply and card
say a different one ended their reboots. None of them put the old one back to check, a
test lab passed that model, and for other owners a new supply didn't help. I haven't
tried one.

So I can show what BASTION limits. I can't show that it ever prevented a crash. The
test still to do is those short requests again. The driver has changed since, so they
must first fail once more at normal clocks. Only then does it mean something if they
pass with a lower clock, through a separate build of llama.cpp, or with another power
supply. The details are in [Crash mitigation](https://github.com/cypwin/bastion/blob/main/docs/crash-prevention.md).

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
  embedding calls are translated into Ollama's own. Two newer routes don't go
  through it yet; see [Limits](#limits).
  ([ADR-013](https://github.com/cypwin/bastion/blob/main/docs/adrs/ADR-013-openai-route-translation.md))

The [decision records](https://github.com/cypwin/bastion/tree/main/docs/adrs/) say what was chosen, what it costs, and what
was turned down.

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

The [architecture guide](https://github.com/cypwin/bastion/blob/main/docs/architecture.md) has the full picture.

## Where it fits

Another tool may suit you better:

- **One person, one card:** [Ollama](https://ollama.com) alone. It queues requests and
  estimates whether a model fits beside the ones already loaded. A model too big for
  the card is split between the card and normal memory. `OLLAMA_MAX_LOADED_MODELS=1`
  stops models from crowding each other.
- **Many requests at once for one model:** [vLLM](https://github.com/vllm-project/vllm),
  or Ollama with `OLLAMA_NUM_PARALLEL` set. BASTION sends a model one request at a time.
- **llama.cpp or vLLM servers that start and stop on demand:**
  [llama-swap](https://github.com/mostlygeek/llama-swap). BASTION can't do that yet.
  When several models may run at once, llama-swap goes by the groups, sets or sizes you
  declare, not by what the card reports. llama.cpp's own server can also load and swap
  several models by itself.
- **Several machines:** [GPUStack](https://github.com/gpustack/gpustack) or
  [Ray Serve](https://docs.ray.io/en/latest/serve/index.html).

BASTION is for several programs that share one card through Ollama. Choose it if you
want a fixed memory budget, a limit on swaps, and no new work while the card can't be
read, all without changing those programs. A program that should go first or wait can
say so with one header.

Other projects queue work for a shared card too. Each of these small ones does something
that BASTION doesn't:

| Project | What it does that BASTION doesn't |
|---|---|
| [gpuq](https://github.com/spunwave/gpuq) | Holds requests for Ollama, llama.cpp, vLLM, llama-swap and ComfyUI, on NVIDIA and AMD cards |
| [Berth](https://github.com/T-Crypt/berth) | Gives the card to one program at a time, for a minimum turn if you set one |
| [ollama-gpu-scheduler](https://github.com/keuranos/ollama-gpu-scheduler) | Can stand in front of several Ollama servers |
| [gpu-queue](https://github.com/amih/gpu-queue) | Puts ComfyUI and command-line tools in the same line as Ollama |
| [ollama_smart_proxy](https://github.com/lasdem/ollama_smart_proxy) | Makes a big swap wait longer than a small one |

The first four also look at the card's memory before they start work. Without a
reading, gpuq holds back jobs with a declared size, and ollama-gpu-scheduler starts no
new load.

Others slow swaps in their own way. Berth has the minimum turn.
[vram-governor](https://github.com/Someone0070/vram-governor) keeps a model for a
minimum time after loading it.
[local-agent-swap](https://github.com/TimOverkamp/local-agent-swap) and
[llama-proxy](https://github.com/elmapache1620/llama-proxy) have a cooldown for each
model, and [lschedaemon](https://github.com/MichaelHultquist/lschedaemon) has limits
against swapping back and forth.

Two things were not found on any of these pages, or on llama-swap's: a limit on swaps
per minute over all models, and rests for the card under steady work. An AI tool read
the pages for me in December 2026. None of the programs was run.

**Where it is going:** one door to the card for any model server, with llama.cpp
first. Nothing of it is built yet.

## Limits

- **One machine.** Every measurement and every stability claim comes from one RTX
  5090. The thresholds come from there. Your card may need others.
- **No published benchmark.** Don't read speed or stability figures into this
  repository.
- **A model must fit the memory budget.** The budget is the card's memory less
  `headroom_gb`, 6 GB by default. Ollama alone would run a bigger model partly from
  normal memory. BASTION refuses it with a 503. To allow the split, declare the model
  in the config with a `vram_gb` that fits.
- **One request at a time for each model,** whatever `OLLAMA_NUM_PARALLEL` says. Two
  loaded models can answer side by side. But while a model that has just been loaded
  gives its first answer, all other requests wait. So does everyone behind an agent's
  batch that began with a load.
- **4,096 tokens of context,** unless the request or your config names another size.
  That holds even if the model file or Ollama's own settings say more, and Ollama cuts
  a longer prompt without an error. For long texts and agents, raise the model's
  `default_num_ctx`. It then needs more memory. `bastion --validate` names the models
  that get less than their own size. The setting does not reach the routes in the next
  point; for those, set `num_ctx` in the model file.
- **Some routes skip the queue:** the old `/api/embeddings`, and every `/v1` route that
  runs a model other than chat, completions and embeddings. Examples are `/v1/messages`,
  `/v1/responses` and Ollama's audio routes. They are forwarded, streams included,
  unless the card can't be read, is too hot or is over its power limit. A setting
  refuses the `/v1` ones instead.
- **One NVIDIA card, on Linux.** Without a card, BASTION starts, but it assumes 8 GB and
  refuses all but the smallest models until you set a size. Nothing watches the hardware
  then. With several cards it watches only one, the first unless you
  [name another](https://github.com/cypwin/bastion/blob/main/docs/configuration.md#several-cards),
  and Ollama should use only that one too.
- **Ollama only**, for now.
- **One developer.** No outside security audit and no support promise.

What is wrong in the present version, and what you can do about it, is under
[Known issues](https://github.com/cypwin/bastion/blob/main/KNOWN_ISSUES.md).

## Try it

You need Linux, Python 3.11+, Ollama and an NVIDIA card.

**First, without changing anything.** BASTION listens on a spare port, and your Ollama
stays where it is:

```bash
python3 -m venv ~/bastion-try
~/bastion-try/bin/pip install bastion-broker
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
[Troubleshooting](https://github.com/cypwin/bastion/blob/main/docs/troubleshooting.md)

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
- **AI assistance:** parts of this project were written with AI tools and
  reviewed by a person.
- **The name:** the package is `bastion-broker`, the command is `bastion`. It has
  nothing to do with the 2011 game or with SSH bastion hosts.

MIT License. See [LICENSE](https://github.com/cypwin/bastion/blob/main/LICENSE).
