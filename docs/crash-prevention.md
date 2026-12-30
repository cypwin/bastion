# Crash Mitigation: observed reboots, and what BASTION does about them

> **Read this first: one machine, and the cause is not known.** Everything here was seen on a single
> workstation with one RTX 5090 (32 GB). Hard reboots came first while several models took turns on the
> card. BASTION got its hard limit on swaps in June 2026, and no failure on record since then came during a
> burst of swaps. Failures did come back in August and September 2026, with BASTION running. Most of them
> came within two minutes of loading one model. There was no controlled comparison and no second machine.
> Treat the numbers below as what one machine did, not as limits for yours.
>
> **Ollama version.** The version in use when the reboots were first seen was not recorded. The September
> failures were with `qwen3.8:27b`, which Ollama has supported since version 0.32.12 (14 August 2026), so that
> version or a later one was probably running. The operator reported 0.33.3 on 11 November 2026.

## What failed

### February to June: models taking turns

Eight hard reboots came between 27 February and 2 March 2026, while several models took turns on the
card. For the first five, Ollama could keep three models loaded. The notes from those days give no
count of swaps for them, and suppose that there were few. For the last three, Ollama was limited to one
loaded model, so almost every request forced a swap. The notes put those reboots at about the 60th swap,
four to six minutes after the start. That figure seems to be worked out from the size of the batch, so
this page gives no rate at which trouble begins.

The same notes mention a click before each reboot, and a burn-in at the full 600 W that passed without
errors. They give no date or length for the burn-in.

On 26 June the machine locked up during a burst of swaps, with BASTION running. BASTION slowed
swaps down at that time, but it had no hard limit.

### August and September: no burst of swaps, often soon after a load

| When (2026) | What the card was doing | Unbroken work before it | What happened |
|---|---|---|---|
| 28 August, 16:47 | Three loaded models shared the work, two at a time. The last model load was more than 17 minutes earlier | not logged | Hard reboot |
| 6 September, 23:09 | Short answers, about 51 seconds after a swap | not logged | Hard reboot |
| 7 September, 01:06 | Short answers, 20 to 35 seconds after a swap | not logged | Hard reboot |
| 7 September, 09:41 | Short answers, about 37 of them since the model was loaded | not logged | Hard reboot |
| 8 September, 16:10 | Short answers, about 40 seconds after a swap | 32 seconds | Hard reboot |
| 8 September, 17:35 | Short answers, about 25 seconds after the model was loaded onto an empty card | 8 seconds | The card was lost |
| 8 September, 19:39 | Short answers from a model that had sat idle on the card for almost half an hour | 4 seconds | The card was lost |
| 9 September, 02:45 | Short answers, about 90 seconds after the model was loaded onto an empty card | 90 seconds | Hard reboot |

The figures for unbroken work come from a log of the card's power, one reading a second. It has
readings for four of the failures.

"Hard reboot" means that the machine cut out and started again, with no error in any log. "The
card was lost" means that it dropped off the PCIe bus. `nvidia-smi` then printed `Unknown Error`,
and the kernel logged `Xid 79`, NVIDIA's code for a card that the driver can no longer reach. The
machine did not reboot by itself in those two cases: the script that logged the card went on for
almost five minutes after the first and three after the second.

All seven September failures have the model and the kind of work in common. `qwen3.8:27b` got a prompt
of about 650 to 700 tokens. Some 590 of them were the same each time and stayed in the server's cache,
so only about 55 to 110 were new. It gave a JSON answer of about 40 to 65 tokens and got the next prompt
at once. A call took about a second or less. The token counts are from the server's log, saved for three
of the seven. This page calls it the short-request work. Where the card was being logged, it drew mostly
350 to 430 W under a limit of 425 W, at 40 to 54 °C.

### Which runs passed

| When (2026) | Model and work | Result |
|---|---|---|
| 6 September, 20:04 | `qwen3.8:27b`, 673 calls in 46 minutes, prompts that also changed only at the end, JSON answers of about 150 tokens | Passed, two hours before the first reboot |
| 7 September, morning | `qwen3.8:27b`, loaded ten times, 45 seconds apart, one short call each | Passed |
| 8 September, 19:05 | No model: matrix multiplication, 421 W for 90 seconds | Passed |
| 8 September, 22:37 | A mixture-of-experts model, five minutes of calls of about 0.9 seconds, one fixed prompt, up to 386 W | Passed |
| 8 September, 23:20 | `qwen3.8:27b`, clock locked at 1500 MHz, five minutes of 256-token answers to one fixed prompt, up to 262 W | Passed |
| 9 September, 01:32 and 02:09 | `qwen3.8:27b`, normal clocks, the same 256-token answers, five minutes each, 416 W on average | Passed twice |
| 10 September | The short-request work, but with the mixture-of-experts model and the clock locked near 1480 MHz, up to 162 W | Passed, under two minutes |
| 17 December | `qwen3.8:27b` through a CUDA build of llama.cpp, three answers of 2,332 to 6,293 tokens | Passed, about three minutes |

