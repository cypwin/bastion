"""Tests for bastion stress-test calibrator."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import yaml

from bastion.models import GPUReading, GPUStatus
from bastion.stress import (
    CalibrationResult,
    PhaseResult,
    StressConfig,
    baseline_phase,
    check_prerequisites,
    limits_to_write,
    single_load_phase,
    small_text_models,
    swap_ramp_phase,
    write_profile,
)


class TestStressConfig:
    """Test stress test configuration."""

    def test_default_config(self) -> None:
        config = StressConfig()
        assert config.bastion_url == "http://127.0.0.1:11434"
        assert config.thermal_cutoff_pct == 0.90
        assert config.max_inference_latency_s == 30.0

    def test_custom_bastion_url(self) -> None:
        config = StressConfig(bastion_url="http://localhost:9999")
        assert config.bastion_url == "http://localhost:9999"


class TestCheckPrerequisites:
    """Test pre-flight checks for stress test."""

    @pytest.mark.asyncio
    async def test_bastion_not_running(self) -> None:
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock,
                   side_effect=Exception("Connection refused")):
            ok, msg = await check_prerequisites(StressConfig())
        assert not ok
        assert "not running" in msg.lower() or "unreachable" in msg.lower()

    @pytest.mark.asyncio
    async def test_not_enough_models(self) -> None:
        status_resp = MagicMock()
        status_resp.status_code = 200
        status_resp.json.return_value = {"state": "running"}

        tags_resp = MagicMock()
        tags_resp.status_code = 200
        tags_resp.json.return_value = {"models": [{"name": "one:latest", "size": 1_000_000_000}]}

        async def mock_get(url: str, **kwargs):
            if "/broker/status" in url:
                return status_resp
            if "/api/tags" in url:
                return tags_resp
            return status_resp

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock, side_effect=mock_get):
            ok, msg = await check_prerequisites(StressConfig())
        assert not ok
        assert "two small models" in msg

    @pytest.mark.asyncio
    async def test_only_models_that_run_on_this_card_are_tested(self) -> None:
        installed = {"models": [
            {"name": "large", "size": 9 * 1024**3},
            {"name": "third", "size": 3000},
            {"name": "in-the-cloud", "size": 300, "remote_host": "https://ollama.com:443"},
            {"name": "second", "size": 2000},
            {"name": "for-embeddings", "size": 500},
            {"name": "first", "size": 1000},
        ]}
        # "second" comes from an Ollama that does not say what a model can do.
        able = {"first": ["completion", "tools"], "for-embeddings": ["embedding"], "second": None}

        async def show(_url: str, json: dict[str, str]) -> httpx.Response:
            return httpx.Response(200, json={"capabilities": able[json["model"]]})

        with patch.multiple(
            "httpx.AsyncClient",
            get=AsyncMock(return_value=httpx.Response(200, json=installed)),
            post=AsyncMock(side_effect=show),
        ):
            assert await small_text_models("http://x") == ["first", "second"]


class TestBaselinePhase:
    """Test Phase 1: Baseline measurement."""

    @pytest.mark.asyncio
    async def test_baseline_collects_samples(self) -> None:
        mock_status = MagicMock()
        mock_status.temperature_c = 42
        mock_status.power_draw_watts = 18.5
        mock_status.vram_used_mb = 512

        with patch("bastion.stress.query_gpu_status", new_callable=AsyncMock,
                   return_value=mock_status):
            result = await baseline_phase(duration_seconds=2, sample_interval=1.0)

        assert result.phase == "baseline"
        assert result.success
        assert result.data["idle_temp_c"] == 42
        assert result.data["idle_power_w"] == 18.5
        assert result.data["vram_in_use_mb"] == 512


class TestSingleLoadPhase:
    """Test Phase 2: Single model load/inference/unload."""

    @pytest.mark.asyncio
    async def test_single_load_measures_latency(self) -> None:
        generate_resp = MagicMock()
        generate_resp.status_code = 200
        generate_resp.json.return_value = {
            "response": "Hello!",
            "eval_count": 50,
            "eval_duration": 500_000_000,  # 500ms in ns
        }

        unload_resp = MagicMock()
        unload_resp.status_code = 200

        mock_gpu = MagicMock()
        mock_gpu.temperature_c = 45
        mock_gpu.vram_used_mb = 4096

        async def mock_post(url: str, **kwargs):
            if "/api/generate" in url:
                return generate_resp
            return unload_resp

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=mock_post),
            patch(
                "bastion.stress.query_gpu_status",
                new_callable=AsyncMock,
                return_value=mock_gpu,
            ),
        ):
            result = await single_load_phase(
                bastion_url="http://localhost:11434",
                model="test:latest",
                baseline_temp=42,
            )

        assert result.phase == "single_load"
        assert result.success
        assert "inference_latency_s" in result.data
        assert "thermal_delta_c" in result.data


def _ollama_answers(*generate: MagicMock | httpx.Response | Exception) -> Any:
    """Stand in for the broker's HTTP side: nothing is loaded before any request."""
    empty = MagicMock(status_code=200, json=MagicMock(return_value={"models": []}))
    return patch.multiple(
        "httpx.AsyncClient",
        get=AsyncMock(return_value=empty),
        post=AsyncMock(return_value=generate[0])
        if len(generate) == 1 and not isinstance(generate[0], Exception)
        else AsyncMock(side_effect=generate),
    )


