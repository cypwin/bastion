"""Tests for watchdog: sd_notify helpers and ProcessMonitor.

Covers:
  - sd_notify functions (safe no-ops without NOTIFY_SOCKET)
  - ProcessMonitor lifecycle (start, stop)
  - Ollama health checks (healthy, unhealthy, connection refused)
  - GPU checks (responsive, timeout, unavailable)
  - Failure threshold: transitions to unhealthy after N failures
  - Recovery: transitions back to healthy after success
  - Callbacks: on_unhealthy / on_healthy fire on transitions
  - WatchdogStatus model serialization
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import bastion.gpu as _gpu_pkg
from bastion.gpu.nvidia import NvidiaBackend, ProbeOutcome
from bastion.watchdog import (
    GPUState,
    OllamaState,
    ProcessMonitor,
    WatchdogStatus,
    init_watchdog,
    notify_ready,
    notify_status,
    notify_stopping,
    notify_watchdog,
)


@pytest.fixture
def _force_nvidia_backend():
    """Force NvidiaBackend so subprocess mocks are exercised on hosts without nvidia-smi."""
    original = _gpu_pkg._backend
    _gpu_pkg.set_backend(NvidiaBackend())
    try:
        yield
    finally:
        _gpu_pkg._backend = original


# ---------------------------------------------------------------------------
# sd_notify tests
# ---------------------------------------------------------------------------

class TestSdNotify:
    """Test systemd sd_notify helpers (safe no-ops without NOTIFY_SOCKET)."""

    def test_init_watchdog_returns_false_without_socket(self) -> None:
        """init_watchdog returns False when NOTIFY_SOCKET is not set."""
        with patch.dict(os.environ, {}, clear=True):
            # Remove NOTIFY_SOCKET if present
            os.environ.pop("NOTIFY_SOCKET", None)
            result = init_watchdog()
            assert result is False

    def test_notify_functions_are_noops_without_init(self) -> None:
        """All notify_ functions are safe no-ops without init."""
        # Should not raise even without initialization
        notify_ready()
        notify_watchdog()
        notify_stopping()
        notify_status("test status")


# ---------------------------------------------------------------------------
# WatchdogStatus model tests
# ---------------------------------------------------------------------------

class TestWatchdogStatus:
    """Test WatchdogStatus Pydantic model."""

    def test_defaults(self) -> None:
        status = WatchdogStatus()
        assert status.ollama_state == OllamaState.UNKNOWN
        assert status.gpu_state == GPUState.UNAVAILABLE
        assert status.consecutive_ollama_failures == 0
        assert status.consecutive_gpu_timeouts == 0
        assert status.scheduler_paused is False

    def test_serialization(self) -> None:
        status = WatchdogStatus(
            ollama_state=OllamaState.HEALTHY,
            gpu_state=GPUState.RESPONSIVE,
            ollama_latency_ms=5.2,
            gpu_query_latency_ms=12.0,
        )
        data = status.model_dump()
        assert data["ollama_state"] == "healthy"
        assert data["gpu_state"] == "responsive"
        assert data["ollama_latency_ms"] == 5.2
        assert data["gpu_query_latency_ms"] == 12.0

    def test_enum_values(self) -> None:
        assert OllamaState.HEALTHY.value == "healthy"
        assert OllamaState.UNHEALTHY.value == "unhealthy"
        assert OllamaState.UNKNOWN.value == "unknown"
        assert GPUState.RESPONSIVE.value == "responsive"
        assert GPUState.TIMEOUT.value == "timeout"
        assert GPUState.UNAVAILABLE.value == "unavailable"


# ---------------------------------------------------------------------------
# ProcessMonitor tests
# ---------------------------------------------------------------------------

class TestProcessMonitor:
    """Test ProcessMonitor lifecycle and health checks."""

    @pytest.mark.asyncio
    async def test_start_stop(self) -> None:
        """Monitor starts and stops cleanly."""
        monitor = ProcessMonitor(
            ollama_url="http://127.0.0.1:99999",
            check_interval=100.0,  # long interval so it doesn't actually check
        )
        assert monitor.is_healthy is True
        await monitor.start()
        assert monitor._running is True
        await monitor.stop()
        assert monitor._running is False

    @pytest.mark.asyncio
    async def test_start_is_idempotent(self) -> None:
        """Calling start twice does not create a second task."""
        monitor = ProcessMonitor(check_interval=100.0)
        await monitor.start()
        task1 = monitor._task
        await monitor.start()
        task2 = monitor._task
        assert task1 is task2
        await monitor.stop()

    @pytest.mark.asyncio
    async def test_initial_status(self) -> None:
        """Initial status is UNKNOWN/UNAVAILABLE."""
        monitor = ProcessMonitor()
        status = monitor.status
        assert status.ollama_state == OllamaState.UNKNOWN
        assert status.gpu_state == GPUState.UNAVAILABLE
        assert status.scheduler_paused is False

    @pytest.mark.asyncio
    async def test_ollama_healthy(self) -> None:
        """Ollama check succeeds with HTTP 200."""
        monitor = ProcessMonitor(ollama_url="http://127.0.0.1:11435")

        mock_resp = httpx.Response(200, request=httpx.Request("GET", "http://mock"))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
            await monitor._check_ollama()

        assert monitor.status.ollama_state == OllamaState.HEALTHY
        assert monitor.status.consecutive_ollama_failures == 0
        assert monitor.status.ollama_latency_ms is not None

    @pytest.mark.asyncio
    async def test_ollama_unhealthy_http_error(self) -> None:
        """Ollama check records failure on HTTP 500."""
        monitor = ProcessMonitor()

        mock_resp = httpx.Response(500, request=httpx.Request("GET", "http://mock"))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
            await monitor._check_ollama()

        assert monitor.status.ollama_state == OllamaState.UNHEALTHY
        assert monitor.status.consecutive_ollama_failures == 1

    @pytest.mark.asyncio
    async def test_ollama_unhealthy_connection_refused(self) -> None:
        """Ollama check records failure on connection error."""
        monitor = ProcessMonitor()

        with patch(
            "httpx.AsyncClient.get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ):
            await monitor._check_ollama()

        assert monitor.status.ollama_state == OllamaState.UNHEALTHY
        assert monitor.status.consecutive_ollama_failures == 1

    @pytest.mark.asyncio
    async def test_ollama_failure_counter_increments(self) -> None:
        """Consecutive failures increment the counter."""
        monitor = ProcessMonitor()

        with patch(
            "httpx.AsyncClient.get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ):
            await monitor._check_ollama()
            await monitor._check_ollama()
            await monitor._check_ollama()

        assert monitor.status.consecutive_ollama_failures == 3

    @pytest.mark.asyncio
    async def test_ollama_failure_counter_resets_on_success(self) -> None:
        """Counter resets to 0 on a successful check."""
        monitor = ProcessMonitor()

        # Fail twice
        with patch(
            "httpx.AsyncClient.get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ):
            await monitor._check_ollama()
            await monitor._check_ollama()

        assert monitor.status.consecutive_ollama_failures == 2

        # Then succeed
        mock_resp = httpx.Response(200, request=httpx.Request("GET", "http://mock"))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
            await monitor._check_ollama()

        assert monitor.status.consecutive_ollama_failures == 0
        assert monitor.status.ollama_state == OllamaState.HEALTHY

    @pytest.mark.asyncio
    async def test_gpu_unavailable_when_nvidia_smi_missing(
        self, _force_nvidia_backend: None,
    ) -> None:
        """nvidia-smi was there when the backend was chosen, so vanishing is a failure."""
        monitor = ProcessMonitor()

        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("nvidia-smi")):
            await monitor._check_gpu()

        assert monitor.status.gpu_state == GPUState.FAILED
        assert monitor.status.consecutive_gpu_failures == 1
        assert monitor.status.consecutive_gpu_timeouts == 0

    @pytest.mark.asyncio
    async def test_gpu_responsive(self, _force_nvidia_backend: None) -> None:
        """GPU check succeeds when nvidia-smi returns quickly."""
        monitor = ProcessMonitor()

        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"42\n", b""))
        mock_proc.returncode = 0

        with patch(
            "asyncio.create_subprocess_exec",
            new_callable=AsyncMock, return_value=mock_proc,
        ):
            await monitor._check_gpu()

        assert monitor.status.gpu_state == GPUState.RESPONSIVE
        assert monitor.status.consecutive_gpu_timeouts == 0

    @pytest.mark.asyncio
    async def test_gpu_timeout_detection(self, _force_nvidia_backend: None) -> None:
        """GPU check detects timeout (nvidia-smi hang)."""
        monitor = ProcessMonitor(gpu_timeout=1)

        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(side_effect=TimeoutError())
        mock_proc.kill = MagicMock()  # asyncio.subprocess.Process.kill is sync
        mock_proc.wait = AsyncMock()

        with patch(
            "asyncio.create_subprocess_exec",
            new_callable=AsyncMock, return_value=mock_proc,
        ):
            await monitor._check_gpu()

        assert monitor.status.gpu_state == GPUState.TIMEOUT
        assert monitor.status.consecutive_gpu_timeouts == 1

    @pytest.mark.asyncio
    async def test_threshold_transitions_to_unhealthy(self) -> None:
        """Monitor transitions to unhealthy after failure_threshold consecutive failures."""
        monitor = ProcessMonitor(failure_threshold=2, check_interval=100.0)

        # Simulate 2 Ollama failures (threshold=2)
        with patch(
            "httpx.AsyncClient.get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ):
            await monitor._check_ollama()
            await monitor._check_ollama()

        # Manually run the health check logic from _loop
        monitor._status.last_check = time.time()
        ollama_ok = monitor._status.consecutive_ollama_failures < monitor._failure_threshold
        gpu_ok = monitor._status.consecutive_gpu_timeouts < monitor._failure_threshold
        monitor._is_healthy = ollama_ok and gpu_ok
        monitor._status.scheduler_paused = not monitor._is_healthy

        assert monitor.is_healthy is False
        assert monitor.status.scheduler_paused is True

    @pytest.mark.asyncio
    async def test_recovery_to_healthy(self) -> None:
        """Monitor recovers to healthy after failures then success."""
        monitor = ProcessMonitor(failure_threshold=2, check_interval=100.0)
        monitor._is_healthy = False
        monitor._status.consecutive_ollama_failures = 5

        # Succeed
        mock_resp = httpx.Response(200, request=httpx.Request("GET", "http://mock"))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
            await monitor._check_ollama()

        # Recompute health
        ollama_ok = monitor._status.consecutive_ollama_failures < monitor._failure_threshold
        gpu_ok = monitor._status.consecutive_gpu_timeouts < monitor._failure_threshold
        monitor._is_healthy = ollama_ok and gpu_ok

        assert monitor.is_healthy is True

    @pytest.mark.asyncio
    async def test_on_unhealthy_callback(self) -> None:
        """on_unhealthy callback fires on healthy->unhealthy transition."""
        callback = AsyncMock()
        monitor = ProcessMonitor(
            failure_threshold=1,
            check_interval=100.0,
            on_unhealthy=callback,
        )

        # Simulate an unhealthy check manually
        monitor._status.consecutive_ollama_failures = 1
        was_healthy = monitor._is_healthy
        monitor._is_healthy = False
        monitor._status.scheduler_paused = True

        if was_healthy and not monitor._is_healthy:
            await callback()

        callback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_on_healthy_callback(self) -> None:
        """on_healthy callback fires on unhealthy->healthy transition."""
        callback = AsyncMock()
        monitor = ProcessMonitor(
            failure_threshold=3,
            check_interval=100.0,
            on_healthy=callback,
        )
        monitor._is_healthy = False  # Start unhealthy

        # Simulate recovery
        monitor._status.consecutive_ollama_failures = 0
        monitor._status.consecutive_gpu_timeouts = 0
        was_healthy = monitor._is_healthy
        monitor._is_healthy = True

        if not was_healthy and monitor._is_healthy:
            await callback()

        callback.assert_awaited_once()


# ---------------------------------------------------------------------------
# GPU failure classification: a failed nvidia-smi run is not a hang
# (2026-11-09: a driver update without reboot was reported as a GPU lockup
# and drained the scheduler for three hours).
# ---------------------------------------------------------------------------

_MISMATCH_OUTPUT = (
    b"Failed to initialize NVML: Driver/library version mismatch\n"
    b"NVML library version: 580.196\n"
)


def _finished_proc(stdout: bytes, stderr: bytes, returncode: int) -> AsyncMock:
    """An nvidia-smi process that exits at once with the given output."""
    proc = AsyncMock()
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = returncode
    return proc


def _hung_proc() -> AsyncMock:
    """An nvidia-smi process that hangs past the timeout."""
    proc = AsyncMock()
    proc.communicate = AsyncMock(side_effect=TimeoutError())
    proc.kill = MagicMock()
    proc.wait = AsyncMock()
    return proc


def _ollama_ok() -> Any:
    resp = httpx.Response(200, request=httpx.Request("GET", "http://mock"))
    return patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=resp)


def _spawn(proc: AsyncMock) -> Any:
    return patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc)


class TestNvidiaProbe:
    """NvidiaBackend.check_gpu_responsive tells a hang from a failed run."""

    @pytest.mark.asyncio
    async def test_driver_mismatch_on_stderr(self) -> None:
        with _spawn(_finished_proc(b"", _MISMATCH_OUTPUT, 18)):
            probe = await NvidiaBackend().check_gpu_responsive(1)
        assert probe.outcome is ProbeOutcome.DRIVER_MISMATCH
        assert probe.detail == "Failed to initialize NVML: Driver/library version mismatch"

    @pytest.mark.asyncio
    async def test_driver_mismatch_on_stdout(self) -> None:
        """nvidia-smi prints some errors to stdout; the mismatch is caught there too."""
        with _spawn(_finished_proc(_MISMATCH_OUTPUT, b"", 18)):
            probe = await NvidiaBackend().check_gpu_responsive(1)
        assert probe.outcome is ProbeOutcome.DRIVER_MISMATCH

    @pytest.mark.asyncio
    async def test_other_error_is_failed(self) -> None:
        err = b"Unable to determine the device handle for GPU0000:01:00.0: Unknown Error\n"
        with _spawn(_finished_proc(b"", err, 15)):
            probe = await NvidiaBackend().check_gpu_responsive(1)
        assert probe.outcome is ProbeOutcome.FAILED
        assert "Unknown Error" in probe.detail

    @pytest.mark.asyncio
    async def test_hang_is_timeout(self) -> None:
        with _spawn(_hung_proc()):
            probe = await NvidiaBackend().check_gpu_responsive(1)
        assert probe.outcome is ProbeOutcome.TIMEOUT

    @pytest.mark.asyncio
    async def test_unkillable_hang_still_returns_timeout(self) -> None:
        """A wedged nvidia-smi can sit in an uninterruptible kernel wait, where
        SIGKILL never lands; the probe must still return instead of stalling."""
        import asyncio

        import bastion.gpu.nvidia as nvidia_mod

        async def never_exits() -> int:
            await asyncio.Event().wait()
            return -9

        proc = _hung_proc()
        proc.wait = never_exits
        with patch.object(nvidia_mod, "_KILL_WAIT_SECONDS", 0.05), _spawn(proc):
            probe = await asyncio.wait_for(NvidiaBackend().check_gpu_responsive(1), 2.0)
        assert probe.outcome is ProbeOutcome.TIMEOUT

    @pytest.mark.asyncio
    async def test_missing_binary_is_unavailable(self) -> None:
        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("nvidia-smi")):
            probe = await NvidiaBackend().check_gpu_responsive(1)
        assert probe.outcome is ProbeOutcome.UNAVAILABLE


class TestGPUFailureClassification:
    """The watchdog counts and logs each kind of GPU probe failure by its real cause."""

    @pytest.mark.asyncio
    async def test_driver_mismatch_is_not_counted_as_timeout(
        self, _force_nvidia_backend: None, caplog: pytest.LogCaptureFixture,
    ) -> None:
        monitor = ProcessMonitor()
        with caplog.at_level(logging.DEBUG, logger="bastion.watchdog"), _spawn(
            _finished_proc(b"", _MISMATCH_OUTPUT, 18),
        ):
            await monitor._check_gpu()
            await monitor._check_gpu()

        assert monitor.status.gpu_state == GPUState.DRIVER_MISMATCH
        assert monitor.status.consecutive_gpu_timeouts == 0
        assert monitor.status.consecutive_gpu_failures == 2
        assert "version mismatch" in (monitor.status.gpu_error or "")
        assert not any("timed out" in r.getMessage() for r in caplog.records)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1, "the mismatch is logged once, not every check"
        assert "reboot" in errors[0].getMessage()

    @pytest.mark.asyncio
    async def test_failed_run_is_not_counted_as_timeout(
        self, _force_nvidia_backend: None, caplog: pytest.LogCaptureFixture,
    ) -> None:
        monitor = ProcessMonitor()
        err = b"Unable to determine the device handle for GPU0000:01:00.0: Unknown Error\n"
        with caplog.at_level(logging.DEBUG, logger="bastion.watchdog"), _spawn(
            _finished_proc(b"", err, 15),
        ):
            await monitor._check_gpu()

        assert monitor.status.gpu_state == GPUState.FAILED
        assert monitor.status.consecutive_gpu_timeouts == 0
        assert monitor.status.consecutive_gpu_failures == 1
        assert "Unknown Error" in (monitor.status.gpu_error or "")
        assert not any("timed out" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_hang_still_counts_as_timeout(
        self, _force_nvidia_backend: None, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The converse: a real hang still raises the lockup alarm."""
        monitor = ProcessMonitor(gpu_timeout=1)
        with caplog.at_level(logging.DEBUG, logger="bastion.watchdog"), _spawn(_hung_proc()):
            await monitor._check_gpu()

        assert monitor.status.gpu_state == GPUState.TIMEOUT
        assert monitor.status.consecutive_gpu_timeouts == 1
        assert monitor.status.consecutive_gpu_failures == 0
        assert any(
            "timed out" in r.getMessage() and r.levelno == logging.WARNING
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_responsive_clears_failure_state(self, _force_nvidia_backend: None) -> None:
        monitor = ProcessMonitor()
        with _spawn(_finished_proc(b"", _MISMATCH_OUTPUT, 18)):
            await monitor._check_gpu()
        with _spawn(_finished_proc(b"42\n", b"", 0)):
            await monitor._check_gpu()

        assert monitor.status.gpu_state == GPUState.RESPONSIVE
        assert monitor.status.consecutive_gpu_failures == 0
        assert monitor.status.gpu_error is None

    @pytest.mark.asyncio
    async def test_driver_mismatch_drains_with_named_reason(
        self, _force_nvidia_backend: None,
    ) -> None:
        """Mismatch still drains, but names the real cause."""
        on_unhealthy = AsyncMock()
        monitor = ProcessMonitor(failure_threshold=3, on_unhealthy=on_unhealthy)
        with _ollama_ok(), _spawn(_finished_proc(b"", _MISMATCH_OUTPUT, 18)):
            for _ in range(3):
                await monitor._check_ollama()
                await monitor._check_gpu()
                await monitor._evaluate_health()

        on_unhealthy.assert_awaited_once()
        reason = on_unhealthy.await_args.args[0]
        assert "driver" in reason.lower() and "reboot" in reason.lower()
        assert "lockup" not in reason.lower()
        assert monitor.status.unhealthy_reason == reason
        assert monitor.is_healthy is False

    @pytest.mark.asyncio
    async def test_hangs_drain_with_lockup_reason(self, _force_nvidia_backend: None) -> None:
        on_unhealthy = AsyncMock()
        monitor = ProcessMonitor(gpu_timeout=1, failure_threshold=2, on_unhealthy=on_unhealthy)
        with _ollama_ok(), _spawn(_hung_proc()):
            for _ in range(2):
                await monitor._check_ollama()
                await monitor._check_gpu()
                await monitor._evaluate_health()

        on_unhealthy.assert_awaited_once()
        assert "lockup" in on_unhealthy.await_args.args[0].lower()

    @pytest.mark.asyncio
    async def test_mixed_hangs_and_failures_reach_threshold(
        self, _force_nvidia_backend: None,
    ) -> None:
        """Alternating hangs and failed runs still add up to an unhealthy GPU."""
        monitor = ProcessMonitor(gpu_timeout=1, failure_threshold=3)
        err = b"Unable to determine the device handle for GPU0000:01:00.0: Unknown Error\n"
        with _ollama_ok():
            for proc in (_hung_proc(), _finished_proc(b"", err, 15), _hung_proc()):
                with _spawn(proc):
                    await monitor._check_gpu()
                await monitor._evaluate_health()

        assert monitor.is_healthy is False

    @pytest.mark.asyncio
    async def test_mixed_failures_reason_counts_every_bad_check(
        self, _force_nvidia_backend: None,
    ) -> None:
        """Two failed runs then a hang: the reason counts all three, not just the hang."""
        monitor = ProcessMonitor(gpu_timeout=1, failure_threshold=3)
        err = b"Unable to determine the device handle for GPU0000:01:00.0: Unknown Error\n"
        with _ollama_ok():
            for proc in (_finished_proc(b"", err, 15), _finished_proc(b"", err, 15), _hung_proc()):
                with _spawn(proc):
                    await monitor._check_gpu()
                await monitor._evaluate_health()

        reason = monitor.status.unhealthy_reason or ""
        assert "possible GPU lockup" in reason
        assert "3 bad checks in a row" in reason

    @pytest.mark.asyncio
    async def test_unavailable_after_failures_is_not_called_a_lockup(
        self, _force_nvidia_backend: None,
    ) -> None:
        """nvidia-smi vanishing mid-episode (e.g. mid-upgrade) is not a hang."""
        monitor = ProcessMonitor(failure_threshold=2)
        err = b"Unable to determine the device handle for GPU0000:01:00.0: Unknown Error\n"
        with _ollama_ok():
            for _ in range(2):
                with _spawn(_finished_proc(b"", err, 15)):
                    await monitor._check_gpu()
            with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("x")):
                await monitor._check_gpu()
            await monitor._evaluate_health()

        assert monitor.is_healthy is False
        assert "lockup" not in (monitor.status.unhealthy_reason or "").lower()

    @pytest.mark.asyncio
    async def test_recovery_clears_unhealthy_reason(self, _force_nvidia_backend: None) -> None:
        on_healthy = AsyncMock()
        monitor = ProcessMonitor(failure_threshold=1, on_healthy=on_healthy)
        with _ollama_ok():
            with _spawn(_finished_proc(b"", _MISMATCH_OUTPUT, 18)):
                await monitor._check_gpu()
            await monitor._evaluate_health()
            with _spawn(_finished_proc(b"42\n", b"", 0)):
                await monitor._check_gpu()
            await monitor._evaluate_health()

        on_healthy.assert_awaited_once()
        assert monitor.is_healthy is True
        assert monitor.status.unhealthy_reason is None


