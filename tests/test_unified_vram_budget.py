"""One VRAM budget and one size estimate across every gate.

Two definitions of "how much VRAM BASTION may use" had drifted apart. The
reservation ledger, which decides every real load, used total minus the larger
of 10% and the hardware margin, minus the non-Ollama reserve; it ignored
``headroom_gb``. Everything else (eviction's stop condition, the pinned-set
check, the usage alert, the dashboard and the docs) used total minus
``headroom_gb`` and ignored the reserve. On a 32 GB card with 3.5 GB headroom
and a 3.5 GB desktop reserve that was 25.3 GB against 28.5 GB: eviction stopped
too early, and a model sized between the two cleared the card and still failed.

Separately, the scheduler's swap reservation and pinned-set check sized an
undeclared model at the flat 10 GB default while admission estimated it from
its on-disk size, so the gates disagreed about the same model.
"""

from __future__ import annotations

import logging
import subprocess
import time
from unittest.mock import AsyncMock, patch

import pytest

import bastion.server as srv
from bastion.config import resolve_gpu_defaults
from bastion.models import (
    BrokerConfig,
    GPUConfig,
    GPUStatus,
    LoadedModel,
    ModelInfo,
    SchedulerConfig,
    SwapBrakeConfig,
)
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMManager, VRAMTracker
from tests.conftest import make_request

GIB = 1024**3

# Brake-neutral: these tests exercise the VRAM gates, not the swap brake.
_NEUTRAL_BRAKE = SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=1_000_000.0)


def _desktop_config(models: dict[str, float] | None = None) -> BrokerConfig:
    """The reference machine's shape: 32 GB card, 3.5 GB headroom, 3.5 GB desktop."""
    return BrokerConfig(
        gpu=GPUConfig(
            total_vram_gb=32.0, headroom_gb=3.5, non_ollama_reserve_gb=3.5,
            max_temperature_c=82,
        ),
        scheduler=SchedulerConfig(cooldown_seconds=0.05, swap_brake=_NEUTRAL_BRAKE),
        models={name: ModelInfo(vram_gb=gb) for name, gb in (models or {}).items()},
    )


def _cool_gpu() -> GPUStatus:
    return GPUStatus(
        temperature_c=50, vram_used_mb=4000, vram_free_mb=28000,
        vram_total_mb=32000, power_draw_watts=150.0,
    )


async def _dispatch(request: object, needs_swap: bool = True) -> None:
    return None


def _tracker_with_disk_sizes(config: BrokerConfig, **sizes_gb: float) -> VRAMTracker:
    tracker = VRAMTracker(config)
    tracker._disk_size_gb = {name.replace("__", ":"): gb for name, gb in sizes_gb.items()}
    tracker._disk_sizes_fetched_at = time.time()
    return tracker


class TestOneBudget:
    def test_budget_subtracts_the_desktop_reserve(self) -> None:
        assert _desktop_config().gpu.max_vram_gb == pytest.approx(25.0)

    def test_hardware_margin_is_a_floor_under_headroom(self) -> None:
        gpu = GPUConfig(total_vram_gb=32.0, headroom_gb=1.0, hardware_margin_gb=2.0)

        assert gpu.max_vram_gb == pytest.approx(30.0)

    def test_the_ledger_offers_exactly_the_budget(self) -> None:
        config = _desktop_config()

        manager = VRAMManager.for_config(VRAMTracker(config))

        assert manager.available_vram == pytest.approx(config.gpu.max_vram_gb * GIB, abs=2)

    def test_the_ledger_follows_headroom_not_a_fixed_percentage(self) -> None:
        """6 GB headroom on 32 GB is 26 GB usable, not the 28.8 GB a 10% margin gave."""
        config = BrokerConfig(gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0))

        manager = VRAMManager.for_config(VRAMTracker(config))

        assert manager.available_vram == pytest.approx(26.0 * GIB, abs=2)

    @pytest.mark.asyncio
    async def test_admission_refuses_what_the_ledger_cannot_hold(self) -> None:
        """26 GB passed the old 28.5 GB admission check but not the 25.3 GB ledger."""
        tracker = VRAMTracker(_desktop_config({"mid:30b": 26.0}))

        with patch.object(tracker, "get_loaded_models", AsyncMock(return_value=[])), \
             patch("bastion.vram.query_gpu_status", AsyncMock(return_value=_cool_gpu())):
            ok, reason = await tracker.can_load_model("mid:30b")

        assert ok is False
        assert "budget" in reason


