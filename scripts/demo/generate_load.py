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


async def _preflight(client: httpx.AsyncClient, url: str) -> tuple[dict, list[dict]]:
    """Confirm a live broker; return its status and installed models."""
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
    return status.json(), tags.json().get("models", [])


def _gb(model: dict) -> float:
    return float(model.get("size", 0)) / 1024**3


def _pick_models(installed: list[dict], budget_gb: float, count: int) -> list[str]:
    """Choose models that fit in the VRAM budget *together*.

    Co-residency is the thing worth showing: several models loaded at once,
    each serving its own agent. Picks largest-first while the running total
    stays inside the budget, so the demo exercises the ledger without
    tipping into swapping.
    """
    usable = budget_gb if budget_gb > 0 else 24.0
    candidates = [
        m
        for m in installed
        # Smallest useful chat models pack the most models into the budget.
        # Embedding models are excluded: they do not serve /api/generate, so
        # loading them here would just produce errors.
        if _gb(m) >= 1.5 and "embed" not in str(m.get("name", "")).lower()
    ]
    chosen: list[str] = []
    total = 0.0
    for m in sorted(candidates, key=_gb):  # smallest first — maximise count
        size = _gb(m)
        if total + size > usable * 0.85:  # leave slack; budgets are not exact
            break
        chosen.append(str(m["name"]))
        total += size
        if len(chosen) >= count:
            break
    if not chosen:
        sys.exit("error: no model fits the VRAM budget; pass --models explicitly.")
    return chosen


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


def _model_names(loaded: object) -> list[str]:
    """Extract model names from /broker/status loaded_models.

    Entries are serialised ``LoadedModel`` objects (dicts with a ``name``),
    not bare strings. Tolerate both, plus anything unexpected, so a display
    detail can never break a load run.
    """
    if not isinstance(loaded, list):
        return []
    names: list[str] = []
    for entry in loaded:
        if isinstance(entry, dict):
            names.append(str(entry.get("name", "?")))
        else:
            names.append(str(entry))
    return names


async def _monitor(client: httpx.AsyncClient, url: str, stop: asyncio.Event) -> None:
    """Print queue depth and residency so you know when to screenshot.

    This is diagnostics only. It swallows everything: a broken status line
    must never take down the load run it is reporting on.
    """
    while not stop.is_set():
        try:
            r = await client.get(f"{url}/broker/status", timeout=5.0)
            d = r.json()
            names = _model_names(d.get("loaded_models"))
            print(
                f"  depth={d.get('queue_depth', '?'):<3} "
                f"resident={len(names)} [{', '.join(names) or 'none'}] "
                f"per-model={d.get('queue_by_model', {})}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 — diagnostics must not kill the run
            print(f"  (status unavailable: {type(exc).__name__})", flush=True)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=3.0)


async def _run_queue(
    args: argparse.Namespace, models: list[str], tiers: list[str]
) -> Stats:
    stats = Stats()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + args.duration

    async with httpx.AsyncClient() as client:
        monitor = asyncio.create_task(_monitor(client, args.url, stop))

        async def worker(wid: int) -> None:
            # Pin each worker to one model so several stay resident and each
            # keeps its own affinity sub-queue, rather than every worker
            # dragging the scheduler between models.
            model = models[wid % len(models)]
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
            # Suppress Exception too, not just CancelledError: if the monitor
            # died earlier, awaiting it here would re-raise and lose the run's
            # results at the very last step.
            with contextlib.suppress(asyncio.CancelledError, Exception):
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
            # Suppress Exception too, not just CancelledError: if the monitor
            # died earlier, awaiting it here would re-raise and lose the run's
            # results at the very last step.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await monitor
    return stats


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=DEFAULT_URL)
    p.add_argument("--model", default=None, help="Single model (shorthand for --models X)")
    p.add_argument(
        "--resident",
        type=int,
        default=3,
        help="How many co-resident models to auto-pick when none given (default: 3)",
    )
    p.add_argument("--concurrency", type=int, default=16)
    p.add_argument("--duration", type=float, default=60.0, help="Seconds (default: 60)")
    p.add_argument(
        "--tiers",
        default="interactive,agent,pipeline,background",
        help="Priority tiers to mix across workers",
    )
    p.add_argument("--swap-burst", action="store_true", help="Force real model swaps")
    p.add_argument(
        "--models",
        default=None,
        help="Comma-separated models. Queue mode: spread workers across them "
        "(co-resident). swap-burst: alternate between them (forces swaps).",
    )
    p.add_argument("--swaps", type=int, default=6, help="swap-burst: alternations (default: 6)")
    p.add_argument("--yes", action="store_true", help="Skip the swap-burst confirmation")
    args = p.parse_args(argv)

    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    unknown = set(tiers) - set(TIER_AGENTS)
    if unknown:
        sys.exit(f"error: unknown tier(s): {', '.join(sorted(unknown))}")

    async def _bootstrap() -> tuple[dict, list[dict]]:
        async with httpx.AsyncClient() as c:
            return await _preflight(c, args.url)

    status, installed = asyncio.run(_bootstrap())
    names = {m["name"] for m in installed}
    budget = float(status.get("max_vram_gb") or 0.0)
    sizes = {str(m["name"]): _gb(m) for m in installed}
    print(
        f"live broker OK at {args.url} — {len(installed)} model(s) installed, "
        f"VRAM budget {budget or '?'} GB"
    )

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
            "hard-locked this machine before. The 0.6.0 swap brake is designed\n"
            "to catch it, but it is newly shipped. Keep --swaps modest and\n"
            "watch temperatures."
        )
        if not args.yes and input("Proceed? [y/N] ").strip().lower() != "y":
            sys.exit("aborted")
        print(f"\nswap-burst: {' <-> '.join(chosen)}, {args.swaps} alternations")
        stats = asyncio.run(_run_swap_burst(args, chosen))
    else:
        if args.models:
            chosen = [m.strip() for m in args.models.split(",") if m.strip()]
        elif args.model:
            chosen = [args.model]
        else:
            chosen = _pick_models(installed, budget, args.resident)

        missing = [m for m in chosen if m not in names]
        if missing:
            sys.exit(f"error: model(s) not installed: {', '.join(missing)}")

        total = sum(sizes.get(m, 0.0) for m in chosen)
        detail = ", ".join(f"{m} ({sizes.get(m, 0):.1f}GB)" for m in chosen)
        print(
            f"\nqueue mode: {len(chosen)} model(s) — {detail}\n"
            f"  combined {total:.1f}GB, concurrency={args.concurrency}, "
            f"{args.duration:.0f}s, tiers={','.join(tiers)}"
        )
        if budget and total > budget:
            print(
                f"\nWARNING: combined {total:.1f}GB exceeds the {budget:.1f}GB\n"
                "budget — these cannot be co-resident, so you will get swapping\n"
                "rather than the several-models-at-once picture. Pick a smaller\n"
                "set, or use --swap-burst if swapping is what you want to show."
            )
        print("\nScreenshot once depth stops rising and residency is stable.\n")
        stats = asyncio.run(_run_queue(args, chosen, tiers))

    print(
        f"\ndone — sent={stats.sent} ok={stats.ok} failed={stats.failed} "
        f"statuses={stats.statuses or '{}'}"
    )
    if stats.failed:
        print("note: non-200s are not necessarily bugs — a shed or a brake")
        print("      engaging is BASTION working as designed. Check the trace.")


if __name__ == "__main__":
    main()
