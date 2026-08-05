#!/usr/bin/env python
"""Drive real traffic through BASTION so the dashboard shows it working.

An idle dashboard hides everything BASTION does. This generates genuine load
so a screenshot shows real queue depth, real p50/p95, real tier mixing, and
(optionally) real model swaps.

Two modes, deliberately separated by risk:

* **queue** (default) — many concurrent requests against a SINGLE model.
  Fills the queue and exercises priority tiers. No model transitions, so no
  swap-velocity risk at all. This is the one to reach for.

* **swap-burst** (``--swap-burst``) — alternates between two models whose
  combined size exceeds the VRAM budget, forcing real swaps, cooldown, and
  ledger churn. Higher risk: sustained high-velocity swapping is the class of
  event that has hard-locked this box before. Bounded by ``--swaps`` and gated
  behind a confirmation prompt.

Run it in one terminal and screenshot the dashboard from another::

    python scripts/demo/generate_load.py --duration 90
    python scripts/demo/generate_load.py --swap-burst --models qwen3.6:27b,qwen3-coder:30b
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from dataclasses import dataclass, field

import httpx

DEFAULT_URL = "http://localhost:11434"
# Tier -> a plausible agent id, so the Request Trace column reads like real
# traffic instead of one repeated label.
TIER_AGENTS = {
    "interactive": "cli-session",
    "agent": "research-agent",
    "pipeline": "batch-ingest",
    "background": "nightly-reindex",
}
PROMPTS = [
    "Summarise the tradeoffs of write-through vs write-back caching.",
    "Explain backpressure in streaming systems in three sentences.",
    "What is head-of-line blocking? Answer briefly.",
    "Describe the difference between p50 and p99 latency.",
    "Why does batching improve GPU utilisation?",
]


@dataclass
class Stats:
    sent: int = 0
    ok: int = 0
    failed: int = 0
    statuses: dict[int, int] = field(default_factory=dict)

    def record(self, status: int | None) -> None:
        if status is None:
            self.failed += 1
            return
        self.statuses[status] = self.statuses.get(status, 0) + 1
        if status == 200:
            self.ok += 1
        else:
            self.failed += 1


async def _preflight(client: httpx.AsyncClient, url: str) -> list[dict]:
    """Confirm a live broker and return its installed models."""
    try:
        status = await client.get(f"{url}/broker/status", timeout=10.0)
        status.raise_for_status()
        tags = await client.get(f"{url}/api/tags", timeout=10.0)
        tags.raise_for_status()
    except (httpx.HTTPError, OSError) as exc:
        sys.exit(
            f"error: no live broker at {url} ({exc}).\n"
            "       Start BASTION and run this on the broker host."
        )
    return tags.json().get("models", [])


def _pick_model(models: list[dict]) -> str:
    """Largest model under 10 GB — substantial enough to queue, small enough
    to stay well inside the VRAM budget with no swapping."""
    small = [m for m in models if m.get("size", 0) < 10 * 1024**3]
    if not small:
        sys.exit("error: no model under 10GB installed; pass --model explicitly.")
    best = max(small, key=lambda m: m.get("size", 0))
    return str(best["name"])


async def _one_request(
    client: httpx.AsyncClient, url: str, model: str, tier: str, n: int, stats: Stats
) -> None:
    headers = {
        "X-Broker-Priority": tier,
        "X-Agent-Id": f"{TIER_AGENTS.get(tier, 'demo')}-{n % 4}",
        "X-Task-Complexity": "simple",
    }
    payload = {
        "model": model,
        "prompt": PROMPTS[n % len(PROMPTS)],
        "stream": False,
        "options": {"num_predict": 96},
    }
    stats.sent += 1
    try:
        r = await client.post(
            f"{url}/api/generate", json=payload, headers=headers, timeout=300.0
        )
        stats.record(r.status_code)
    except (httpx.HTTPError, OSError):
        stats.record(None)


async def _monitor(client: httpx.AsyncClient, url: str, stop: asyncio.Event) -> None:
    """Print queue depth and swap count so you know when to screenshot."""
    while not stop.is_set():
        try:
            r = await client.get(f"{url}/broker/status", timeout=5.0)
            d = r.json()
            loaded = ", ".join(d.get("loaded_models", [])) or "none"
            print(
                f"  depth={d.get('queue_depth', '?'):<3} "
                f"loaded=[{loaded}] "
                f"per-model={d.get('queue_by_model', {})}",
                flush=True,
            )
        except (httpx.HTTPError, OSError, ValueError):
            pass
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=3.0)


async def _run_queue(args: argparse.Namespace, model: str, tiers: list[str]) -> Stats:
    stats = Stats()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + args.duration

    async with httpx.AsyncClient() as client:
        monitor = asyncio.create_task(_monitor(client, args.url, stop))

        async def worker(wid: int) -> None:
            n = wid
            while loop.time() < deadline:
                await _one_request(
                    client, args.url, model, tiers[n % len(tiers)], n, stats
                )
                n += args.concurrency

        try:
            await asyncio.gather(*(worker(i) for i in range(args.concurrency)))
        finally:
            stop.set()
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
    return stats


async def _run_swap_burst(args: argparse.Namespace, models: list[str]) -> Stats:
    stats = Stats()
    stop = asyncio.Event()

    async with httpx.AsyncClient() as client:
        monitor = asyncio.create_task(_monitor(client, args.url, stop))
        try:
            for i in range(args.swaps):
                model = models[i % len(models)]
                print(f"  [{i + 1}/{args.swaps}] requesting {model}", flush=True)
                # Two concurrent requests per model: enough to make the swap
                # and the affinity sub-queue visible, not enough to thrash.
                await asyncio.gather(
                    _one_request(client, args.url, model, "agent", i, stats),
                    _one_request(client, args.url, model, "pipeline", i + 1, stats),
                )
        finally:
            stop.set()
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
    return stats


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=DEFAULT_URL)
    p.add_argument("--model", default=None, help="Default: largest model under 10GB")
    p.add_argument("--concurrency", type=int, default=16)
    p.add_argument("--duration", type=float, default=60.0, help="Seconds (default: 60)")
    p.add_argument(
        "--tiers",
        default="interactive,agent,pipeline,background",
        help="Priority tiers to mix across workers",
    )
    p.add_argument("--swap-burst", action="store_true", help="Force real model swaps")
    p.add_argument("--models", default=None, help="swap-burst: two model names, comma-separated")
    p.add_argument("--swaps", type=int, default=6, help="swap-burst: alternations (default: 6)")
    p.add_argument("--yes", action="store_true", help="Skip the swap-burst confirmation")
    args = p.parse_args(argv)

    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    unknown = set(tiers) - set(TIER_AGENTS)
    if unknown:
        sys.exit(f"error: unknown tier(s): {', '.join(sorted(unknown))}")

    async def _bootstrap() -> list[dict]:
        async with httpx.AsyncClient() as c:
            return await _preflight(c, args.url)

    installed = asyncio.run(_bootstrap())
    names = {m["name"] for m in installed}
    print(f"live broker OK at {args.url} — {len(installed)} model(s) installed")

    if args.swap_burst:
        if not args.models:
            sys.exit(
                "error: --swap-burst needs --models A,B.\n"
                "       Pick two that each fit the VRAM budget alone but not\n"
                "       together, or no swap will occur."
            )
        chosen = [m.strip() for m in args.models.split(",") if m.strip()]
        missing = [m for m in chosen if m not in names]
        if missing:
            sys.exit(f"error: model(s) not installed: {', '.join(missing)}")
        if len(chosen) < 2:
            sys.exit("error: --models needs at least two names to alternate between.")

        print(
            "\nWARNING: swap-burst drives repeated large-model transitions.\n"
            "Sustained high-velocity swapping is the class of event that has\n"
            "hard-locked this machine before. The 0.5.0 swap brake is designed\n"
            "to catch it, but it is newly shipped. Keep --swaps modest and\n"
            "watch temperatures."
        )
        if not args.yes and input("Proceed? [y/N] ").strip().lower() != "y":
            sys.exit("aborted")
        print(f"\nswap-burst: {' <-> '.join(chosen)}, {args.swaps} alternations")
        stats = asyncio.run(_run_swap_burst(args, chosen))
    else:
        model = args.model or _pick_model(installed)
        if model not in names:
            sys.exit(f"error: model not installed: {model}")
        print(
            f"\nqueue mode: {model}, concurrency={args.concurrency}, "
            f"{args.duration:.0f}s, tiers={','.join(tiers)}"
        )
        print("Screenshot the dashboard once depth stops rising.\n")
        stats = asyncio.run(_run_queue(args, model, tiers))

    print(
        f"\ndone — sent={stats.sent} ok={stats.ok} failed={stats.failed} "
        f"statuses={stats.statuses or '{}'}"
    )
    if stats.failed:
        print("note: non-200s are not necessarily bugs — a shed or a brake")
        print("      engaging is BASTION working as designed. Check the trace.")


if __name__ == "__main__":
    main()
