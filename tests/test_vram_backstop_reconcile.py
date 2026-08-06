"""nvidia-smi reserve() backstop + bidirectional reconcile import.

Covers the 2026-06 admission-gate honesty work:
  - _hardware_admits() helper (fail-open / reject / admit)
  - VRAMManager.reserve() rejects on insufficient hardware free VRAM
  - ResidencyCache.get_resident_loaded_models() accessor
  - reconcile() imports resident-but-untracked models (skipping mid-reservation
    models) while still removing stale allocations, and trues existing bookings
    up to the size Ollama measured
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from bastion.models import BrokerConfig, GPUConfig, LoadedModel, ModelInfo
from bastion.vram import (
    HARDWARE_MARGIN_GB,
    VRAM_TRUE_UP_MIN_BYTES,
    ResidencyCache,
    VRAMManager,
    VRAMTracker,
    _hardware_admits,
    registry_lookup,
)

GB = 1024 ** 3


@pytest.fixture(autouse=True)
def _default_fail_open():
    """Default backstop to fail-open; per-test patches override this."""
    with patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None)):
        yield


@pytest.fixture
def config() -> BrokerConfig:
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0),
        models={
            "tracked:7b": ModelInfo(vram_gb=5.0),
            "ext:13b": ModelInfo(vram_gb=9.0),
            "embed:v1": ModelInfo(vram_gb=7.0, always_allowed=True),
        },
    )


@pytest.fixture
def tracker(config: BrokerConfig) -> VRAMTracker:
    return VRAMTracker(config)


@pytest.fixture
def manager(tracker: VRAMTracker) -> VRAMManager:
    return VRAMManager(tracker, 32 * GB, safety_margin_pct=10.0)


def _lm(name: str, vram_gb: float) -> LoadedModel:
    return LoadedModel(name=name, size_bytes=int(vram_gb * GB), vram_gb=vram_gb, details={})


# ---------------------------------------------------------------------------
# _hardware_admits
# ---------------------------------------------------------------------------

class TestHardwareAdmits:
    @pytest.mark.asyncio
    async def test_fail_open_when_no_reading(self):
        with patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None)):
            admits, free = await _hardware_admits(9 * GB)
        assert admits is True
        assert free is None

    @pytest.mark.asyncio
    async def test_rejects_when_insufficient(self):
        # 9 GB + 2 GB margin = 11 GB needed; only 5 GB free
        with patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=5.0)):
            admits, free = await _hardware_admits(9 * GB)
        assert admits is False
        assert free == 5.0

    @pytest.mark.asyncio
    async def test_admits_when_sufficient(self):
        with patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=20.0)):
            admits, free = await _hardware_admits(9 * GB)
        assert admits is True
        assert free == 20.0

    def test_margin_constant(self):
        assert HARDWARE_MARGIN_GB == 2.0


# ---------------------------------------------------------------------------
# reserve() backstop
# ---------------------------------------------------------------------------

class TestReserveBackstop:
    @pytest.mark.asyncio
    async def test_rejected_when_hardware_insufficient(self, manager):
        with (
            patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=5.0)),
            pytest.raises(ValueError, match="nvidia-smi backstop"),
        ):
            await manager.reserve("ext:13b", 9 * GB)
        assert manager.reserved_bytes == 0

    @pytest.mark.asyncio
    async def test_succeeds_when_hardware_sufficient(self, manager):
        with patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=20.0)):
            res = await manager.reserve("ext:13b", 9 * GB)
        assert res.vram_bytes == 9 * GB
        assert manager.reserved_bytes == 9 * GB

    @pytest.mark.asyncio
    async def test_fail_open_when_no_reading(self, manager):
        with patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None)):
            await manager.reserve("ext:13b", 9 * GB)
        assert manager.reserved_bytes == 9 * GB


# ---------------------------------------------------------------------------
# ResidencyCache.get_resident_loaded_models
# ---------------------------------------------------------------------------

class TestResidencyLoadedModels:
    @pytest.mark.asyncio
    async def test_returns_loaded_model_list(self, tracker):
        models = [_lm("a:7b", 5.0)]
        cache = ResidencyCache(tracker, ttl_seconds=10.0)
        with patch.object(tracker, "get_loaded_models", AsyncMock(return_value=models)):
            result = await cache.get_resident_loaded_models()
        assert result == models

    @pytest.mark.asyncio
    async def test_returns_none_when_unknown(self, tracker):
        cache = ResidencyCache(tracker, ttl_seconds=10.0)
        with patch.object(tracker, "get_loaded_models", AsyncMock(return_value=None)):
            result = await cache.get_resident_loaded_models()
        assert result is None


# ---------------------------------------------------------------------------
# reconcile() — bidirectional import
# ---------------------------------------------------------------------------

class TestReconcileImport:
    @pytest.mark.asyncio
    async def test_imports_untracked_resident_model(self, manager):
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("ext:13b", 9.0)]
        )
        await manager.reconcile({"ext:13b"})
        assert manager._model_allocations.get("ext:13b") == 9 * GB
        assert manager.allocated_bytes == 9 * GB

    @pytest.mark.asyncio
    async def test_skips_model_with_active_reservation(self, manager):
        res = await manager.reserve("tracked:7b", 5 * GB)  # reserved, not committed
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("tracked:7b", 5.0)]
        )
        await manager.reconcile({"tracked:7b"})
        assert "tracked:7b" not in manager._model_allocations
        assert manager.allocated_bytes == 0
        assert manager.reserved_bytes == 5 * GB
        assert res.reservation_id in manager._reservations

    @pytest.mark.asyncio
    async def test_imports_always_allowed(self, manager):
        """always_allowed governs admission, not accounting.

        The flag means "never refuse to load this model". Excluding it from the
        ledger made it mean "this model occupies no VRAM", which under-counted
        real residency — the over-commit direction. A resident model holds its
        bytes whatever its flag says.
        """
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("embed:v1", 7.0)]
        )
        await manager.reconcile({"embed:v1"})
        assert manager._model_allocations.get("embed:v1") == 7 * GB
        assert manager.allocated_bytes == 7 * GB

    @pytest.mark.asyncio
    async def test_still_removes_stale_and_imports(self, manager):
        res = await manager.reserve("tracked:7b", 5 * GB)
        await manager.commit(res)
        assert manager.allocated_bytes == 5 * GB
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("ext:13b", 9.0)]
        )
        # tracked:7b no longer resident -> removed; ext:13b resident -> imported
        await manager.reconcile({"ext:13b"})
        assert "tracked:7b" not in manager._model_allocations
        assert manager._model_allocations.get("ext:13b") == 9 * GB
        assert manager.allocated_bytes == 9 * GB

    @pytest.mark.asyncio
    async def test_none_is_noop(self, manager):
        res = await manager.reserve("tracked:7b", 5 * GB)
        await manager.commit(res)
        await manager.reconcile(None)
        assert manager.allocated_bytes == 5 * GB

    @pytest.mark.asyncio
    async def test_empty_set_frees_stale_without_import(self, manager):
        res = await manager.reserve("tracked:7b", 5 * GB)
        await manager.commit(res)
        # Empty set must not trigger a residency-cache fetch (no import possible).
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            side_effect=AssertionError("should not fetch sizes for empty set")
        )
        freed = await manager.reconcile(set())
        assert freed == 5 * GB
        assert manager.allocated_bytes == 0


# ---------------------------------------------------------------------------
# reconcile() — true-up of a tracked booking against Ollama's measured size
# ---------------------------------------------------------------------------

class TestReconcileTrueUp:
    """The swap path books the DECLARED size; Ollama later reports the real one.

    Holding the estimate for the lifetime of the residency distorts every
    admission decision made in the meantime, in whichever direction the registry
    entry happens to be wrong.
    """

    async def _commit(self, manager, model: str, gb: float):
        res = await manager.reserve(model, int(gb * GB))
        await manager.commit(res)
        return res

    @pytest.mark.asyncio
    async def test_trues_down_when_model_is_smaller_than_declared(self, manager):
        """A stale registry entry that over-books must not hold the budget."""
        await self._commit(manager, "tracked:7b", 5.0)
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("tracked:7b", 3.0)]
        )
        await manager.reconcile({"tracked:7b"})
        assert manager._model_allocations["tracked:7b"] == 3 * GB
        assert manager.allocated_bytes == 3 * GB

    @pytest.mark.asyncio
    async def test_trues_up_when_model_is_larger_than_declared(self, manager):
        """The dangerous direction: the card gave up more than we booked."""
        await self._commit(manager, "tracked:7b", 5.0)
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("tracked:7b", 8.0)]
        )
        await manager.reconcile({"tracked:7b"})
        assert manager._model_allocations["tracked:7b"] == 8 * GB
        assert manager.allocated_bytes == 8 * GB

    @pytest.mark.asyncio
    async def test_sub_threshold_difference_is_left_alone(self, manager):
        """Rounding noise must not churn the ledger or the audit log."""
        await self._commit(manager, "tracked:7b", 5.0)
        noise_gb = (VRAM_TRUE_UP_MIN_BYTES / GB) / 2
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("tracked:7b", 5.0 + noise_gb)]
        )
        await manager.reconcile({"tracked:7b"})
        assert manager._model_allocations["tracked:7b"] == 5 * GB
        assert manager.allocated_bytes == 5 * GB

    @pytest.mark.asyncio
    async def test_mid_reservation_model_is_not_trued_up(self, manager):
        """commit() owns the accounting until it lands; reconcile stays clear."""
        res = await manager.reserve("tracked:7b", 5 * GB)  # reserved, not committed
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("tracked:7b", 3.0)]
        )
        await manager.reconcile({"tracked:7b"})
        assert manager.reserved_bytes == 5 * GB
        assert manager.allocated_bytes == 0
        assert res.reservation_id in manager._reservations

    @pytest.mark.asyncio
    async def test_release_after_true_up_does_not_drift_the_total(self, manager):
        """release() must free what is BOOKED, not what was originally reserved.

        Subtracting the larger original from the total while the per-model entry
        floors at zero would leave _allocated permanently below the truth.
        """
        res = await self._commit(manager, "tracked:7b", 5.0)
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("tracked:7b", 3.0)]
        )
        await manager.reconcile({"tracked:7b"})
        assert manager.allocated_bytes == 3 * GB

        await manager.release(res)  # reservation still carries the 5 GB figure
        assert manager.allocated_bytes == 0
        assert "tracked:7b" not in manager._model_allocations


# ---------------------------------------------------------------------------
# registry_lookup — tag-aware /api/ps name → registry resolution (S130)
# ---------------------------------------------------------------------------

class TestRegistryLookup:
    _MODELS = {
        "embedder": ModelInfo(vram_gb=0.4, always_allowed=True),
        "chat:latest": ModelInfo(vram_gb=9.0),
        "tagged:7b": ModelInfo(vram_gb=5.0),
    }

    def test_exact_match_wins(self):
        assert registry_lookup(self._MODELS, "tagged:7b").vram_gb == 5.0

    def test_ps_latest_tag_matches_untagged_registry_key(self):
        found = registry_lookup(self._MODELS, "embedder:latest")
        assert found is not None and found.always_allowed is True

    def test_untagged_ps_name_matches_latest_registry_key(self):
        found = registry_lookup(self._MODELS, "chat")
        assert found is not None and found.vram_gb == 9.0

    def test_no_match_returns_none(self):
        assert registry_lookup(self._MODELS, "unknown:13b") is None

    def test_distinct_tags_do_not_cross_match(self):
        # Only the implicit :latest tag is normalized — :7b must not match
        # an untagged key for a different model.
        assert registry_lookup(self._MODELS, "embedder:7b") is None


class TestReconcileTagAwareAlwaysAllowed:
    @pytest.mark.asyncio
    async def test_always_allowed_imported_and_removed_under_latest_tag(self, tracker):
        """The shipped-config case: registry says 'embedder' (always_allowed),
        /api/ps reports 'embedder:latest'.

        The model is booked while resident — it really is holding those bytes —
        and released the moment it leaves the loaded set. The round trip is the
        point: booking something that could never be removed would wedge the
        budget permanently, which is why this case is pinned under the tag it
        actually arrives with rather than the registry key.
        """
        tracker.config.models["embedder"] = ModelInfo(
            vram_gb=0.4, always_allowed=True
        )
        manager = VRAMManager(tracker, 32 * GB, safety_margin_pct=10.0)
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("embedder:latest", 0.4)]
        )
        await manager.reconcile({"embedder:latest"})
        assert manager._model_allocations.get("embedder:latest") == int(0.4 * GB)

        # Unloaded -> the booking must come straight back out.
        freed = await manager.reconcile(set())
        assert freed == int(0.4 * GB)
        assert "embedder:latest" not in manager._model_allocations
        assert manager.allocated_bytes == 0


# ---------------------------------------------------------------------------
# ResidencyCache bounded stale-OK (S130)
# ---------------------------------------------------------------------------

class TestResidencyStaleness:
    @pytest.mark.asyncio
    async def test_stale_within_grace_serves_last_known_good(self, tracker):
        cache = ResidencyCache(tracker, ttl_seconds=0.0, max_stale_seconds=30.0)
        tracker.get_loaded_models = AsyncMock(return_value=[_lm("tracked:7b", 5.0)])
        assert await cache.get_resident_models() == {"tracked:7b"}

        tracker.get_loaded_models = AsyncMock(return_value=None)  # outage
        assert await cache.get_resident_models() == {"tracked:7b"}  # stale-OK

    @pytest.mark.asyncio
    async def test_stale_beyond_grace_reports_unknown(self, tracker):
        """Bounded stale-OK: after max_stale_seconds of consecutive failures
        the cache must surface None (fail-closed), not a 30-minute-old
        picture of residency."""
        import asyncio as _asyncio

        cache = ResidencyCache(tracker, ttl_seconds=0.0, max_stale_seconds=0.05)
        tracker.get_loaded_models = AsyncMock(return_value=[_lm("tracked:7b", 5.0)])
        assert await cache.get_resident_models() == {"tracked:7b"}

        tracker.get_loaded_models = AsyncMock(return_value=None)
        await _asyncio.sleep(0.06)
        assert await cache.get_resident_models() is None


class TestBackstopFailOpenObservability:
    @pytest.mark.asyncio
    async def test_fail_open_logs_warning(self, caplog):
        with (
            patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=None)),
            caplog.at_level("WARNING", logger="bastion.vram"),
        ):
            admits, free = await _hardware_admits(9 * GB)
        assert admits is True and free is None
        assert any("failing open" in r.message for r in caplog.records)


class TestReconcileAuditEvents:
    @pytest.mark.asyncio
    async def test_import_emits_vram_import_audit_event(self, manager):
        manager._tracker.residency_cache.get_resident_loaded_models = AsyncMock(
            return_value=[_lm("ext:13b", 9.0)]
        )
        events: list[tuple[str, dict]] = []
        with patch(
            "bastion.vram.audit.emit",
            side_effect=lambda name, details: events.append((name, details)),
        ):
            await manager.reconcile({"ext:13b"})

        imports = [d for n, d in events if n == "vram_import"]
        assert len(imports) == 1
        assert imports[0]["imported_models"] == ["ext:13b"]
        assert imports[0]["imported_bytes"] == 9 * GB

    @pytest.mark.asyncio
    async def test_no_audit_event_when_nothing_imported(self, manager):
        events: list[tuple[str, dict]] = []
        with patch(
            "bastion.vram.audit.emit",
            side_effect=lambda name, details: events.append((name, details)),
        ):
            await manager.reconcile(set())

        assert [n for n, _ in events if n == "vram_import"] == []
