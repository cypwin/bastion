# Demo capture

The README's Demo section needs a legible looping GIF of the TUI dashboard.
This directory holds the recording recipe so it renders the same way every time.

## What ships

- `dashboard.tape` — a [VHS](https://github.com/charmbracelet/vhs) tape that
  drives the dashboard against a **live** broker and renders
  `docs/demo/dashboard.gif`.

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

## Offline-proof beat (optional but strong)

BASTION only touches `localhost`. A short second clip recorded with the NIC
unplugged (or in airplane mode) showing the dashboard still fully live is a
credible "nothing phones home" proof. Record that one with asciinema for
authenticity rather than a scripted tape.

## Status

**Blocked on:** VHS install + a human eyeballing that the captured run reads as
a good demo (timing, which panels are on screen). The tape is a starting point —
tune the `Sleep` values to your machine's model-load latency.
