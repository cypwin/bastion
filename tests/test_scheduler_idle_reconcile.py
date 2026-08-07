"""The ledger must be reconciled while the queue is idle, not only under load.

Ollama's ``keep_alive`` timers expire *after* the work that loaded the models
finishes — which is precisely when the queue is empty. If reconciliation only
runs on ticks that have work to dispatch, the bookings for models Ollama has
since auto-unloaded are never released, and the ledger reports a phantom
allocation for the whole idle period. It self-heals on the next request, so
the only way to observe it is to look at an idle broker: exactly what the
dashboard does.

The cost is not cosmetic. ``available_vram`` is understated by the phantom for
every caller that asks outside a scheduler tick — ``/broker/status``,
``/broker/preload``, A2A lease admission — so an idle broker can refuse a load
it has ample room for.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from bastion.models import (
    BrokerConfig,
    GPUConfig,
    LoadedModel,
    ModelInfo,
    SchedulerConfig,
)
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMManager, VRAMTracker

GB = 1024 ** 3


@pytest.fixture
def sched_config() -> BrokerConfig:
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0, max_temperature_c=82),
        scheduler=SchedulerConfig(cooldown_seconds=0.0, max_queue_size=32),
        models={
            "qwen3:14b": ModelInfo(vram_gb=9.3),
            "mistral-nemo:12b": ModelInfo(vram_gb=6.3),
        },
    )


def _make_scheduler(cfg: BrokerConfig) -> tuple[Scheduler, VRAMTracker, VRAMManager]:
    tracker = VRAMTracker(cfg)
    queue = AffinityQueue(cfg.scheduler)
    manager = VRAMManager(tracker, int(32 * GB), safety_margin_pct=10.0)

    async def dispatch_fn(request, needs_swap=True):  # pragma: no cover - unused
        raise AssertionError("idle tick must not dispatch")

    sched = Scheduler(cfg, queue, tracker, dispatch_fn, vram_manager=manager)
    return sched, tracker, manager


async def _book(manager: VRAMManager, model: str, vram_gb: float) -> None:
    """Put a model in the ledger the way a completed swap would."""
    reservation = await manager.reserve(model, int(vram_gb * GB))
    assert reservation is not None
    await manager.commit(reservation)


class TestIdleReconciliation:
    @pytest.mark.asyncio
    async def test_stale_bookings_are_released_while_the_queue_is_empty(
        self, sched_config
    ):
        """Both models auto-unloaded on keep_alive; nothing is queued.

        The ledger must end the tick at zero. Before the fix it stayed at
        15.6 GB, because the tick returned on ``queue.is_empty`` before ever
        reaching ``reconcile()``.
        """
        sched, tracker, manager = _make_scheduler(sched_config)
        await _book(manager, "qwen3:14b", 9.3)
        await _book(manager, "mistral-nemo:12b", 6.3)
        assert manager.allocated_bytes == pytest.approx(int(15.6 * GB), rel=1e-3)

        assert sched.queue.is_empty

        # Ollama reports nothing resident — known state, empty set.
        with patch.object(
            tracker, "get_loaded_models", new_callable=AsyncMock, return_value=[]
        ), patch(
            "bastion.scheduler.check_gpu_safe", AsyncMock(return_value=(True, "OK"))
        ):
            dispatched = await sched._process_tick()

        assert dispatched is False
        assert manager.allocated_bytes == 0, (
            "idle tick left a phantom booking in the ledger"
        )

    @pytest.mark.asyncio
    async def test_unknown_residency_still_preserves_the_ledger_when_idle(
        self, sched_config
    ):
        """The idle path must keep the fail-safe the busy path already has.

        ``None`` means Ollama is unreachable, not that nothing is resident.
        Wiping the ledger on an outage would free bytes the card is still
        holding — the over-commit direction.
        """
        sched, tracker, manager = _make_scheduler(sched_config)
        await _book(manager, "qwen3:14b", 9.3)
        before = manager.allocated_bytes

        with patch.object(
            tracker, "get_loaded_models", new_callable=AsyncMock, return_value=None
        ), patch(
            "bastion.scheduler.check_gpu_safe", AsyncMock(return_value=(True, "OK"))
        ):
            await sched._process_tick()

        assert manager.allocated_bytes == before

    @pytest.mark.asyncio
    async def test_still_resident_models_are_not_freed_when_idle(self, sched_config):
        """An idle broker with models still pinned must keep booking them."""
        sched, tracker, manager = _make_scheduler(sched_config)
        await _book(manager, "qwen3:14b", 9.3)
        before = manager.allocated_bytes

        resident = [
            LoadedModel(
                name="qwen3:14b", size_bytes=int(9.3 * GB), vram_gb=9.3, details={}
            )
        ]
        with patch.object(
            tracker, "get_loaded_models", new_callable=AsyncMock, return_value=resident
        ), patch(
            "bastion.scheduler.check_gpu_safe", AsyncMock(return_value=(True, "OK"))
        ):
            await sched._process_tick()

        assert manager.allocated_bytes == before