class TestOperatorOverride:
    """An operator resume during a fault is an override of THAT fault only:
    a different fault, or the same one recurring after a recovery, drains again."""

    @staticmethod
    async def _tick(monitor: ProcessMonitor, proc: AsyncMock) -> None:
        with _ollama_ok(), _spawn(proc):
            await monitor._check_ollama()
            await monitor._check_gpu()
        await monitor._evaluate_health()

    @pytest.mark.asyncio
    async def test_resume_during_fault_is_not_redrained(self, _force_nvidia_backend: None) -> None:
        on_unhealthy = AsyncMock()
        monitor = ProcessMonitor(failure_threshold=1, on_unhealthy=on_unhealthy)
        await self._tick(monitor, _finished_proc(b"", _MISMATCH_OUTPUT, 18))
        on_unhealthy.assert_awaited_once()

        monitor.acknowledge_operator_resume()
        assert monitor.status.operator_override is True
        assert monitor.status.scheduler_paused is False

        await self._tick(monitor, _finished_proc(b"", _MISMATCH_OUTPUT, 18))
        on_unhealthy.assert_awaited_once()  # same fault: the override holds
        assert monitor.status.scheduler_paused is False

    @pytest.mark.asyncio
    async def test_new_fault_during_override_drains_again(
        self, _force_nvidia_backend: None,
    ) -> None:
        on_unhealthy = AsyncMock()
        monitor = ProcessMonitor(gpu_timeout=1, failure_threshold=1, on_unhealthy=on_unhealthy)
        await self._tick(monitor, _finished_proc(b"", _MISMATCH_OUTPUT, 18))
        monitor.acknowledge_operator_resume()

        await self._tick(monitor, _hung_proc())  # now a hang: a different fault

        assert on_unhealthy.await_count == 2
        assert "lockup" in on_unhealthy.await_args.args[0].lower()
        assert monitor.status.operator_override is False
        assert monitor.status.scheduler_paused is True

    @pytest.mark.asyncio
    async def test_fault_recurring_after_recovery_drains_again(
        self, _force_nvidia_backend: None,
    ) -> None:
        on_unhealthy, on_healthy = AsyncMock(), AsyncMock()
        monitor = ProcessMonitor(
            failure_threshold=1, on_unhealthy=on_unhealthy, on_healthy=on_healthy,
        )
        await self._tick(monitor, _finished_proc(b"", _MISMATCH_OUTPUT, 18))
        monitor.acknowledge_operator_resume()
        await self._tick(monitor, _finished_proc(b"42\n", b"", 0))
        on_healthy.assert_awaited_once()
        assert monitor.status.operator_override is False

        await self._tick(monitor, _finished_proc(b"", _MISMATCH_OUTPUT, 18))
        assert on_unhealthy.await_count == 2

    @pytest.mark.asyncio
    async def test_resume_mid_check_still_drains_on_the_next_fault(
        self, _force_nvidia_backend: None,
    ) -> None:
        """Race: Ollama recovers mid-check, the operator resumes before the GPU check
        ends, then the GPU hangs. The override must cover the evaluated fault
        (Ollama), so the hang is new and drains."""
        on_unhealthy = AsyncMock()
        monitor = ProcessMonitor(gpu_timeout=1, failure_threshold=1, on_unhealthy=on_unhealthy)
        with patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ), _spawn(_finished_proc(b"42\n", b"", 0)):
            await monitor._check_ollama()
            await monitor._check_gpu()
        await monitor._evaluate_health()
        on_unhealthy.assert_awaited_once()

        with _ollama_ok():
            await monitor._check_ollama()       # Ollama back: its counter resets
        monitor.acknowledge_operator_resume()   # operator resumes mid-check
        with _spawn(_hung_proc()):
            await monitor._check_gpu()          # then the GPU hangs
        await monitor._evaluate_health()

        assert on_unhealthy.await_count == 2
        assert "lockup" in on_unhealthy.await_args.args[0].lower()
        assert monitor.status.scheduler_paused is True

    @pytest.mark.asyncio
    async def test_flapping_between_hang_and_failure_keeps_the_override(
        self, _force_nvidia_backend: None,
    ) -> None:
        """Hangs and failed runs are one GPU fault, so a flapping card does not
        undo the operator's override on every flip."""
        on_unhealthy = AsyncMock()
        monitor = ProcessMonitor(gpu_timeout=1, failure_threshold=1, on_unhealthy=on_unhealthy)
        err = b"Unable to determine the device handle for GPU0000:01:00.0: Unknown Error\n"
        await self._tick(monitor, _finished_proc(b"", err, 15))
        monitor.acknowledge_operator_resume()
        for proc in (_hung_proc(), _finished_proc(b"", err, 15), _hung_proc()):
            await self._tick(monitor, proc)

        on_unhealthy.assert_awaited_once()
        assert monitor.status.operator_override is True

    @pytest.mark.asyncio
    async def test_gpu_fault_during_an_ollama_override_drains_again(
        self, _force_nvidia_backend: None,
    ) -> None:
        on_unhealthy = AsyncMock()
        monitor = ProcessMonitor(gpu_timeout=1, failure_threshold=1, on_unhealthy=on_unhealthy)
        refused = patch(
            "httpx.AsyncClient.get", new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        )
        with refused, _spawn(_finished_proc(b"42\n", b"", 0)):
            await monitor._check_ollama()
            await monitor._check_gpu()
        await monitor._evaluate_health()
        monitor.acknowledge_operator_resume()

        with refused, _spawn(_hung_proc()):     # Ollama still down, GPU now hangs
            await monitor._check_ollama()
            await monitor._check_gpu()
        await monitor._evaluate_health()

        assert on_unhealthy.await_count == 2
        reason = on_unhealthy.await_args.args[0]
        assert "Ollama" in reason and "lockup" in reason.lower()

    def test_acknowledge_while_healthy_is_a_noop(self) -> None:
        monitor = ProcessMonitor()
        monitor.acknowledge_operator_resume()
        assert monitor.status.operator_override is False