class TestSwapRampPhase:
    """Phase 3: what counts as a limit. The rates themselves: test_calibration_live.py."""

    COOL = GPUStatus(reading=GPUReading.OK, temperature_c=50)
    HOT = GPUStatus(reading=GPUReading.OK, temperature_c=95)
    OK = MagicMock(status_code=200)
    REFUSED = httpx.Response(500, json={"error": "runner crashed"})

    async def _ramp(
        self, readings: list[GPUStatus], *answers: MagicMock | httpx.Response | Exception,
    ) -> PhaseResult:
        with (
            _ollama_answers(*(answers or (self.OK,))),
            patch("bastion.stress.query_gpu_status", AsyncMock(side_effect=readings)),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            return await swap_ramp_phase("http://x", ["a:latest", "b:latest"], thermal_ceiling=100)

    @pytest.mark.asyncio
    async def test_a_ramp_without_trouble_finds_no_limit(self) -> None:
        result = await self._ramp([self.COOL] * 15)
        assert result.success
        assert result.data["swaps"] == 15
        assert result.data["hottest_c"] == 50
        assert "safe_swap_rate_per_min" not in result.data
        assert "safe_burst_depth" not in result.data, "swaps with pauses are no burst"

    @pytest.mark.asyncio
    async def test_heat_in_a_later_step_gives_the_rate_of_the_step_before(self) -> None:
        result = await self._ramp([self.COOL] * 5 + [self.HOT])
        assert result.success
        assert result.data["safe_swap_rate_per_min"] == result.data["fastest_swaps_per_min"]
        assert result.data["swaps"] == 6, "no swap follows the hot reading"
        assert "95C" in result.data["stop_reason"]

    @pytest.mark.asyncio
    async def test_heat_in_the_slowest_step_is_no_safe_rate(self) -> None:
        """It used to give back the very rate at which the card got too hot."""
        result = await self._ramp([self.COOL, self.HOT])
        assert not result.success
        assert "95C" in result.error
        assert "safe_swap_rate_per_min" not in result.data

    @pytest.mark.asyncio
    async def test_a_failed_first_swap_is_no_safe_rate(self) -> None:
        """It used to be written down as three swaps a minute."""
        result = await self._ramp([self.COOL], self.REFUSED)
        assert not result.success
        assert "runner crashed" in result.error

    @pytest.mark.asyncio
    async def test_a_swap_that_fails_later_ends_the_ramp(self) -> None:
        result = await self._ramp([self.COOL] * 6, *[self.OK] * 5, self.REFUSED)
        assert result.success
        assert result.data["safe_swap_rate_per_min"] > 0
        assert "runner crashed" in result.data["stop_reason"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("swaps_before", [0, 5], ids=["slowest step", "later step"])
    @pytest.mark.parametrize(
        ("answer", "said"),
        [
            (httpx.ReadTimeout(""), "no answer in time"),
            (httpx.Response(429, json={"error": "too many requests"}), "too many requests"),
            (
                httpx.Response(503, json={
                    "error": "GPU cooling", "reason_code": "strain_cooldown_shed",
                }),
                "strain_cooldown_shed",
            ),
            (httpx.Response(503, json={"error": "server busy"}), "server busy"),
            (httpx.Response(504, json={"error": "timed out in the queue"}), "queue"),
            (httpx.Response(502, json={"error": "Ollama backend unavailable"}), "unavailable"),
            (httpx.Response(400, json={"error": "does not support generate"}), "generate"),
            (httpx.Response(404, json={"error": "model not found"}), "not found"),
            (
                httpx.Response(500, json={
                    "error": "Internal broker error", "reason_code": "internal_error",
                }),
                "internal_error",
            ),
            (httpx.Response(500, text="Internal Server Error"), "Internal Server Error"),
        ],
        ids=[
            "no answer in time", "429", "held back by BASTION", "Ollama is busy", "504", "502",
            "a model that can't generate", "404", "a fault in BASTION", "a crash in BASTION",
        ],
    )
    async def test_a_request_that_failed_without_the_card_is_no_limit(
        self, answer: httpx.Response | Exception, said: str, swaps_before: int,
    ) -> None:
        result = await self._ramp(
            [self.COOL] * (swaps_before + 1), *[self.OK] * swaps_before, answer,
        )
        assert not result.success
        assert said in result.error
        assert "says nothing about the card" in result.error
        assert "slowest step" not in result.error, "that would blame the cooling"


class TestLostReading:
    """The calibrator loads the card on purpose, so it must stop when it goes blind."""

    LOST = GPUStatus(reading=GPUReading.UNKNOWN, reading_error="Unknown Error")

    async def _run(self, readings: list[GPUStatus], phase: Any) -> Any:
        resp = MagicMock(status_code=200)
        resp.json = MagicMock(return_value={"eval_count": 1})
        post = AsyncMock(return_value=resp)
        with (
            _ollama_answers(resp),
            patch("httpx.AsyncClient.post", post),
            patch("bastion.stress.query_gpu_status", AsyncMock(side_effect=readings)),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            return await phase(), post

    @pytest.mark.asyncio
    async def test_the_ramp_stops_at_the_first_confirmed_loss(self) -> None:
        cool = GPUStatus(reading=GPUReading.OK, temperature_c=50)
        result, post = await self._run(
            [cool, self.LOST, self.LOST],
            lambda: swap_ramp_phase("http://x", ["a", "b"], thermal_ceiling=100),
        )
        assert result.success is False
        assert "Unknown Error" in result.error
        assert post.await_count == 2, "no swap may follow the lost reading"

    @pytest.mark.asyncio
    async def test_one_flaky_reading_does_not_stop_the_ramp(self) -> None:
        cool = GPUStatus(reading=GPUReading.OK, temperature_c=50)
        result, _post = await self._run(
            [self.LOST] + [cool] * 20,
            lambda: swap_ramp_phase("http://x", ["a", "b"], thermal_ceiling=100),
        )
        assert result.success is True

    @pytest.mark.asyncio
    async def test_a_single_load_is_not_reported_as_zero_degrees_of_heating(self) -> None:
        result, _post = await self._run(
            [self.LOST, self.LOST], lambda: single_load_phase("http://x", "a", 40),
        )
        assert result.success is False
        assert "Unknown Error" in result.error

    @pytest.mark.asyncio
    async def test_a_failed_request_on_a_lost_card_is_not_a_safe_rate(self) -> None:
        """A lost card makes the request itself fail, so the 200 path never looked."""
        cool = GPUStatus(reading=GPUReading.OK, temperature_c=50)
        answers = [MagicMock(status_code=200)] * 9 + [MagicMock(status_code=504)]
        with (
            _ollama_answers(*answers),
            patch("bastion.stress.query_gpu_status",
                  AsyncMock(side_effect=[cool] * 9 + [self.LOST] * 2)),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await swap_ramp_phase("http://x", ["a", "b"], thermal_ceiling=100)
        assert result.success is False
        assert "Unknown Error" in result.error


class TestNoProfileFromALostCard:
    """_run_stress_test() must stop, clean up and write nothing."""

    READY = {
        "check_prerequisites": (True, "ready"),
        "small_text_models": ["a", "b"],
        "baseline_phase": PhaseResult(
            phase="baseline", success=True,
            data={"idle_temp_c": 40, "idle_power_w": 20, "vram_in_use_mb": 1},
        ),
        "single_load_phase": PhaseResult(
            phase="single_load", success=True,
            data={"inference_latency_s": 1, "thermal_delta_c": 1, "peak_vram_mb": 1},
        ),
        "swap_ramp_phase": PhaseResult(
            phase="swap_ramp", success=True,
            data={
                "safe_swap_rate_per_min": 6, "fastest_swaps_per_min": 6, "stop_reason": "x",
                "swap_duration_avg_s": 1,
            },
        ),
        "concurrent_load_phase": PhaseResult(
            phase="concurrent_load", success=True,
            data={"requests_answered": 2, "stop_reason": "x"},
        ),
        "recovery_phase": PhaseResult(
            phase="recovery", success=True, data={"cooldown_duration_s": 1},
        ),
    }

    async def _run(self, readings: list[GPUStatus], **changed: PhaseResult) -> dict[str, Any]:
        import bastion.__main__ as cli
        import bastion.stress as stress

        mocks = {n: AsyncMock(return_value=v) for n, v in {**self.READY, **changed}.items()}
        written = MagicMock()
        status = MagicMock(json=MagicMock(return_value={"max_temperature_c": 83}))
        with (
            patch.multiple(stress, write_profile=written, **mocks),
            patch("bastion.stress.query_gpu_status", AsyncMock(side_effect=readings)),
            patch("bastion.health.query_gpu_status", AsyncMock(return_value=self.COOL)),
            patch("httpx.AsyncClient.get", AsyncMock(return_value=status)),
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch.object(cli, "_confirm_continue", return_value=True),
        ):
            await cli._run_stress_test(StressConfig())
        return {**mocks, "write_profile": written}

    COOL = GPUStatus(reading=GPUReading.OK, temperature_c=50)
    LOST = GPUStatus(reading=GPUReading.UNKNOWN, reading_error="Unknown Error")

    @pytest.mark.asyncio
    async def test_a_failed_ramp_ends_the_run(self) -> None:
        # Data that a careless caller could carry on with.
        failed = PhaseResult(
            phase="swap_ramp", success=False, error="Lost the GPU reading",
            data=self.READY["swap_ramp_phase"].data,  # type: ignore[attr-defined]
        )
        done = await self._run([self.COOL], swap_ramp_phase=failed)
        done["concurrent_load_phase"].assert_not_awaited()
        done["write_profile"].assert_not_called()
        done["recovery_phase"].assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_card_lost_after_the_ramp_writes_nothing(self) -> None:
        done = await self._run([self.LOST, self.LOST])
        done["write_profile"].assert_not_called()

    @pytest.mark.asyncio
    async def test_control_a_good_run_writes_the_profile(self) -> None:
        done = await self._run([self.COOL])
        done["write_profile"].assert_called_once()

    @pytest.mark.asyncio
    async def test_a_card_that_never_cooled_down_has_no_cooling_time(self) -> None:
        gave_up = PhaseResult(
            phase="recovery", success=True,
            data={"cooldown_duration_s": 120.0, "note": "timeout"},
        )
        done = await self._run([self.COOL], recovery_phase=gave_up)
        result = done["write_profile"].call_args.args[0]
        assert "cooldown_duration_s" not in result.measured
        assert "cooldown_seconds" not in result.calibrated


class TestLimitsToWrite:
    """What becomes of an earlier profile. Whole runs: test_calibration_live.py."""

    CARD = "Some card"

    @pytest.fixture(autouse=True)
    def _folders(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BASTION_CONFIG_DIR", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        self.folder = tmp_path
        self.runs_with: str | None = str(tmp_path / "broker.yaml")
        self.asked: list[str] = []

    def _settle(
        self, found: float | None, fastest: float, earlier: dict[str, Any] | None = None,
        *, drop: bool = False, card: str = CARD,
    ) -> tuple[dict[str, Any], str]:
        (self.folder / "broker.yaml").touch()
        if earlier is not None:
            (self.folder / "gpu-profile.yaml").write_text(
                yaml.safe_dump({"gpu": {"name": card}, "calibrated": earlier}),
            )

        def may_drop(lines: list[str]) -> bool:
            self.asked += lines
            return drop

        return limits_to_write(found, fastest, self.CARD, None, self.runs_with, may_drop)

    def test_without_an_earlier_profile_nothing_is_asked(self) -> None:
        limits, said = self._settle(None, 4.0)
        assert (limits, self.asked) == ({}, [])
        assert "keeps the ones you have" in said

    def test_a_profile_that_tightens_nothing_goes_without_a_question(self) -> None:
        """What 0.6.0 wrote for a healthy card."""
        limits, said = self._settle(None, 4.0, {
            "safe_swap_rate_per_min": 30, "max_concurrent_requests": 8,
            "vram_headroom_mb": 2048, "thermal_ceiling_c": 83, "cooldown_seconds": 2,
        })
        assert (limits, self.asked) == ({}, [])
        assert "keeps the ones you have" in said

    def test_a_profile_without_a_swap_rate_gets_a_plain_answer(self) -> None:
        limits, said = self._settle(None, 4.0, {"thermal_ceiling_c": 70})
        assert limits == {"thermal_ceiling_c": 70}
        assert said == "The limits of the earlier profile stay."

    def test_a_profile_of_another_card_was_never_in_force(self) -> None:
        limits, said = self._settle(None, 4.0, {"thermal_ceiling_c": 70}, card="Other card")
        assert (limits, self.asked) == ({}, [])
        assert "keeps the ones you have" in said

    def test_a_run_held_back_by_the_old_rate_keeps_it_without_a_question(self) -> None:
        old = {"safe_swap_rate_per_min": 2.8}
        limits, said = self._settle(None, 2.8, old, drop=True)
        assert (limits, self.asked) == (old, [])
        assert "that limit stays" in said

    @pytest.mark.parametrize("other", ["/srv/broker.yaml", "<unknown>", None])
    def test_with_another_config_than_the_brokers_nothing_goes(self, other: str | None) -> None:
        """What a limit does there can't be told from the config found here."""
        self.runs_with = other
        old = {"safe_swap_rate_per_min": 2.8, "cooldown_seconds": 5}
        limits, said = self._settle(None, 4.0, old, drop=True)
        assert (limits, self.asked) == (old, [])
        assert "--config" in said and "<unknown>" not in said
        limits, said = self._settle(2.1, 2.1, old, drop=True)
        assert limits == {**old, "safe_swap_rate_per_min": 2.1}
        assert "2.1 swaps a minute" in said

    def test_neither_the_broker_nor_the_test_found_a_config(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("bastion.stress._find_config", lambda _path: None)
        self.runs_with = "<unknown>"
        assert self._settle(None, 4.0, {"thermal_ceiling_c": 70}, drop=True)[0] == {}
        assert self.asked == ["gpu.max_temperature_c: 70 with it, 83 without"]

    def test_a_config_in_the_home_folder_is_known_by_its_short_name(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The broker writes the home folder as ``~`` in what it tells about itself."""
        monkeypatch.setenv("HOME", str(self.folder))
        self.runs_with = "~/broker.yaml"
        assert self._settle(None, 4.0, {"thermal_ceiling_c": 70}, drop=True)[0] == {}

    def test_a_run_that_swapped_faster_asks_before_the_old_rate_goes(self) -> None:
        old = {"safe_swap_rate_per_min": 2.8}
        limits, said = self._settle(None, 4.0, old)
        assert limits == old
        assert "scheduler.swap_brake.refill_per_minute: 2.8 with it, 5.0 without" in self.asked
        assert "keeps the ones you have" not in said
        assert self._settle(None, 4.0, old, drop=True)[0] == {}

    def test_a_tighter_rate_replaces_the_old_one_without_a_question(self) -> None:
        limits, said = self._settle(2.1, 2.1, {"safe_swap_rate_per_min": 2.8})
        assert (limits, self.asked) == ({"safe_swap_rate_per_min": 2.1}, [])
        assert "2.1 swaps a minute" in said

    def test_a_new_rate_is_written_beside_the_limits_that_stay(self) -> None:
        limits, said = self._settle(2.1, 2.1, {
            "safe_swap_rate_per_min": 2.8, "thermal_ceiling_c": 70,
        })
        assert limits == {"safe_swap_rate_per_min": 2.1, "thermal_ceiling_c": 70}
        assert self.asked == ["gpu.max_temperature_c: 70 with it, 83 without"]
        assert "2.1 swaps a minute" in said

    def test_a_looser_rate_needs_a_yes(self) -> None:
        old = {"safe_swap_rate_per_min": 2.1}
        assert self._settle(2.8, 2.8, old)[0] == old
        assert self._settle(2.8, 2.8, old, drop=True)[0] == {"safe_swap_rate_per_min": 2.8}

    def test_the_environment_still_has_the_last_word(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The profile's 70 never counted, so nothing is lost with it."""
        monkeypatch.setenv("BASTION_GPU_MAX_TEMP_C", "78")
        assert self._settle(None, 4.0, {"thermal_ceiling_c": 70})[0] == {}
        assert self.asked == []

    def test_a_config_nobody_can_load_costs_no_limit(self) -> None:
        (self.folder / "broker.yaml").write_text("gpu: [")
        old = {"thermal_ceiling_c": 70}
        limits, said = self._settle(2.1, 2.1, old)
        assert limits == {**old, "safe_swap_rate_per_min": 2.1}
        assert self.asked == []
        assert "config could not be loaded" in said


def test_a_figure_the_card_did_not_give_is_not_written_as_zero() -> None:
    result = CalibrationResult(
        gpu_name="Some card", driver="1",
        phases=[PhaseResult(
            phase="baseline", success=True,
            data={"idle_temp_c": 40, "idle_power_w": None, "vram_in_use_mb": None},
        )],
        measured={"swaps": 15, "hottest_c": None},
    )
    written = yaml.safe_load(write_profile(result).read_text())
    assert written["baseline"] == {"idle_temp_c": 40}
    assert written["measured"] == {"swaps": 15}
    assert written["gpu"]["vram_total_mb"] == "unknown"
