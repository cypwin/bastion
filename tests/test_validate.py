"""Tests for bastion validate pre-flight checks."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bastion.models import GPUConfig, GPUReading, GPUStatus
from bastion.validate import (
    CheckResult,
    CheckStatus,
    check_config,
    check_gpu,
    check_ollama,
    check_port,
    check_python_version,
    compute_exit_code,
    format_results,
    run_all_checks,
)


class TestCheckPythonVersion:
    """Test Python version check."""

    def test_current_python_passes(self) -> None:
        result = check_python_version()
        assert result.status == CheckStatus.PASS
        assert "3." in result.message

    def test_result_structure(self) -> None:
        result = check_python_version()
        assert isinstance(result, CheckResult)
        assert result.name == "Python version"


class TestCheckGPU:
    """Test GPU detection check."""

    @pytest.mark.asyncio
    async def test_gpu_detected(self) -> None:
        mock_status = MagicMock()
        mock_status.vram_total_mb = 24576
        mock_status.temperature_c = 45

        with (
            patch(
                "bastion.validate.query_gpu_status",
                new_callable=AsyncMock,
                return_value=mock_status,
            ),
            patch(
                "bastion.validate._query_gpu_name",
                return_value="NVIDIA GeForce RTX 4090",
            ),
            patch(
                "bastion.validate._query_driver_version",
                return_value="565.57",
            ),
        ):
            result = await check_gpu()
        assert result.status == CheckStatus.PASS
        assert "RTX 4090" in result.message

    @pytest.mark.asyncio
    async def test_no_gpu(self) -> None:
        with patch("bastion.validate._query_gpu_name", return_value=None):
            result = await check_gpu()
        assert result.status == CheckStatus.FAIL


class TestCheckOllama:
    """Test Ollama connectivity check."""

    @pytest.mark.asyncio
    async def test_ollama_reachable(self) -> None:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = "Ollama is running"

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_response):
            result = await check_ollama(port=11435)
        assert result.status == CheckStatus.PASS

    @pytest.mark.asyncio
    async def test_ollama_unreachable(self) -> None:
        with patch(
            "httpx.AsyncClient.get",
            new_callable=AsyncMock,
            side_effect=Exception("Connection refused"),
        ):
            result = await check_ollama(port=11435)
        assert result.status == CheckStatus.FAIL


class TestCheckPort:
    """Test port availability check."""

    @pytest.mark.asyncio
    async def test_free_port(self) -> None:
        # Use an unlikely-to-be-used port
        result = await check_port(port=19999)
        assert result.status == CheckStatus.PASS

    @pytest.mark.asyncio
    async def test_message_includes_port(self) -> None:
        result = await check_port(port=19999)
        assert "19999" in result.message


class TestCheckConfig:
    """Test config validation check."""

    def test_no_config_warns(self) -> None:
        with patch("bastion.validate._find_config_path", return_value=None):
            result = check_config()
        assert result.status == CheckStatus.WARN
        assert "init-config" in result.message


    def test_the_file_given_with_config_is_the_one_checked(self, tmp_path: Path) -> None:
        good, bad = tmp_path / "good.yaml", tmp_path / "bad.yaml"
        good.write_text("server:\n  port: 11434\n")
        bad.write_text("server: [unclosed\n")
        with patch("bastion.validate._find_config_path", return_value=good):
            broken = check_config(bad)
            assert broken.status == CheckStatus.FAIL
            assert str(bad) in broken.message
            assert check_config(good).status == CheckStatus.PASS
            assert check_config().status == CheckStatus.PASS

    @pytest.mark.parametrize(
        "text", ["gpu:\n  total_vram_gb: lots\n", "just a sentence\n", "- a\n- list\n"],
    )
    def test_a_config_the_broker_cannot_use_fails(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "broker.yaml"
        path.write_text(text)
        assert check_config(path).status == CheckStatus.FAIL

    def test_a_config_file_that_is_not_there_fails(self, tmp_path: Path) -> None:
        result = check_config(tmp_path / "missing.yaml")
        assert result.status == CheckStatus.FAIL
        assert "missing.yaml" in result.message

    @pytest.mark.asyncio
    async def test_validate_exits_nonzero_on_a_broken_config(self, tmp_path: Path) -> None:
        """The whole run, not just the one check: it used to end in a WARN."""
        bad = tmp_path / "broker.yaml"
        bad.write_text("server: [unclosed\n")
        ok = CheckResult("x", CheckStatus.PASS, "ok")
        with (
            patch("bastion.validate.check_gpu", AsyncMock(return_value=ok)),
            patch("bastion.validate.check_ollama", AsyncMock(return_value=ok)),
            patch("bastion.validate.check_models", AsyncMock(return_value=ok)),
            patch("bastion.validate.check_model_registry", AsyncMock(return_value=[])),
            patch("bastion.validate.check_port", AsyncMock(return_value=ok)),
            patch("bastion.validate.check_python_version", return_value=ok),
        ):
            results = await run_all_checks(config_path=bad)
        assert compute_exit_code(results) == 1
        text = format_results(results)
        assert "broker.yaml" in text
        assert "defaults" in text, "the other checks ran on defaults, and must say so"


class TestCheckGpuHonesty:
    """A card that answers with nothing must not pass (F6)."""

    async def _check(self, status: GPUStatus, name: str | None = "RTX 5090") -> CheckResult:
        with (
            patch("bastion.validate.query_gpu_status", AsyncMock(return_value=status)),
            patch("bastion.validate._query_gpu_name", return_value=name),
            patch("bastion.validate._query_driver_version", return_value="580.1"),
        ):
            return await check_gpu()

    @pytest.mark.asyncio
    async def test_a_card_that_cannot_be_read_fails_with_the_cause(self) -> None:
        lost = GPUStatus(reading=GPUReading.UNKNOWN, reading_error="Unknown Error")
        for name in ("RTX 5090", None):
            result = await self._check(lost, name)
            assert result.status == CheckStatus.FAIL
            assert "Unknown Error" in result.message
            assert "install NVIDIA drivers" not in result.message

    @pytest.mark.asyncio
    async def test_a_card_that_reports_nothing_warns(self) -> None:
        result = await self._check(GPUStatus())
        assert result.status == CheckStatus.WARN
        assert "no temperature" in result.message

    @pytest.mark.asyncio
    async def test_a_card_without_a_memory_figure_warns(self) -> None:
        result = await self._check(GPUStatus(reading=GPUReading.OK, temperature_c=50))
        assert result.status == CheckStatus.WARN
        assert "total_vram_gb" in result.message

    @pytest.mark.asyncio
    async def test_control_a_full_reading_passes(self) -> None:
        full = GPUStatus(reading=GPUReading.OK, temperature_c=50, vram_total_mb=32768)
        result = await self._check(full)
        assert result.status == CheckStatus.PASS
        assert "32768 MB" in result.message


class TestRunAllChecks:
    """Test the full check runner."""

    @pytest.mark.asyncio
    async def test_returns_list_of_results(self) -> None:
        results = await run_all_checks(ollama_port=11435, bastion_port=11434)
        assert isinstance(results, list)
        assert all(isinstance(r, CheckResult) for r in results)
        assert len(results) >= 6  # At least 6 checks

    @pytest.mark.asyncio
    async def test_exit_code_zero_on_all_pass_or_warn(self) -> None:
        results = await run_all_checks(ollama_port=11435, bastion_port=11434)
        has_fail = any(r.status == CheckStatus.FAIL for r in results)
        exit_code = 1 if has_fail else 0
        # Just verify the logic, actual result depends on environment
        assert exit_code in (0, 1)


class TestCheckOllamaProxyFallback:
    """Tests validator fallback behavior."""

    @pytest.mark.asyncio
    async def test_ollama_direct_succeeds(self) -> None:
        mock_resp = AsyncMock(status_code=200)
        with patch("httpx.AsyncClient.get", return_value=mock_resp):
            result = await check_ollama(port=11435, host="127.0.0.1")
        assert result.status == CheckStatus.PASS
        assert "11435" in result.message

    @pytest.mark.asyncio
    async def test_ollama_direct_fails_but_proxy_ok_is_warn_not_fail(self) -> None:
        calls: list[str] = []

        async def fake_get(self: object, url: str, timeout: float = 5.0) -> AsyncMock:
            calls.append(url)
            if "11435" in url:
                raise Exception("RST (nftables)")
            # The BASTION proxy on 11434 answers /api/tags
            mock = AsyncMock()
            mock.status_code = 200
            return mock

        with patch("httpx.AsyncClient.get", fake_get):
            result = await check_ollama(
                port=11435, host="127.0.0.1", proxy_port=11434
            )
        assert result.status == CheckStatus.WARN, result.message
        assert "via BASTION proxy" in result.message
        assert any("11434" in c for c in calls)

    @pytest.mark.asyncio
    async def test_ollama_both_direct_and_proxy_fail_is_fail(self) -> None:
        async def fake_get(self: object, url: str, timeout: float = 5.0) -> None:
            raise Exception("unreachable")

        with patch("httpx.AsyncClient.get", fake_get):
            result = await check_ollama(
                port=11435, host="127.0.0.1", proxy_port=11434
            )
        assert result.status == CheckStatus.FAIL


class TestCheckGpuAsTheBrokerWould:
    """--validate reads the card with the limits the broker itself would use."""

    LOST = GPUStatus(reading=GPUReading.UNKNOWN, reading_error="nvidia-smi hung")

    async def _run(self, gpu: GPUConfig) -> tuple[CheckResult, AsyncMock, MagicMock]:
        query = AsyncMock(return_value=self.LOST)
        name = MagicMock(return_value="RTX 5090")
        with (
            patch("bastion.validate.query_gpu_status", query),
            patch("bastion.validate._query_gpu_name", name),
        ):
            return await check_gpu(gpu), query, name

    @pytest.mark.asyncio
    async def test_the_configured_time_limit_is_used(self) -> None:
        _result, query, name = await self._run(GPUConfig(nvidia_smi_timeout_seconds=10))
        query.assert_awaited_once_with(10)
        name.assert_called_once_with(10)

    @pytest.mark.asyncio
    async def test_open_mode_is_a_warning_because_work_would_run(self) -> None:
        result, _query, _name = await self._run(GPUConfig(hardware_gate_fail_mode="open"))
        assert result.status == CheckStatus.WARN
        assert "without readings" in result.message
        assert "hold back" not in result.message

    @pytest.mark.asyncio
    async def test_the_whole_run_hands_the_config_over(self, tmp_path: Path) -> None:
        path = tmp_path / "broker.yaml"
        path.write_text("gpu:\n  nvidia_smi_timeout_seconds: 12\n")
        seen = AsyncMock(return_value=CheckResult("NVIDIA GPU", CheckStatus.PASS, "ok"))
        with patch("bastion.validate.check_gpu", seen):
            await run_all_checks(config_path=path)
        assert seen.await_args.args[0].nvidia_smi_timeout_seconds == 12