class TestOneEstimate:
    def test_pinned_check_sizes_an_undeclared_model_like_admission(self) -> None:
        config = _desktop_config()
        tracker = _tracker_with_disk_sizes(config, big__30b=17.3)
        sched = Scheduler(config, AffinityQueue(config.scheduler), tracker, _dispatch)

        assert sched._candidate_vram_gb("big:30b") == pytest.approx(17.3 * 1.25)

    @pytest.mark.asyncio
    async def test_swap_reservation_books_the_estimate_not_the_flat_default(self) -> None:
        config = _desktop_config()
        tracker = _tracker_with_disk_sizes(config, big__30b=17.3)
        queue = AffinityQueue(config.scheduler)
        queue.enqueue(make_request(model="big:30b"))
        manager = VRAMManager(tracker, 32 * GIB, safety_margin_pct=10.0)

        with patch.object(tracker, "get_loaded_models", AsyncMock(return_value=[])), \
             patch(
                 "bastion.scheduler.check_gpu_safe",
                 AsyncMock(return_value=(False, "stop right after the reservation")),
             ), \
             patch.object(tracker, "log_vram_snapshot", AsyncMock()), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=30.0)), \
             patch.object(manager, "reserve", wraps=manager.reserve) as reserve:
            sched = Scheduler(config, queue, tracker, _dispatch, vram_manager=manager)
            sched._last_swap_time = 0.0
            result = await sched._handle_swap_dispatch(queue.pick_next(None))

        assert result is False  # the GPU gate stopped it after reserving
        assert reserve.await_args.args[1] == int(17.3 * 1.25 * GIB)

    @pytest.mark.asyncio
    async def test_a_model_bigger_than_the_whole_budget_is_refused_without_evicting(
        self,
    ) -> None:
        """No eviction can make room, so none may happen; latch so the proxy sheds."""
        config = _desktop_config({"qwen3:14b": 9.3, "huge:70b": 30.0})
        tracker = VRAMTracker(config)
        queue = AffinityQueue(config.scheduler)
        queue.enqueue(make_request(model="huge:70b"))
        manager = VRAMManager.for_config(tracker)
        manager.wait_for_vram_convergence = AsyncMock(return_value=True)  # type: ignore[method-assign]
        resident = [LoadedModel(name="qwen3:14b", vram_gb=9.3)]

        with patch.object(tracker, "get_loaded_models", AsyncMock(return_value=resident)), \
             patch("bastion.scheduler.check_gpu_safe", AsyncMock(return_value=(True, "ok"))), \
             patch.object(tracker, "log_vram_snapshot", AsyncMock()), \
             patch.object(tracker, "can_load_model", AsyncMock(return_value=(False, "no room"))), \
             patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=20.0)):
            sched = Scheduler(config, queue, tracker, _dispatch, vram_manager=manager)
            sched._last_swap_time = 0.0
            unload = AsyncMock(return_value=True)
            sched._unload_model = unload  # type: ignore[method-assign]
            result = await sched._handle_swap_dispatch(queue.pick_next(None))

        assert result is False
        unload.assert_not_awaited()
        assert sched.swap_brake.is_latched("huge:70b")


def _swap_patches(tracker: VRAMTracker, resident: list[LoadedModel] | None = None):
    """The patches a swap needs to reach the VRAM gates without real hardware."""
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch.object(
        tracker, "get_loaded_models", AsyncMock(return_value=resident or []),
    ))
    stack.enter_context(
        patch("bastion.scheduler.check_gpu_safe", AsyncMock(return_value=(True, "ok"))),
    )
    stack.enter_context(patch.object(tracker, "log_vram_snapshot", AsyncMock()))
    stack.enter_context(patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=30.0)))
    return stack


