"""BASTION TUI Dashboard v2 — priority-ranked panels with switchable layouts."""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path

import httpx

API_KEY_VARIABLE = "BASTION_API_KEY"


def add_key_options(parser: argparse.ArgumentParser) -> None:
    """The ways to name the broker's key, the same for the dashboard and ``diagnose``."""
    parser.add_argument(
        "--api-key-file",
        type=Path,
        metavar="FILE",
        help="Read the broker's key from this file, such as ~/.config/bastion/token",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="The key itself. Every user of this machine can read it in the process list, "
        f"so prefer --api-key-file or the variable {API_KEY_VARIABLE}",
    )


def chosen_key(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str | None:
    """The key from the command line, else from the environment, else ``None``."""
    if args.api_key:
        return str(args.api_key)
    if args.api_key_file is None:
        return os.environ.get(API_KEY_VARIABLE, "").strip() or None
    try:
        key = args.api_key_file.expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        reason = getattr(exc, "strerror", None) or "it is not a text file"
        parser.error(f"can't read the key from {args.api_key_file}: {reason}")
    if not key:
        parser.error(f"there is no key in {args.api_key_file}")
    return key


def _detect_admin_url(base_url: str) -> str:
    """Try to detect the admin API URL.

    First attempts ``/broker/health`` on the given *base_url*.  If that
    fails, falls back to the same host on port 9999.  Returns whichever
    URL responds successfully, or *base_url* as a last resort.
    """
    candidates = [base_url]
    # Build a port-9999 variant
    from urllib.parse import urlparse, urlunparse

    parsed = urlparse(base_url)
    alt = parsed._replace(netloc=f"{parsed.hostname}:9999")
    candidates.append(urlunparse(alt))

    for url in candidates:
        try:
            resp = httpx.get(f"{url.rstrip('/')}/broker/health", timeout=3.0, trust_env=False)
            if resp.status_code < 500:
                return url
        except Exception:
            continue

    return base_url


def main(argv: list[str] | None = None) -> None:
    """CLI entry point for the BASTION dashboard."""
    parser = argparse.ArgumentParser(
        prog="bastion-dashboard",
        description="BASTION TUI Dashboard — GPU/LLM broker monitor",
    )
    parser.add_argument(
        "--url",
        default="http://localhost:11434",
        help="Base URL for the BASTION proxy (default: http://localhost:11434)",
    )
    parser.add_argument(
        "--admin-url",
        default=None,
        help="Explicit admin API URL (auto-detected if omitted)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Refresh interval in seconds (default: 2.0)",
    )
    add_key_options(parser)
    parser.add_argument(
        "--layout",
        choices=["compact", "standard", "full"],
        default="standard",
        help="Initial layout mode (default: standard)",
    )
    parser.add_argument(
        "--sparkline-width",
        type=int,
        default=None,
        help="Characters per sparkline (default: 20)",
    )
    parser.add_argument(
        "--history-len",
        type=int,
        default=None,
        help="Samples kept in history deques (default: 120)",
    )
    parser.add_argument(
        "--no-auto-fan",
        dest="auto_fan",
        action="store_false",
        help="Start with the CPU-triggered GPU fan curve disabled. It is on by "
        "default, but does nothing unless you set up fan control: with the fan "
        "helper, or with BASTION_FAN_CONTROL=direct on older drivers. "
        "Toggle it any time with [f].",
    )

    args = parser.parse_args(argv)
    if importlib.util.find_spec("textual") is None:
        parser.exit(1, "The dashboard needs one more package. Install it with: "
                    'pip install "bastion-broker[dashboard]"\n')
    api_key = chosen_key(parser, args)

    # Apply sparkline/history overrides before importing app
    if args.sparkline_width is not None:
        import bastion.dashboard.helpers as _h
        _h.SPARKLINE_WIDTH = args.sparkline_width
    if args.history_len is not None:
        import bastion.dashboard.helpers as _h
        _h.HISTORY_LEN = args.history_len

    # Determine admin URL
    url = args.admin_url or _detect_admin_url(args.url)

    from bastion.dashboard.app import BastionDashboard

    app = BastionDashboard(
        url=url,
        interval=args.interval,
        api_key=api_key,
        layout_mode=args.layout,
        auto_fan=args.auto_fan,
        proxy_url=args.url,
    )
    try:
        app.run()
    finally:
        # Normally done on quit already; this also covers a crash of the app.
        unreleased = app.release_fan()
        if unreleased:
            print(unreleased, file=sys.stderr)


if __name__ == "__main__":
    main()
