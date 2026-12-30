"""A reading of the card that nobody waits for any more leaves no process behind.

A stop cancels a preload while nvidia-smi still runs. The process went on by itself, and on
Python 3.12 it put a traceback into the log after the broker's last line.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from bastion.gpu.nvidia import NvidiaBackend

_START = asyncio.create_subprocess_exec  # before the test setup keeps nvidia-smi out


def _runs(pid: int) -> bool:
    try:
        # A process that has ended but was not collected yet still answers to a signal.
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@pytest.mark.parametrize("query", ["query_status", "list_cards", "check_gpu_responsive"])
def test_a_cancelled_reading_ends_its_process(
    query: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    smi, said = tmp_path / "nvidia-smi", tmp_path / "pid"
    smi.write_text(f"#!/bin/sh\necho $$ > {said}.new; mv {said}.new {said}\nexec sleep 6\n")
    smi.chmod(0o755)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec",
        lambda _program, *asked, **pipes: _START(str(smi), *asked, **pipes),
    )

    async def cancel_it() -> int:
        reading = asyncio.create_task(getattr(NvidiaBackend(), query)(15))
        for _ in range(300):
            if said.exists():
                break
            await asyncio.sleep(0.01)
        pid = int(said.read_text())
        assert _runs(pid), "control: it is there while somebody waits"
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        return pid

    pid = asyncio.run(cancel_it())
    deadline = time.monotonic() + 2.0
    while _runs(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not _runs(pid)
