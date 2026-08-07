# Demo capture

The README's Demo section ships stills as of 0.6.0 —
`docs/demo/dashboard-{standard,full,compact,help}.png`, captured against a live
broker under `generate_load.py`. A looping GIF is still the better artifact for
showing a swap actually happening. This directory holds both recipes so either
renders the same way every time.

Raw captures dropped in `docs/demo/` as `Screenshot*.png` are gitignored, so
iterating on the TUI cannot sweep megabytes of unnamed stills into history;
rename a capture deliberately (`dashboard-*.png`) to commit it, and check the
bottom edge for other windows bleeding through before you do.

## What ships

- `capture_screenshots.py` — drives the dashboard against a **live** broker via
  Textual's test pilot and writes SVG (plus PNG) stills to `docs/demo/`.
  No extra system tooling required.
- `dashboard.tape` — a [VHS](https://github.com/charmbracelet/vhs) tape that
  drives the dashboard against a **live** broker and renders
  `docs/demo/dashboard.gif`. Motion, at the cost of a Go toolchain install.

Stills are the low-friction path; the tape is still the better artifact for
showing a model swap actually happening.

## Stills (no install needed)

```bash
python scripts/demo/capture_screenshots.py --outdir docs/demo
```

Run it **on the broker host** — a sandboxed session cannot reach the proxy
socket. The script refuses to run when no broker answers, by design: a capture
taken without one would be exactly the staged image this project declines to
ship. Flags: `--layouts compact,standard,full`, `--settle` (seconds to let
panels populate), `--width/--height`, `--no-png`.

Embed with **absolute** raw.githubusercontent URLs, not relative paths —
PyPI renders the README detached from the repo, so relative image links break
there.

## Prerequisites

1. **VHS** (not yet installed on the build box):
   ```bash
   go install github.com/charmbracelet/vhs@latest   # needs ttyd + ffmpeg
   ```
2. **A live broker** with Ollama on `:11435` and at least two models pulled
   (so a preload/swap is visible):
   ```bash
   OLLAMA_HOST=127.0.0.1:11435 ollama serve &
   ollama pull llama3.1:8b && ollama pull qwen3:1.7b
   bastion &
   ```

## Render

```bash
vhs scripts/demo/dashboard.tape        # -> docs/demo/dashboard.gif
```

Then:
- Embed `docs/demo/dashboard.gif` in the README Demo section.
- Keep it **under 10 MB** — if oversize, cut frames or use
  `gifsicle -O3 --lossy=80` (avoid gifski: commercial licence for closed source).
- Sanity-check accessibility: meaningful first frame, no audio-only content,
  and a static fallback if the loop is long.

## Showing it under load (do this before capturing)

An idle dashboard — empty queue, `0.0 swaps/min`, no models loaded — hides
everything BASTION does. `generate_load.py` drives real traffic so a capture
shows real queue depth, real p50/p95, and real tier mixing. Run it in one
terminal, capture from another.

```bash
# Default: auto-picks several models that fit the budget TOGETHER and pins a
# worker group to each — the dashboard then shows multiple models co-resident,
# each with its own affinity sub-queue. No swaps.
python scripts/demo/generate_load.py --duration 90 --concurrency 16

# Explicit set, or a single model for a pure head-of-line queue.
python scripts/demo/generate_load.py --models granite4.1:3b,llama3.1:8b,qwen3.5:9b
python scripts/demo/generate_load.py --model qwen3:14b

# Higher risk, opt-in: forces real model swaps + cooldown + ledger churn.
python scripts/demo/generate_load.py --swap-burst \
    --models qwen3.6:27b,qwen3-coder:30b --swaps 6
```

Requests carry `X-Broker-Priority` and `X-Agent-Id`, so the Request Trace panel
shows varied tiers and plausible sources rather than one repeated label.

Co-residency is usually the better story: *several agents sharing one GPU* is
the pitch, whereas a single model under load mostly demonstrates head-of-line
queueing (expect `Stall: all_models_inflight` — accurate, but it reads as a
problem state to a stranger). The script reads `max_vram_gb` from the broker
and warns when the chosen set cannot fit together. `--resident N` controls how
many to auto-pick (default 3).

**On swap-burst:** swaps only happen when the two models' combined size exceeds
the VRAM budget — pick two that each fit alone but not together, or nothing
swaps. It is gated behind a confirmation prompt because sustained
high-velocity swapping is the class of event that has hard-locked this box
before; the 0.6.0 swap brake is the mitigation, but it is newly shipped. Keep
`--swaps` modest.

The strongest frame is arguably the brake *engaging*: heavy contention, swaps
throttled, circuit breaker still `closed`/`healthy`. That shows the system
doing its job under stress, which is the whole pitch — better than throughput.

**Do not use `bastion --stress-test` for demos.** It is a calibrator: it ramps
to hardware limits and overwrites `~/.config/bastion/gpu-profile.yaml`.

## Explaining the VRAM Ledger panel

Under load the ledger shows a large `Δ overhead` — on a 32 GB card this can be
15 GB or more. It is the first thing a sceptical reader will point at, so it is
worth captioning rather than cropping out. The two numbers come from different
places on purpose:

| Row | Source | Meaning |
| --- | --- | --- |
| `Allocated` | `VRAMManager._allocated` (`src/bastion/vram.py`) | VRAM BASTION **admitted**. Incremented on confirmed load, decremented on release. A point-in-time admission figure — it does not grow afterwards. |
| `Measured` | nvidia-smi `vram_used_mb` (`dashboard/panels_gpu.py`) | The **whole card, every process**. Live. |
| `Δ overhead` | `Measured − (Allocated + Reserved)` | Everything physically resident that BASTION did not admit. |

A reservation's size resolves as: Ollama's actual `size_vram` from `/api/ps`
when the model is already resident → the declared `config.models[<name>].vram_gb`
→ `gpu.default_vram_estimate_gb` (10 GB) for anything unknown.

What lives in the gap: the desktop compositor and framebuffer, the CUDA context
and Ollama's runtime, any model Ollama loaded that BASTION did not admit, and —
dominant under concurrency — **KV-cache and parallel-slot buffers that expand
after a model is admitted**. Expect Δ to grow with `--concurrency`.

Suggested caption:

> `Allocated` is BASTION's ledger — VRAM it admitted and committed. `Measured`
> is nvidia-smi: the whole card, every process. `Δ overhead` is the difference:
> compositor, CUDA context, and KV-cache buffers that grow after a model is
> admitted. BASTION gates on the ledger and keeps a safety margin sized to
> absorb that gap, rather than assuming the two agree.

This is a design property, not a leak: the safety margin
(`max(safety_margin_pct, hardware_margin_gb)`) exists to absorb exactly this,
and `VRAMTracker._hardware_miss` treats a reading claiming *less* free than the
ledger believes as a sensor miss rather than as truth.

**Tip:** `gpu.non_ollama_reserve_gb` defaults to `0.0`, so out of the box the
budget does not subtract compositor/framebuffer VRAM. Setting it to 1–2 GB on a
desktop machine tightens the accounting and visibly shrinks Δ before you
capture.

## Offline-proof beat (optional but strong)

BASTION only touches `localhost`. A short second clip recorded with the NIC
unplugged (or in airplane mode) showing the dashboard still fully live is a
credible "nothing phones home" proof. Record that one with asciinema for
authenticity rather than a scripted tape.

## Status

**Stills:** unblocked — `capture_screenshots.py` needs only a live broker.
Still requires a human to eyeball the result: panels must show real data, and
no host-identifying text (paths, hostnames, env names) should be visible.

**Motion clip:** blocked on VHS install + the same human check (timing, which
panels are on screen). The tape is a starting point — tune the `Sleep` values
to your machine's model-load latency.
