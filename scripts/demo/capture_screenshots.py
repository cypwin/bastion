#!/usr/bin/env python
"""Capture dashboard screenshots from a LIVE broker.

The README states that no staged screenshot is committed. This script honours
that: it refuses to run unless a real broker answers, so every image it
produces shows real GPU state, real models, and a real queue.

Run it from a terminal on the broker host (a sandboxed session cannot reach
the proxy socket):

    python scripts/demo/capture_screenshots.py --outdir docs/demo

Textual renders screenshots as SVG. GitHub's Markdown sanitiser is unreliable
with SVG, so PNG copies are written too when cairosvg is available.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "http://localhost:11434"
# 3-column 'full' layout needs the width; 50 rows keeps panels unclipped.
DEFAULT_SIZE = (200, 50)


def _probe(url: str, timeout: float = 5.0) -> dict[str, str]:
    """Return broker facts, or exit non-zero if nothing real is listening."""
    try:
        with urllib.request.urlopen(f"{url}/broker/status", timeout=timeout) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            body = r.read(400).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, RuntimeError) as exc:
        sys.exit(
            f"error: no live broker at {url} ({exc}).\n"
            "       Refusing to capture — a screenshot taken without a real\n"
            "       broker would be exactly the staged image the README rejects.\n"
            "       Start BASTION, then re-run from the broker host."
        )
    return {"status_head": body}


async def _capture(
    url: str, outdir: Path, size: tuple[int, int], settle: float, layouts: list[str]
) -> list[Path]:
    from bastion.dashboard.app import BastionDashboard

    layout_keys = {"compact": "1", "standard": "2", "full": "3"}
    written: list[Path] = []

    app = BastionDashboard(url=url, interval=1.0, layout_mode=layouts[0])
    async with app.run_test(size=size) as pilot:
        for layout in layouts:
            await pilot.press(layout_keys[layout])
            # Let the refresh loop pull at least one real payload per panel.
            await pilot.pause()
            await asyncio.sleep(settle)
            await pilot.pause()

            target = outdir / f"dashboard-{layout}.svg"
            app.save_screenshot(str(target))
            written.append(target)
            print(f"  captured {target}")

        # The help modal documents the key bindings — useful in the README.
        await pilot.press("h")
        await pilot.pause()
        await asyncio.sleep(0.5)
        target = outdir / "dashboard-help.svg"
        app.save_screenshot(str(target))
        written.append(target)
        print(f"  captured {target}")
        await pilot.press("escape")

    return written


def _pick_font(preferred: str | None) -> str | None:
    """Pick an installed monospace font that actually has box-drawing glyphs.

    Textual writes ``font-family: Fira Code, monospace`` into the SVG, but
    cairosvg does not walk that fallback list: if Fira Code is absent every
    border and sparkline rasterises as tofu. Browsers fall back correctly, so
    this only matters for the PNG copies.
    """
    if preferred:
        return preferred
    import subprocess

    for candidate in ("Fira Code", "DejaVu Sans Mono", "Liberation Mono", "Ubuntu Mono"):
        try:
            out = subprocess.run(
                ["fc-list", f":charset=2500:family={candidate}", "family"],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if out.stdout.strip():
            return candidate
    return None


def _to_png(svgs: list[Path], font: str | None) -> None:
    try:
        import cairosvg
    except ImportError:
        print("note: cairosvg not installed — SVG only (pip install cairosvg)")
        return

    chosen = _pick_font(font)
    if chosen is None:
        print("warn: no box-drawing-capable monospace font found — PNGs will")
        print("      show tofu for borders. Install Fira Code, or keep the SVGs.")
    elif chosen != "Fira Code":
        print(f"note: Fira Code absent; rasterising PNGs with {chosen}.")
        print("      Vertical table rules may look segmented — the SVG is exact.")

    import tempfile

    # Scratch renders go to a temp dir the stdlib cleans up — never into the
    # output directory, and never a file this script has to delete itself.
    with tempfile.TemporaryDirectory(prefix="bastion-shots-") as scratch:
        for svg in svgs:
            png = svg.with_suffix(".png")
            source = svg
            if chosen and chosen != "Fira Code":
                text = svg.read_text(encoding="utf-8")
                text = text.replace("Fira Code, monospace", f"{chosen}, monospace")
                text = text.replace('"Fira Code"', f'"{chosen}"')
                source = Path(scratch) / f"{svg.stem}.svg"
                source.write_text(text, encoding="utf-8")
            cairosvg.svg2png(url=str(source), write_to=str(png), scale=2.0)
            print(f"  converted {png}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--outdir", type=Path, default=Path("docs/demo"))
    parser.add_argument("--width", type=int, default=DEFAULT_SIZE[0])
    parser.add_argument("--height", type=int, default=DEFAULT_SIZE[1])
    parser.add_argument(
        "--settle",
        type=float,
        default=3.0,
        help="Seconds to let panels populate before each capture (default: 3)",
    )
    parser.add_argument(
        "--layouts",
        default="standard,full",
        help="Comma-separated: compact,standard,full (default: standard,full)",
    )
    parser.add_argument("--no-png", action="store_true")
    parser.add_argument(
        "--font",
        default=None,
        help="Font for PNG rasterisation (default: first installed of "
        "Fira Code, DejaVu Sans Mono, Liberation Mono, Ubuntu Mono)",
    )
    args = parser.parse_args(argv)

    layouts = [x.strip() for x in args.layouts.split(",") if x.strip()]
    unknown = set(layouts) - {"compact", "standard", "full"}
    if unknown:
        sys.exit(f"error: unknown layout(s): {', '.join(sorted(unknown))}")

    facts = _probe(args.url)
    print(f"live broker OK at {args.url}")
    print(f"  {facts['status_head'][:120]}...")

    args.outdir.mkdir(parents=True, exist_ok=True)
    written = asyncio.run(
        _capture(args.url, args.outdir, (args.width, args.height), args.settle, layouts)
    )
    if not args.no_png:
        _to_png(written, args.font)

    print(f"\ndone — {len(written)} screenshot(s) in {args.outdir}")
    print("Review them before committing: panels must show real data, and no")
    print("host-identifying text (paths, hostnames) should be visible.")


if __name__ == "__main__":
    main()
