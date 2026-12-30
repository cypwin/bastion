"""How far the files on disk are past the code that is running.

A restart runs the broker's own checkout again, so only the broker can say
whether a restart would change anything. The dashboard may start from another
checkout, or on another machine.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import threading
import time
from pathlib import Path

# The checkout this code runs from. In an installed package it is no checkout.
CHECKOUT = Path(__file__).resolve().parents[2]

_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")
_KEEP_SECONDS = 30.0
_monotonic = time.monotonic  # patched in tests


def commits_ahead(running: str, checkout: Path) -> int | None:
    """How many commits *checkout* has on top of the *running* one.

    ``None`` when there is nothing to compare: no commit known, no git checkout
    there, or a checkout that does not hold the running commit in its history.
    """
    if not _COMMIT_RE.fullmatch(running) or not (checkout / ".git").exists():
        return None

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=checkout, capture_output=True, text=True, timeout=3.0,
            check=False,
        )

    try:
        if git("merge-base", "--is-ancestor", running, "HEAD").returncode != 0:
            return None
        count = git("rev-list", "--count", f"{running}..HEAD")
        return int(count.stdout) if count.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


class CommitsAhead:
    """:func:`commits_ahead`, answered from memory for half a minute.

    Each fresh answer runs git twice, and any client may ask as often as it likes.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kept: tuple[str, Path, float, int | None] | None = None

    def _remembered(self, running: str, checkout: Path) -> tuple[int | None] | None:
        kept = self._kept
        if kept is None or kept[:2] != (running, checkout):
            return None
        return (kept[3],) if _monotonic() - kept[2] < _KEEP_SECONDS else None

    async def get(self, running: str, checkout: Path) -> int | None:
        """The count, at most half a minute old."""
        known = self._remembered(running, checkout)
        if known is not None:
            return known[0]
        return await asyncio.to_thread(self._ask, running, checkout)

    def _ask(self, running: str, checkout: Path) -> int | None:
        with self._lock:  # callers that came together wait here for one answer
            known = self._remembered(running, checkout)
            if known is None:
                known = (commits_ahead(running, checkout),)
                self._kept = (running, checkout, _monotonic(), known[0])
            return known[0]