No run of the short-request work with `qwen3.8:27b` is on record as finishing.

### What was changed without ending the failures

- The UPS was bypassed.
- The power supply was switched to a single 12 V rail.
- The power cable was reseated, then replaced and plugged into another socket of the power supply.
- The driver went from 580.126.20 to 580.178.04. The card was lost again, and the last reboot came
  on the newer driver.
- Ollama was updated on the evening of 8 September. The version was not noted.
- The card was reseated and its link set from PCIe 5 to PCIe 4. No lost card is on record after
  that, but the reboot of 9 September is.

### What the runs show, and what they don't

- **With this model, the clock lock was never tried on the short-request work.** Its run used long
  answers. Two hours later, with the card reseated and the link slower, those passed at normal clocks
  as well. So the run can't show that a lower clock helps.
- **The llama.cpp run does not clear or accuse Ollama.** It gave three long answers, and long answers
  had passed through Ollama too. The driver had changed the day before. Nobody noted the clock, but
  70 tokens a second is too fast for the 1500 MHz lock, which gave about 40.
- **The night of 9 September comes closest to a comparison.** Card, driver, link, power limit and
  model stayed the same. Long answers passed twice. Half an hour later, short ones ended in a reboot
  after 90 seconds. That is two passes against one failure on one machine. It points at the shape of
  the work and does not say which part gives way.
- **What it is about the work is open.** The mixture-of-experts model had short calls too, at lower
  power and with one fixed prompt, and passed. The 673 calls of 6 September had the same kind of prompts
  and JSON answers, only longer ones, and passed.

