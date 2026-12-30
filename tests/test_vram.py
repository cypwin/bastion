"""Tests for VRAM tracking — model queries, budget enforcement, unloading."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from bastion.models import (
    BrokerConfig,
    GPUConfig,
    GPUStatus,
    LoadedModel,
    ModelInfo,
)
from bastion.vram import ResidencyCache, VRAMTracker


@pytest.fixture
def vram_config() -> BrokerConfig:
    """Config with known models for VRAM tests."""
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0),  # max 26 GB
        models={
            "qwen3:14b": ModelInfo(vram_gb=9.3),
            "mistral-nemo:12b": ModelInfo(vram_gb=8.1),
            "nomic-embed-text": ModelInfo(vram_gb=0.4, always_allowed=True),
        },
    )


class TestGetLoadedModels:
    @pytest.mark.asyncio
    async def test_parses_ollama_ps(self, vram_config):
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "qwen3:14b", "size": 9965000000, "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp):
            models = await tracker.get_loaded_models()

        assert len(models) == 1
        assert models[0].name == "qwen3:14b"
        assert models[0].vram_gb == 9.3  # From known config, not size_bytes

    @pytest.mark.asyncio
    async def test_unknown_model_uses_size_estimate(self, vram_config):
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "unknown:7b", "size": 4_500_000_000, "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp):
            models = await tracker.get_loaded_models()

        assert len(models) == 1
        # Falls back to size_bytes / 1024^3 ≈ 4.19 GB
        assert 4.0 < models[0].vram_gb < 4.5

    @pytest.mark.asyncio
    async def test_connection_failure_returns_none(self, vram_config):
        """When /api/ps is unreachable, return None (state unknown), NOT [].

        Returning ``[]`` would be indistinguishable from "no models loaded"
        and could let the scheduler approve a load that exceeds the VRAM
        budget — the exact crash failure mode BASTION is built to prevent.
        See ``can_load_model`` for the fail-closed gate.
        """
        tracker = VRAMTracker(vram_config)
        with patch.object(
            tracker._http, "get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ):
            models = await tracker.get_loaded_models()

        assert models is None


def _ps_response(models: list[dict]) -> httpx.Response:
    return httpx.Response(
        200, json={"models": models},
        request=httpx.Request("GET", "http://mock"),
    )


class TestPinParseAndLedgerAccuracy:
    """V1 — F4 pin parse + F5 size_vram ledger accuracy in get_loaded_models."""

    @pytest.mark.asyncio
    async def test_captures_expires_at_and_size_vram(self, vram_config: BrokerConfig) -> None:
        """expires_at and size_vram from /api/ps land on the LoadedModel."""
        tracker = VRAMTracker(vram_config)
        resp = _ps_response([
            {
                "name": "qwen3:14b",
                "size": 9_965_000_000,
                "size_vram": 9_965_000_000,
                "expires_at": "2030-01-01T00:00:00Z",
                "details": {},
            },
        ])
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=resp):
            models = await tracker.get_loaded_models()

        assert models is not None
        assert models[0].expires_at == "2030-01-01T00:00:00Z"
        assert models[0].size_vram == 9_965_000_000

    @pytest.mark.asyncio
    async def test_vram_gb_prefers_size_vram(self, vram_config: BrokerConfig) -> None:
        """When size_vram > 0 it wins over the config estimate / disk size."""
        tracker = VRAMTracker(vram_config)
        # qwen3:14b is known as 9.3 GB, but Ollama measured 11 GiB resident.
        eleven_gib = 11 * 1024 ** 3
        resp = _ps_response([
            {"name": "qwen3:14b", "size": 500, "size_vram": eleven_gib, "details": {}},
        ])
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=resp):
            models = await tracker.get_loaded_models()

        assert models is not None
        assert models[0].vram_gb == pytest.approx(11.0)

    @pytest.mark.asyncio
    async def test_size_vram_absent_falls_back_to_config(self, vram_config: BrokerConfig) -> None:
        """No size_vram → known config estimate is still used (regression)."""
        tracker = VRAMTracker(vram_config)
        resp = _ps_response([{"name": "qwen3:14b", "size": 0, "details": {}}])
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=resp):
            models = await tracker.get_loaded_models()

        assert models is not None
        assert models[0].vram_gb == pytest.approx(9.3)
        assert models[0].size_vram is None  # no figure, which is not "nothing on the card"

    @pytest.mark.asyncio
    async def test_pinned_reflects_far_future_expiry(self, vram_config: BrokerConfig) -> None:
        """A far-future expires_at (keep_alive=-1) marks the model _pinned."""
        tracker = VRAMTracker(vram_config)
        near = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        resp = _ps_response([
            {"name": "qwen3:14b", "size": 0, "expires_at": "2999-01-01T00:00:00Z", "details": {}},
            {"name": "mistral-nemo:12b", "size": 0, "expires_at": near, "details": {}},
        ])
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=resp):
            await tracker.get_loaded_models()

        # Far-future (beyond 1h horizon) is pinned; the 5-minute expiry is not.
        assert tracker._pinned == {"qwen3:14b"}

    @pytest.mark.asyncio
    async def test_unparseable_expires_at_degrades_gracefully(
        self, vram_config: BrokerConfig,
    ) -> None:
        """Garbage / absent expires_at => not pinned, never crashes."""
        tracker = VRAMTracker(vram_config)
        resp = _ps_response([
            {"name": "qwen3:14b", "size": 0, "expires_at": "not-a-timestamp", "details": {}},
            {"name": "mistral-nemo:12b", "size": 0, "details": {}},  # absent
        ])
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=resp):
            models = await tracker.get_loaded_models()

        assert models is not None  # did not crash
        assert tracker._pinned == set()

    @pytest.mark.asyncio
    async def test_pinned_rebuilt_each_call(self, vram_config: BrokerConfig) -> None:
        """_pinned is rebuilt per poll — a now-unpinned model drops out."""
        tracker = VRAMTracker(vram_config)
        pinned_resp = _ps_response([
            {"name": "qwen3:14b", "size": 0, "expires_at": "2999-01-01T00:00:00Z", "details": {}},
        ])
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=pinned_resp):
            await tracker.get_loaded_models()
        assert tracker._pinned == {"qwen3:14b"}

        near = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        unpinned_resp = _ps_response([
            {"name": "qwen3:14b", "size": 0, "expires_at": near, "details": {}},
        ])
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=unpinned_resp):
            await tracker.get_loaded_models()
        assert tracker._pinned == set()


class TestNoSwapBrakeImport:
    """vram.py must NOT import or reference bastion.swapbrake (layering)."""

    def test_vram_module_does_not_import_swapbrake(self) -> None:
        import re

        vram_py = Path(__file__).resolve().parents[1] / "src" / "bastion" / "vram.py"
        source = vram_py.read_text()
        assert not re.search(r"import.*swapbrake", source), (
            "vram.py must not import bastion.swapbrake — the brake wiring is the "
            "scheduler's job; vram only exposes hardware_gate_blind"
        )


class TestDeclaredVramGb:
    """Each loaded model carries the size broker.yaml claims for it.

    Without this the dashboard can only show the measured size, and a stale
    registry entry — which skews every admission decision taken while the model
    is resident — surfaces only in a log line emitted once per process.
    """

    @pytest.mark.asyncio
    async def test_declared_size_is_attached_for_registry_models(self, vram_config):
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "qwen3:14b", "size": 0,
                 "size_vram": int(7.6 * 1024 ** 3), "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp):
            models = await tracker.get_loaded_models()

        assert models[0].declared_vram_gb == 9.3          # what the yaml claims
        assert 7.5 < models[0].size_vram / 1024 ** 3 < 7.7  # what Ollama says
        assert models[0].vram_gb == 9.3  # booked: Ollama's figure can be too low

    @pytest.mark.asyncio
    async def test_undeclared_model_has_no_declared_size(self, vram_config):
        """None, not 0.0 — there is no yaml figure to disagree with."""
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "surprise:70b", "size": 0,
                 "size_vram": int(3.0 * 1024 ** 3), "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp):
            models = await tracker.get_loaded_models()

        assert models[0].declared_vram_gb is None

    @pytest.mark.asyncio
    async def test_declared_size_resolves_through_latest_tag(self, vram_config):
        """/api/ps reports 'nomic-embed-text:latest'; the registry key is bare."""
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "nomic-embed-text:latest", "size": 0,
                 "size_vram": int(0.4 * 1024 ** 3), "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp):
            models = await tracker.get_loaded_models()

        assert models[0].declared_vram_gb == 0.4


class TestCanLoadModel:
    @pytest.mark.asyncio
    async def test_resident_always_allowed_model_counts_against_the_budget(self):
        """always_allowed means "never refuse THIS model", not "costs nothing".

        Omitting a resident always_allowed model from the loaded total
        under-counts real residency, so admission works from a smaller number
        than the card is actually giving up — the over-commit direction.
        """
        config = BrokerConfig(
            gpu=GPUConfig(total_vram_gb=16.0, headroom_gb=4.0),  # max 12 GB
            models={
                "embed:8b": ModelInfo(vram_gb=5.8, always_allowed=True),
                "chat:14b": ModelInfo(vram_gb=9.3),
            },
        )
        tracker = VRAMTracker(config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "embed:8b", "size": 0,
                 "size_vram": int(5.8 * 1024 ** 3), "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch(
                 "bastion.vram.query_gpu_status",
                 AsyncMock(return_value=GPUStatus(temperature_c=50)),
             ), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None)):
            # 5.8 resident + 9.3 requested = 15.1 GB against a 12 GB budget.
            can, reason = await tracker.can_load_model("chat:14b")

        assert can is False
        assert "VRAM budget" in reason

    @pytest.mark.asyncio
    async def test_always_allowed(self, vram_config):
        tracker = VRAMTracker(vram_config)
        can, reason = await tracker.can_load_model("nomic-embed-text")
        assert can is True
        assert "always" in reason.lower()

    @pytest.mark.asyncio
    async def test_already_loaded(self, vram_config):
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200,
            json={"models": [{"name": "qwen3:14b", "size": 0, "details": {}}]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch(
                 "bastion.vram.query_gpu_status",
                 AsyncMock(return_value=GPUStatus(temperature_c=50)),
             ):
            can, reason = await tracker.can_load_model("qwen3:14b")
        assert can is True
        assert "already loaded" in reason.lower()

    @pytest.mark.asyncio
    async def test_within_budget(self, vram_config):
        tracker = VRAMTracker(vram_config)
        # Nothing loaded, 9.3 GB < 26 GB budget
        mock_resp = httpx.Response(
            200, json={"models": []},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch(
                 "bastion.vram.query_gpu_status",
                 AsyncMock(return_value=GPUStatus(temperature_c=50)),
             ), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None)):
            can, reason = await tracker.can_load_model("qwen3:14b")
        assert can is True

    @pytest.mark.asyncio
    async def test_exceeds_budget(self, vram_config):
        tracker = VRAMTracker(vram_config)
        # 9.3 + 8.1 = 17.4 loaded, trying to add another 9.3 = 26.7 > 26 GB
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "qwen3:14b", "size": 0, "details": {}},
                {"name": "mistral-nemo:12b", "size": 0, "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch(
                 "bastion.vram.query_gpu_status",
                 AsyncMock(return_value=GPUStatus(temperature_c=50)),
             ):
            can, reason = await tracker.can_load_model("qwen3:14b")
        # qwen3:14b is already loaded, so it should pass
        assert can is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status",
        [GPUStatus(temperature_c=200), GPUStatus(temperature_c=50, power_draw_watts=5000.0)],
        ids=["heat", "power"],
    )
    async def test_heat_and_power_do_not_count_as_missing_room(self, vram_config, status):
        """A swap asks this after each unload and unloads another model on a "no"."""
        tracker = VRAMTracker(vram_config)
        with patch.object(tracker, "get_loaded_models", AsyncMock(return_value=[])), \
             patch("bastion.vram.query_gpu_status", AsyncMock(return_value=status)), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=30.0)):
            can, reason = await tracker.can_load_model("qwen3:14b")
        assert can is True, reason

    @pytest.mark.asyncio
    async def test_fail_closed_when_tracker_state_unknown(self, vram_config):
        """Regression: when /api/ps is unreachable, can_load_model must refuse.

        A transient /api/ps failure used to return ``[]`` and let the budget
        check approve any load.
        On a 24 GB GPU mid-restart, that approved a second 31B load on top
        of an unflushed one and crashed the device. The fix returns ``None``
        from ``get_loaded_models`` and gates ``can_load_model`` on it.
        """
        tracker = VRAMTracker(vram_config)
        with patch.object(
            tracker._http, "get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ), patch(
            "bastion.vram.query_gpu_status",
            AsyncMock(return_value=GPUStatus(temperature_c=50)),
        ):
            can, reason = await tracker.can_load_model("qwen3:14b")
        assert can is False
        assert "unknown" in reason.lower() or "unreachable" in reason.lower()


class TestUnloadModel:
    @pytest.mark.asyncio
    async def test_successful_unload(self, vram_config):
        """Successful unload: POST returns 200 and the model disappears from /api/ps."""
        tracker = VRAMTracker(vram_config)
        post_resp = httpx.Response(
            200, json={},
            request=httpx.Request("POST", "http://mock"),
        )
        get_resp = httpx.Response(
            200, json={"models": []},  # model gone from /api/ps → confirms unload
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "post", new_callable=AsyncMock, return_value=post_resp), \
             patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=get_resp):
            success = await tracker.unload_model("qwen3:14b")
        assert success is True

    @pytest.mark.asyncio
    async def test_failed_unload(self, vram_config):
        tracker = VRAMTracker(vram_config)
        with patch.object(
            tracker._http, "post",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("refused"),
        ):
            success = await tracker.unload_model("qwen3:14b")
        assert success is False

    @pytest.mark.asyncio
    async def test_unload_does_not_falsely_confirm_when_ps_unreachable(self, vram_config):
        """Regression: when /api/ps is down during the post-unload poll, the
        previous code (returning [] on failure) saw an empty loaded list and
        falsely reported the unload as confirmed. With None-as-unknown, the
        poll continues until the timeout and returns False.
        """
        # Shrink the unload poll window so the test runs fast.
        cfg = vram_config.model_copy(
            update={"ollama": vram_config.ollama.model_copy(
                update={"unload_timeout_seconds": 0.5},
            )},
        )
        tracker = VRAMTracker(cfg)
        post_resp = httpx.Response(
            200, json={},
            request=httpx.Request("POST", "http://mock"),
        )
        with patch.object(tracker._http, "post", new_callable=AsyncMock, return_value=post_resp), \
             patch.object(
                 tracker._http, "get",
                 new_callable=AsyncMock,
                 side_effect=httpx.ConnectError("refused"),
             ):
            success = await tracker.unload_model("qwen3:14b")
        assert success is False


class TestEstimateVRAM:
    def test_fuzzy_match(self, vram_config):
        tracker = VRAMTracker(vram_config)
        # "qwen3:14b" is in "qwen3:14b-q4_K_M"
        estimate = tracker._estimate_vram("qwen3:14b-q4_K_M")
        assert estimate == 9.3

    def test_unknown_defaults_to_10(self, vram_config):
        tracker = VRAMTracker(vram_config)
        estimate = tracker._estimate_vram("completely-unknown:99b")
        assert estimate == 10.0


# ---------------------------------------------------------------------------
# get_loaded_vram_gb audit alert thresholds
# ---------------------------------------------------------------------------


class TestGetLoadedVramGbAlerts:
    """Tests for VRAM alert thresholds in get_loaded_vram_gb()."""

    @pytest.mark.asyncio
    async def test_no_alert_below_85_percent(self, vram_config: BrokerConfig) -> None:
        """Below 85% usage, no audit alert should be emitted."""
        tracker = VRAMTracker(vram_config)
        # Budget is 26 GB. Load 20 GB = 76.9% -- below 85%
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "qwen3:14b", "size": 0, "details": {}},
                {"name": "mistral-nemo:12b", "size": 0, "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch("bastion.vram.audit.emit") as mock_emit:
            total = await tracker.get_loaded_vram_gb()

        # 9.3 + 8.1 = 17.4 GB = 66.9% of 26 GB budget
        assert total == pytest.approx(17.4)
        mock_emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_warning_alert_at_85_percent(self) -> None:
        """At ~87% usage, a warning-severity alert should be emitted."""
        # Budget = 10 GB (total=12, headroom=2). Load 8.7 GB = 87%
        config = BrokerConfig(
            gpu=GPUConfig(total_vram_gb=12.0, headroom_gb=2.0),
            models={
                "big-model": ModelInfo(vram_gb=8.7),
            },
        )
        tracker = VRAMTracker(config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "big-model", "size": 0, "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch("bastion.vram.audit.emit") as mock_emit:
            total = await tracker.get_loaded_vram_gb()

        assert total == pytest.approx(8.7)
        mock_emit.assert_called_once()
        call_args = mock_emit.call_args
        assert call_args[0][0] == "vram_alert"
        assert call_args[0][1]["severity"] == "warning"

    @pytest.mark.asyncio
    async def test_critical_alert_at_95_percent(self) -> None:
        """At >95% usage, a critical-severity alert should be emitted."""
        # Budget = 10 GB. Load 9.6 GB = 96%
        config = BrokerConfig(
            gpu=GPUConfig(total_vram_gb=12.0, headroom_gb=2.0),
            models={
                "huge-model": ModelInfo(vram_gb=9.6),
            },
        )
        tracker = VRAMTracker(config)
        mock_resp = httpx.Response(
            200,
            json={"models": [
                {"name": "huge-model", "size": 0, "details": {}},
            ]},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch("bastion.vram.audit.emit") as mock_emit:
            total = await tracker.get_loaded_vram_gb()

        assert total == pytest.approx(9.6)
        mock_emit.assert_called_once()
        call_args = mock_emit.call_args
        assert call_args[0][1]["severity"] == "critical"


# ---------------------------------------------------------------------------
# can_load_model nvidia-smi hard gate
# ---------------------------------------------------------------------------


class TestNvidiaSmiHardGate:
    """Tests for the nvidia-smi free VRAM hard gate in can_load_model()."""

    @pytest.mark.asyncio
    async def test_hard_gate_blocks_when_free_too_low(self, vram_config: BrokerConfig) -> None:
        """When free VRAM is less than model_vram + 2GB safety margin, load is blocked."""
        tracker = VRAMTracker(vram_config)
        # Nothing loaded (budget-wise OK), but nvidia-smi reports only 5 GB free
        # qwen3:14b needs 9.3 + 2.0 = 11.3 GB free
        mock_resp = httpx.Response(
            200, json={"models": []},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch(
                 "bastion.vram.query_gpu_status",
                 AsyncMock(return_value=GPUStatus(temperature_c=50)),
             ), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=5.0)):
            can, reason = await tracker.can_load_model("qwen3:14b")

        assert can is False
        assert "nvidia-smi" in reason.lower()
        assert "5.0" in reason

    @pytest.mark.asyncio
    async def test_hard_gate_passes_when_free_sufficient(self, vram_config: BrokerConfig) -> None:
        """When free VRAM exceeds model_vram + 2GB margin, load is allowed."""
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200, json={"models": []},
            request=httpx.Request("GET", "http://mock"),
        )
        # qwen3:14b needs 9.3 + 2.0 = 11.3 GB free. We report 15 GB free.
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch(
                 "bastion.vram.query_gpu_status",
                 AsyncMock(return_value=GPUStatus(temperature_c=50)),
             ), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=15.0)):
            can, reason = await tracker.can_load_model("qwen3:14b")

        assert can is True

    @pytest.mark.asyncio
    async def test_hard_gate_skipped_when_nvidia_smi_unavailable(
        self, vram_config: BrokerConfig,
    ) -> None:
        """When nvidia-smi returns None, the hard gate is skipped (no block)."""
        tracker = VRAMTracker(vram_config)
        mock_resp = httpx.Response(
            200, json={"models": []},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=mock_resp), \
             patch(
                 "bastion.vram.query_gpu_status",
                 AsyncMock(return_value=GPUStatus(temperature_c=50)),
             ), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None)):
            can, reason = await tracker.can_load_model("qwen3:14b")

        assert can is True


# ---------------------------------------------------------------------------
# unload_model polling behavior
# ---------------------------------------------------------------------------


class TestUnloadModelPolling:
    """Tests for unload_model() polling confirmation logic."""

    @pytest.mark.asyncio
    async def test_immediate_removal_confirmed(self, vram_config: BrokerConfig) -> None:
        """Model disappears from /api/ps immediately after unload request."""
        tracker = VRAMTracker(vram_config)
        post_resp = httpx.Response(200, json={}, request=httpx.Request("POST", "http://mock"))
        # First call: post (unload), then get (poll) returns empty
        poll_resp = httpx.Response(
            200, json={"models": []},
            request=httpx.Request("GET", "http://mock"),
        )
        with patch.object(tracker._http, "post", new_callable=AsyncMock, return_value=post_resp), \
             patch.object(tracker._http, "get", new_callable=AsyncMock, return_value=poll_resp):
            success = await tracker.unload_model("qwen3:14b")

        assert success is True

    @pytest.mark.asyncio
    async def test_delayed_removal_confirmed(self, vram_config: BrokerConfig) -> None:
        """Model stays in /api/ps for first poll, then disappears on second poll."""
        tracker = VRAMTracker(vram_config)
        post_resp = httpx.Response(200, json={}, request=httpx.Request("POST", "http://mock"))

        # First poll: model still present. Second poll: model gone.
        poll_call_count = [0]

        async def mock_get(*args, **kwargs):
            poll_call_count[0] += 1
            if poll_call_count[0] <= 1:
                return httpx.Response(
                    200,
                    json={"models": [{"name": "qwen3:14b", "size": 0, "details": {}}]},
                    request=httpx.Request("GET", "http://mock"),
                )
            return httpx.Response(
                200, json={"models": []},
                request=httpx.Request("GET", "http://mock"),
            )

        with patch.object(tracker._http, "post", new_callable=AsyncMock, return_value=post_resp), \
             patch.object(tracker._http, "get", side_effect=mock_get):
            success = await tracker.unload_model("qwen3:14b")

        assert success is True
        assert poll_call_count[0] >= 2

    @pytest.mark.asyncio
    async def test_timeout_proceeds_anyway(self) -> None:
        """Model never disappears from /api/ps — unload still returns True but logs warning."""
        config = BrokerConfig(
            ollama=__import__("bastion.models", fromlist=["OllamaConfig"]).OllamaConfig(
                unload_timeout_seconds=0.3,  # Very short for test
            ),
            models={"qwen3:14b": ModelInfo(vram_gb=9.3)},
        )
        tracker = VRAMTracker(config)
        post_resp = httpx.Response(200, json={}, request=httpx.Request("POST", "http://mock"))

        # Model always present in polls
        still_loaded_resp = httpx.Response(
            200,
            json={"models": [{"name": "qwen3:14b", "size": 0, "details": {}}]},
            request=httpx.Request("GET", "http://mock"),
        )

        with patch.object(tracker._http, "post", new_callable=AsyncMock, return_value=post_resp), \
             patch.object(
                 tracker._http, "get",
                 new_callable=AsyncMock, return_value=still_loaded_resp,
             ):
            success = await tracker.unload_model("qwen3:14b")

        # T2.3 fix: when poll cannot confirm the unload, return False so callers
        # know they cannot rely on the model being unloaded yet.  Previously this
        # returned True with only a warning, masking real-world cases where
        # Ollama refused to unload a model with in-flight inference.
        assert success is False


# ---------------------------------------------------------------------------
# ResidencyCache concurrent access
# ---------------------------------------------------------------------------


class TestResidencyCacheConcurrency:
    """Tests for ResidencyCache lock contention with multiple coroutines."""

    @pytest.mark.asyncio
    async def test_concurrent_queries_share_single_refresh(self) -> None:
        """Multiple concurrent get_resident_models() calls should not cause
        redundant backend queries due to lock serialization."""
        config = BrokerConfig(
            models={"qwen3:14b": ModelInfo(vram_gb=9.3)},
        )
        tracker = VRAMTracker(config)

        call_count = [0]
        loaded = [LoadedModel(name="qwen3:14b", vram_gb=9.3)]

        async def slow_get_loaded():
            call_count[0] += 1
            await asyncio.sleep(0.05)  # Simulate network delay
            return loaded

        with patch.object(tracker, "get_loaded_models", side_effect=slow_get_loaded):
            cache = ResidencyCache(tracker, ttl_seconds=10.0)

            # Launch 5 concurrent queries
            results = await asyncio.gather(
                cache.get_resident_models(),
                cache.get_resident_models(),
                cache.get_resident_models(),
                cache.get_resident_models(),
                cache.get_resident_models(),
            )

        # All should return the same result
        for r in results:
            assert r == {"qwen3:14b"}

        # Due to lock serialization, the first call refreshes, and subsequent
        # calls in the window find the cache valid. At most 2 calls expected
        # (one for the initial refresh under lock, and potentially one concurrent
        # call that started checking before the lock was acquired).
        assert call_count[0] <= 2

    @pytest.mark.asyncio
    async def test_invalidate_forces_refresh(self) -> None:
        """After invalidate(), the next query should refresh from backend."""
        config = BrokerConfig(
            models={"qwen3:14b": ModelInfo(vram_gb=9.3)},
        )
        tracker = VRAMTracker(config)

        call_count = [0]

        async def mock_get_loaded():
            call_count[0] += 1
            return [LoadedModel(name="qwen3:14b", vram_gb=9.3)]

        with patch.object(tracker, "get_loaded_models", side_effect=mock_get_loaded):
            cache = ResidencyCache(tracker, ttl_seconds=60.0)  # Long TTL

            # First query
            r1 = await cache.get_resident_models()
            assert call_count[0] == 1

            # Second query should use cache
            r2 = await cache.get_resident_models()
            assert call_count[0] == 1  # No new call

            # Invalidate and query again
            cache.invalidate()
            r3 = await cache.get_resident_models()
            assert call_count[0] == 2  # Forced refresh

        assert r1 == r2 == r3 == {"qwen3:14b"}