class TestRefusedModelsDoNotBlockTheQueue:
    @pytest.mark.asyncio
    async def test_a_refused_models_queued_requests_are_failed_at_once(self) -> None:
        """Left queued, the oldest request keeps winning the pick and blocks every
        other swap until the queue timeout."""
        config = _desktop_config({"huge:70b": 30.0, "small:8b": 5.0})
        tracker = VRAMTracker(config)
        queue = AffinityQueue(config.scheduler)
        huge = make_request(model="huge:70b")
        queue.enqueue(huge)
        queue.enqueue(make_request(model="small:8b"))
        rejected: list[tuple[str, str]] = []

        with _swap_patches(tracker):
            sched = Scheduler(
                config, queue, tracker, _dispatch, vram_manager=VRAMManager.for_config(tracker),
            )
            sched._reject_fn = lambda rid, reason: rejected.append((rid, reason))
            sched._last_swap_time = 0.0
            await sched._handle_swap_dispatch(huge)

        assert rejected == [(huge.id, "exceeds_vram_budget")]
        assert queue.model_queue_size("huge:70b") == 0
        assert queue.pick_next(None).model == "small:8b"

    def test_the_server_marks_the_waiting_grant_with_the_reason(self) -> None:
        import asyncio

        grant, done = asyncio.Event(), asyncio.Event()
        srv._pending_grants["rid-1"] = grant
        srv._pending_completions["rid-1"] = done

        srv._dispatch_error_cleanup("rid-1", "exceeds_vram_budget")

        assert grant.is_set() and done.is_set()
        assert grant.rejected == "exceeds_vram_budget"  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_refusal_is_named_before_the_pinned_set_check(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A model too big for the whole card is reported as that, not as a pin clash."""
        config = _desktop_config({"qwen3:14b": 9.3, "huge:70b": 30.0})
        tracker = VRAMTracker(config)
        queue = AffinityQueue(config.scheduler)
        huge = make_request(model="huge:70b")
        queue.enqueue(huge)
        tracker._pinned = {"qwen3:14b"}
        resident = [LoadedModel(name="qwen3:14b", vram_gb=9.3)]

        with _swap_patches(tracker, resident), caplog.at_level(logging.WARNING):
            sched = Scheduler(
                config, queue, tracker, _dispatch, vram_manager=VRAMManager.for_config(tracker),
            )
            sched._last_swap_time = 0.0
            await sched._handle_swap_dispatch(huge)

        assert "more than the whole" in caplog.text
        assert "externally pinned" not in caplog.text

    @pytest.mark.asyncio
    async def test_refusing_an_estimated_model_says_how_to_declare_it(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = _desktop_config()
        tracker = _tracker_with_disk_sizes(config, big__32b=21.0)  # x1.25 = 26.25 > 25
        queue = AffinityQueue(config.scheduler)
        big = make_request(model="big:32b")
        queue.enqueue(big)

        with _swap_patches(tracker), caplog.at_level(logging.WARNING):
            sched = Scheduler(
                config, queue, tracker, _dispatch, vram_manager=VRAMManager.for_config(tracker),
            )
            sched._last_swap_time = 0.0
            result = await sched._handle_swap_dispatch(big)

        assert result is False
        refusal = [r.getMessage() for r in caplog.records if "Refusing" in r.getMessage()]
        assert refusal and "estimate" in refusal[0] and "vram_gb" in refusal[0]


class TestBudgetSanity:
    def test_an_explicit_zero_total_still_auto_detects(self) -> None:
        """Older example configs, and so many a user's own, have total_vram_gb: 0."""
        config = BrokerConfig(gpu=GPUConfig(total_vram_gb=0.0, headroom_gb=6.0))
        smi = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="NVIDIA GeForce RTX 5090, 32607, 575\n", stderr="",
        )

        with patch("bastion.config.subprocess.run", return_value=smi):
            resolve_gpu_defaults(config, explicit_fields={"total_vram_gb", "headroom_gb"})

        assert config.gpu.total_vram_gb == pytest.approx(31.8)

    def test_an_explicit_nonzero_total_is_kept(self) -> None:
        config = BrokerConfig(gpu=GPUConfig(total_vram_gb=24.0))
        smi = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="NVIDIA GeForce RTX 5090, 32607, 575\n", stderr="",
        )

        with patch("bastion.config.subprocess.run", return_value=smi):
            resolve_gpu_defaults(config, explicit_fields={"total_vram_gb"})

        assert config.gpu.total_vram_gb == pytest.approx(24.0)

    def test_a_non_positive_budget_is_logged_as_an_error(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = BrokerConfig(gpu=GPUConfig(total_vram_gb=4.0, headroom_gb=6.0))

        with caplog.at_level(logging.ERROR):
            VRAMManager.for_config(VRAMTracker(config))

        assert any(
            r.levelno == logging.ERROR and "budget" in r.getMessage() for r in caplog.records
        )