The maintainer believes the card is sound and suspects the way this model ran on CUDA. Against that
stand the runs above that passed with the same model, and the August reboot, which came with three
others. [NVIDIA's list](https://docs.nvidia.com/deploy/xid-errors/analyzing-xid-catalog.html) names
the PCIe link, the card and the driver as possible causes of `Xid 79`, and no program. The card was
not replaced. The power supply, the card, the board, the driver and the software are all still
possible.

### What other owners report

Other owners lost an RTX 5090 while it ran language models, with llama.cpp, vLLM and other programs
and on several driver versions
([one thread](https://forums.developer.nvidia.com/t/rtx-pro-6000-blackwell-rtx-5090-xid-79-fallen-off-the-bus-7-events-no-precursor/385851),
[another](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1495)). None of the reports read
for this page confirms a cause. A lower power or clock limit helped some of them and failed for
about as many. If your machine does the same, update the NVIDIA driver, check the power cable and
the power supply, and try a lower limit while you look for the cause.

**One open lead.** Three owners of an RTX 5090 with the same model of power supply as this machine
report in [one thread](https://forums.developer.nvidia.com/t/rtx-5090-fe-hard-system-crash-under-cuda-lora-load-xid-119-gsp-timeout-linux-mint/354867)
that the whole computer cuts out under CUDA work. Each says that a different supply ended it. These
are their own accounts. None of them put the old supply back to see the fault return, and none says
how long the new one was tested. For several other owners a new supply did not end the failures, one of
them in the first thread above. A [test lab](https://www.cybenetics.com/evaluations/psus/2952/) passed
that model on fast load steps. The click in the spring notes would fit a protection circuit that trips;
the September notes mention none. No other supply has been tried on this machine.

### The test still to be done

The short-request work has to run again, with the same requests each time. The driver has changed since
the last failure, so the work must first be shown to fail again at normal clocks. Without that, a pass
means nothing. Then it runs with the clock locked, through a separate llama.cpp build, and with another
power supply. Since version 0.30 Ollama runs such models through llama.cpp's own server, and the lines
saved from its log on 7 September are that server's. So the llama.cpp step compares two builds and their
settings. It can separate the software from the machine. It can't name the part.

## Memory-mapped loading: the first guess

The first guess, in March 2026, was that the way Ollama reads a model file plays a part. There are
two ways:

- **mmap (memory-mapped)**: Map the model file into virtual address space. The system reads pages from
  disk into main memory as they are touched, and they are copied from there to the card.
- **Direct read**: Read the model file piece by piece into buffers in main memory and copy each piece
  to the card.

Both ways copy the model to the card over PCIe. The guess was that mapped loads in quick succession
cause swings in power that trip a protection somewhere. Nobody has measured that, and no test here
compared the two ways. BASTION turns mapping off by default, and the failures since June came anyway.

When a request leaves `use_mmap` unset, Ollama normally loads with mmap on a separate graphics card
under Linux. It turns mmap off by itself when free main memory is short. Before version 0.30, models
on Ollama's own engine did not use mmap
([Ollama issue 12615](https://github.com/ollama/ollama/issues/12615), October 2025). Since 0.30 Ollama
runs GGUF models through llama.cpp's server, and on a separate graphics card `use_mmap: false` turns
mapping off there.

Ollama has no `OLLAMA_` setting for this. The documented way is the `use_mmap` option in each request.
Its source also accepts `use_mmap` as a Modelfile parameter, and recent versions pass llama.cpp's own
`LLAMA_ARG_LOAD_MODE` variable through. Neither has been tried here.

## What BASTION does

The first four act on model loads and swaps, the other two on steady work and on a card that can't be
read. Each is a description of what the code does. Whether they *prevent* crashes on any hardware is
untested.

All but the last apply to requests that go through the queue. Some routes skip it, such as
`/v1/messages`, `/v1/responses` and `/api/embeddings`. Ollama loads the models for those by itself; see
[Limits](../README.md#limits).

### 1. use_mmap:false Injection

A request that does not already specify `use_mmap` gets `use_mmap: false` in its `options`; a client that sets `use_mmap` itself is left as it is. This covers `/api/generate`, `/api/chat`, `/api/embed` and the `/v1` routes that are translated into them, the agent interface (`/a2a/*`) and both preload routes. Setting `request_overrides.use_mmap: true` turns it off everywhere.

With mmap off, the file is read with ordinary reads and sent in small chunks, instead of being paged in from disk while it is copied. Whether that makes the power draw smoother has not been measured.

### 2. VRAM Budget Enforcement

The budget is `gpu.total_vram_gb`, less `gpu.headroom_gb` or `gpu.hardware_margin_gb` (whichever is larger), less `gpu.non_ollama_reserve_gb`. Memory is booked before a model loads:

- **Reserve**: The check and the booking happen in one step, so two loads can't both count on the same free space.
- **Confirm**: The booking stands once the load has succeeded. After that it follows the size that Ollama reports, but only upwards. That figure can be far too low, so the booking never goes below the declared size or, for a model without one, below the size of its file. A file larger than the whole budget is the exception: Ollama runs such a model partly from normal memory.
- **Release**: A load that fails or takes too long gives its booking back.

BASTION also asks the card itself how much memory is free. A model larger than the whole budget is refused.

### 3. One Load at a Time

The scheduler starts one model load at a time. A model that is answering is not unloaded.

The queue groups requests by model, so a mixed batch needs fewer swaps.

Ollama also drops models by itself, when a `keep_alive` runs out or the server is restarted. So BASTION asks Ollama again right before it sends work to a loaded model. If the model is gone, the request counts as a swap like any other.

Two kinds of load get past this. They are not checked for room, not spaced and not counted:

- **A loaded model that is asked for with other load options.** Ollama loads a model again when a request asks for another `num_ctx` than the model was loaded with, or for another load option such as `num_gpu`. BASTION sees that the model is loaded and sends the request on. A request on a queued route gets `default_num_ctx` when it names no size. The agent interface adds none to a prompt, so an agent and another program can cause such loads in turn. Let everything that shares a model send the same load options.
- **A request on a route that skips the queue,** such as `/v1/messages`, `/v1/responses` and `/api/embeddings`. BASTION looks only at whether the card can be read and is within its limits for heat and power. If the model is not loaded, Ollama then loads it, right after another load if need be. Use `/api/embed` instead of `/api/embeddings`. `proxy.openai_unscheduled: refuse` closes the `/v1` ones. With `proxy.openai_translation: false`, every `/v1` route skips the queue.

### 4. A Limit on the Swap Rate

The swap brake counts BASTION's own model loads, so it works when every sensor is
dark. By default it keeps 8 seconds between two loads. Over time it allows about 2.5
swaps a minute, when each has to unload another model first. When they still come too
fast, it stops swaps for a while and lets one through to test. The settings are under
`scheduler.swap_brake`. The defaults are a cautious guess; no test has shown that they
are safe. Switching between two models that are both loaded needs no load, so the brake
does not apply.

The brake came after the lock-up of June 2026. There is an older pause as well,
`scheduler.cooldown_seconds`. It starts when a load is over, its first answer included,
and the next load waits for its end, a preload by hand too. It grows with the number of
loads in the last minute, and BASTION logs each change of level:

| Level | Loads in the last minute | Pause |
|---|---|---|
| normal | fewer than 4 | 2 seconds |
| warn | 4 or 5 | 5 seconds |
| critical | 6 or more | 10 seconds |

A higher `cooldown_seconds` holds at every level. Of this pause and the brake's 8 seconds,
the longer one counts. The pause also holds when the brake is switched off. Up to
version 0.6.0 it was shown and logged, but it held no load back.

### 5. Short Rests Under Steady Work

After 30 seconds of steady work, or 15 near the card's power limit, the strain
governor holds back new requests for half a second in every 20. Longer rests are off
until you turn them on ([settings](configuration.md#schedulerstrain_governor),
[ADR-012](adrs/ADR-012-gpu-strain-governor.md)). An agent's batch takes the same rests
between its prompts.

It has not been tested against the short-request work. In two of the four failures with
a log of the card, the work had gone on for less than 10 seconds, which is too short
for a rest. If sudden steps in power are what sets the failures off, each rest adds one.

### 6. A Check That the Card Is There

New work stops when the card can't be read. See
[below](#a-card-that-cant-be-read).

## Monitoring: What to Watch

BASTION exposes several signals relevant to stability:

### nvidia-smi Timeout
The GPU lockup detector runs `nvidia-smi` every 10 seconds, with a 5-second timeout by default. A timeout suggests that the GPU driver is stuck. Three failures in a row make the scheduler stop new work.

### A Card That Can't Be Read
While requests wait, the scheduler reads the card about once a second, and again right before it loads a model. Two failed readings in a row, at least a second apart, pause all new work, and one is enough to refuse a model load. `/broker/status` then shows `gpu_state: "unknown"` with the cause in `gpu_state_reason`, and `gpu_is_safe: null`. Work resumes on the first good reading. To run without readings, resume by hand (`POST /broker/resume`) or set `gpu.hardware_gate_fail_mode: open`. See [ADR-014](adrs/ADR-014-unreadable-gpu-is-unknown.md).

### Swap Rate
The `/broker/status` endpoint reports `total_model_swaps`. If it climbs steadily, two or more models are taking turns, and grouping the work by model helps. For an alert, use the Prometheus metric `bastion_model_swap_total`. It also counts unloads, under the reason `eviction`.

### VRAM Utilization
Compare `gpu.vram_used_mb` in `/broker/status` with the budget there, `max_vram_gb`. The closer the loaded models come to it, the more often one has to go before another can load.

### GPU Temperature
Heat played no visible part in September: the card was at 40 to 54 °C in every failure for which it was logged. The scheduler still holds new work while the temperature is over `gpu.max_temperature_c`, and requests that skip the queue are refused.

### Circuit Breaker State
A circuit breaker in `open` state means Ollama is unreachable. Requests during this period are fast-failed with 503 rather than piling up in the queue. It closes as soon as Ollama answers BASTION's own question, which is asked about once a second. After `recovery_timeout` the breaker is `half-open` and lets requests through: the first answer closes it, the first failure opens it again.

The same 503 comes when nothing has listened on Ollama's address for more than 5 seconds, also before the breaker opens. Requests that already wait in the queue get it too, and an agent's (A2A) task fails with the same text. The few seconds are for an Ollama that starts together with BASTION, or restarts.

## Summary

One RTX 5090 workstation rebooted while several models took turns on the card, and
again later, with BASTION running, while one model answered short requests without a
pause. Twice the card was lost. No failure on record since the hard swap limit of
June 2026 came during a burst of swaps, but most of the later ones came within two
minutes of a single load. The cause is not known.

BASTION's response is to limit what it can. For requests that go through its queue: no
memory-mapped loading unless a client asks for it, a memory budget, one load at a time, a
limit on the swap rate, and short rests under steady work. For everything that runs a
model: no new work while the card can't be read. Whether any of this prevents a crash is
what a before-and-after test would have to show.
