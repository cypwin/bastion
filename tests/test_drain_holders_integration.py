"""End to end: a real Scheduler and ProcessMonitor wired through the server's
watchdog callbacks, so operator and watchdog drains cannot undo each other.

Covers the two bugs fixed together on 2026-11-10:
  - the watchdog recovering used to lift an operator's maintenance drain;
  - an operator resume during a fault left the watchdog unable to drain again.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import bastion.gpu as _gpu_pkg
import bastion.server as server_mod
from bastion.gpu.nvidia import NvidiaBackend
from bastion.models import BrokerConfig
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMTracker
from bastion.watchdog import DRIVER_MISMATCH_REASON, ProcessMonitor

_MISMATCH = b"Failed to initialize NVML: Driver/library version mismatch\n"


def _proc(stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> AsyncMock:
    proc = AsyncMock()
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = returncode
    return proc


def _hung() -> AsyncMock:
    proc = AsyncMock()
    proc.communicate = AsyncMock(side_effect=TimeoutError())
    proc.kill = MagicMock()
    proc.wait = AsyncMock()
    return proc


@pytest.fixture
def wired() -> Iterator[tuple[Scheduler, ProcessMonitor]]:
    """A real scheduler and watchdog, installed as the server's collaborators."""
    config = BrokerConfig()

    async def dispatch(_request: Any, needs_swap: bool = True) -> None:
        return None

    sched = Scheduler(config, AffinityQueue(config.scheduler), VRAMTracker(config), dispatch)
    monitor = ProcessMonitor(
        gpu_timeout=1,
        failure_threshold=1,
        on_unhealthy=server_mod._watchdog_drain,
        on_healthy=server_mod._watchdog_resume,
    )
    original = _gpu_pkg._backend
    _gpu_pkg.set_backend(NvidiaBackend())
    try:
        with patch.object(server_mod, "_scheduler", sched), \
                patch.object(server_mod, "_process_monitor", monitor):
            yield sched, monitor
    finally:
        _gpu_pkg._backend = original


async def _tick(monitor: ProcessMonitor, proc: AsyncMock) -> None:
    ok = httpx.Response(200, request=httpx.Request("GET", "http://mock"))
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=ok), \
            patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc):
        await monitor._check_ollama()
        await monitor._check_gpu()
    await monitor._evaluate_health()


@pytest.mark.asyncio
async def test_watchdog_recovery_keeps_the_operator_drain(
    wired: tuple[Scheduler, ProcessMonitor],
) -> None:
    sched, monitor = wired
    await sched.drain(server_mod._OPERATOR_DRAIN_REASON, holder="operator")

    await _tick(monitor, _proc(stderr=_MISMATCH, returncode=18))
    assert set(sched.drain_holders) == {"operator", "watchdog"}
    assert server_mod._current_drain_reason() == DRIVER_MISMATCH_REASON

    await _tick(monitor, _proc(stdout=b"42\n"))  # GPU recovers
    assert sched.is_draining is True
    assert sched.drain_holders == ("operator",)
    assert server_mod._current_drain_reason() == server_mod._OPERATOR_DRAIN_REASON


@pytest.mark.asyncio
async def test_operator_resume_overrides_only_the_current_fault(
    wired: tuple[Scheduler, ProcessMonitor],
) -> None:
    sched, monitor = wired
    await _tick(monitor, _proc(stderr=_MISMATCH, returncode=18))
    assert sched.is_draining is True

    result = await server_mod._operator_resume()
    assert result["status"] == "running"
    assert DRIVER_MISMATCH_REASON in result["warning"]
    assert sched.is_draining is False

    await _tick(monitor, _proc(stderr=_MISMATCH, returncode=18))  # same fault
    assert sched.is_draining is False

    await _tick(monitor, _hung())  # a hang: a new fault
    assert sched.is_draining is True
    assert sched.drain_holders == ("watchdog",)
    assert "lockup" in (server_mod._current_drain_reason() or "").lower()
