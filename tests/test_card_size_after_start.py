"""A broker that starts while the card can't be read must not keep its guess.

With ``gpu.total_vram_gb: 0`` the broker asks ``nvidia-smi`` for the card's size
once, at start-up. When that failed it assumed 8 GB and a 300 W limit, and kept
both until someone restarted it: a 32 GB card then refused every model over 2 GB,
long after it could be read again.

Now the first good reading brings both figures, before any load is judged on the
guess. They come out of the reading itself. A first version asked ``nvidia-smi`` a
second time, and a card that hung on that query held up the scheduler with it.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bastion.server as server
from bastion import health
from bastion.config import load_config, resolve_gpu_defaults
from bastion.models import (
    BrokerConfig,
    GPUConfig,
    GPUReading,
    GPUStatus,
    ModelInfo,
    QueuedRequest,
    SchedulerConfig,
    SwapBrakeConfig,
)
from bastion.queue import AffinityQueue
from bastion.scheduler import Scheduler
from bastion.vram import VRAMManager, VRAMTracker

GB = 1024**3
GOOD = GPUStatus(
    reading=GPUReading.OK, temperature_c=40, vram_used_mb=500, vram_free_mb=32000,
    vram_total_mb=32607, power_draw_watts=30.0, power_limit_watts=575.0,
)
LOST = GPUStatus(reading=GPUReading.UNKNOWN, reading_error="Unknown Error")


class _Card:
    """``nvidia-smi`` for both callers: the start-up query and the status query."""

    def __init__(self) -> None:
        self.readable = False
        self.answer = "NVIDIA GeForce RTX 5090, 32607, 575"
        self.size_queries = 0
        self.installed = True
        self.reading = GOOD

    def run(self, *_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.size_queries += 1
        if not self.installed:
            raise FileNotFoundError("nvidia-smi")
        if not self.readable:
            return subprocess.CompletedProcess([], 9, "", "Unable to determine the device handle")
        return subprocess.CompletedProcess([], 0, self.answer + "\n", "")

    async def query_status(self, _timeout: float = 5) -> GPUStatus:
        return self.reading if self.readable else LOST


@pytest.fixture
def card() -> Iterator[_Card]:
    fake = _Card()
    saved = server._vram_manager
    health.reset_gpu_readings()
    with (
        patch("bastion.config.subprocess.run", side_effect=fake.run),
        patch("bastion.health.get_backend", return_value=fake),
    ):
        yield fake
    server._vram_manager = saved
    health.reset_gpu_readings()


def _start(config: BrokerConfig, explicit: set[str] | None = None) -> VRAMManager:
    """The parts of a start-up that decide and use the card's size."""
    resolve_gpu_defaults(config, explicit_fields=explicit)
    server._vram_manager = VRAMManager.for_config(VRAMTracker(config))
    server.wire_gpu_gate(config)
    return server._vram_manager


@pytest.mark.asyncio
async def test_the_first_good_reading_replaces_the_guess(card: _Card) -> None:
    config = BrokerConfig()
    ledger = _start(config)
    assert (config.gpu.total_vram_gb, config.gpu.max_power_watts) == (8.0, 300.0)

    await health.query_gpu_status()
    assert config.gpu.total_vram_gb == 8.0, "the card still can't be read"

    card.readable = True
    await health.query_gpu_status()
    assert config.gpu.total_vram_gb == pytest.approx(31.8)
    assert config.gpu.max_power_watts == 575.0
    assert (await ledger.status())["total_bytes"] == int(31.8 * GB)
    assert ledger.available_vram == int(31.8 * GB) - 6 * GB

    assert card.size_queries == 1, "only at start-up; the reading brings the rest"
    assert health._catch_up is None, "nothing is left to learn"


@pytest.mark.asyncio
async def test_control_a_card_that_answered_at_the_start_is_not_asked_again(card: _Card) -> None:
    card.readable = True
    config = BrokerConfig()
    _start(config)
    assert config.gpu.total_vram_gb == pytest.approx(31.8)
    asked = card.size_queries
    await health.query_gpu_status()
    assert card.size_queries == asked


@pytest.mark.asyncio
async def test_a_figure_the_operator_set_stays(card: _Card) -> None:
    """Only what was assumed is replaced."""
    config = BrokerConfig(gpu=GPUConfig(total_vram_gb=24.0))
    _start(config, explicit={"total_vram_gb"})
    card.readable = True
    await health.query_gpu_status()
    assert config.gpu.total_vram_gb == 24.0
    assert config.gpu.max_power_watts == 575.0


@pytest.mark.asyncio
async def test_a_figure_from_the_environment_stays(
    card: _Card, monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    monkeypatch.setenv("BASTION_GPU_TOTAL_VRAM_GB", "16")
    monkeypatch.setenv("BASTION_GPU_MAX_POWER_W", "400")
    path = tmp_path / "broker.yaml"
    path.write_text("gpu:\n  total_vram_gb: 0\n")
    config = load_config(path)
    server._vram_manager = VRAMManager.for_config(VRAMTracker(config))
    server.wire_gpu_gate(config)
    card.readable = True
    await health.query_gpu_status()
    assert (config.gpu.total_vram_gb, config.gpu.max_power_watts) == (16.0, 400.0)


@pytest.mark.asyncio
async def test_a_host_without_nvidia_smi_is_asked_once(card: _Card) -> None:
    card.installed = False
    config = BrokerConfig()
    _start(config)
    asked = card.size_queries
    await health.query_gpu_status()
    assert config.gpu.total_vram_gb == 8.0
    card.readable = True  # some other backend reads fine, and its reading has the size
    await health.query_gpu_status()
    assert card.size_queries == asked
    assert config.gpu.total_vram_gb == pytest.approx(31.8)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("missing", "size_gb", "watts"),
    [({"vram_total_mb": None}, 8.0, 575.0), ({"power_limit_watts": None}, 31.8, 300.0)],
)
async def test_a_figure_the_card_does_not_tell_stays_assumed(
    card: _Card, missing: dict[str, None], size_gb: float, watts: float,
) -> None:
    config = BrokerConfig()
    ledger = _start(config)
    card.readable, card.reading = True, GOOD.model_copy(update=missing)
    for _ in range(3):
        await health.query_gpu_status()
    assert config.gpu.total_vram_gb == pytest.approx(size_gb)
    assert config.gpu.max_power_watts == watts
    assert (await ledger.status())["total_bytes"] == int(size_gb * GB)
    assert card.size_queries == 1

    card.reading = GOOD  # it may still come later
    await health.query_gpu_status()
    assert (config.gpu.total_vram_gb, config.gpu.max_power_watts) == (pytest.approx(31.8), 575.0)


@pytest.mark.asyncio
async def test_the_first_request_after_the_card_is_back_is_judged_on_its_real_size(
    card: _Card,
) -> None:
    """On the guess, a 12 GB model is refused for good: more than the whole budget."""
    config = BrokerConfig(
        models={"big:12b": ModelInfo(vram_gb=12.0)},
        scheduler=SchedulerConfig(
            cooldown_seconds=0.0,
            swap_brake=SwapBrakeConfig(min_spacing_seconds=0.0, bucket_capacity=1_000_000.0),
        ),
    )
    ledger = _start(config)
    tracker = ledger._tracker
    tracker.get_loaded_models = AsyncMock(return_value=[])  # type: ignore[method-assign]
    tracker.residency_cache.get_resident_models = AsyncMock(return_value=set())  # type: ignore
    tracker.residency_cache.is_model_resident = AsyncMock(return_value=False)  # type: ignore
    dispatched: list[str] = []
    refused = MagicMock()

    async def dispatch(request: QueuedRequest, needs_swap: bool = True) -> None:
        dispatched.append(request.model)

    queue = AffinityQueue(config.scheduler)
    scheduler = Scheduler(
        config=config, queue=queue, vram_tracker=tracker, dispatch_fn=dispatch,
        vram_manager=ledger,
    )
    scheduler._reject_fn = refused
    queue.enqueue(QueuedRequest(model="big:12b", endpoint="/api/generate", body=b"{}"))
    card.readable = True
    with patch("bastion.vram.get_vram_free_gb", AsyncMock(return_value=31.0)):
        await scheduler._process_tick()
    assert dispatched == ["big:12b"]
    refused.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "size_gb", "watts"),
    [
        ("NVIDIA GeForce RTX 4080 Laptop GPU, 12282, [N/A]", 12.0, 300.0),
        ("NVIDIA GeForce RTX 5090, 32607, 575", 31.8, 575.0),
        ("Some GPU, [N/A], 120", 8.0, 120.0),
    ],
)
def test_one_missing_figure_does_not_cost_the_others(
    card: _Card, answer: str, size_gb: float, watts: float,
) -> None:
    """Laptop cards report no power limit. Theirs were all taken for 8 GB cards."""
    card.readable, card.answer = True, answer
    config = BrokerConfig()
    resolve_gpu_defaults(config)
    assert config.gpu.total_vram_gb == pytest.approx(size_gb)
    assert config.gpu.max_power_watts == watts


@pytest.mark.asyncio
async def test_a_power_limit_that_failed_once_is_not_taken_for_none(card: _Card) -> None:
    """At 300 W, a card that may draw 575 W counts as unsafe the moment it works."""
    card.readable, card.answer = True, "NVIDIA GeForce RTX 5090, 32607, [Unknown Error]"
    config = BrokerConfig()
    _start(config)
    assert (config.gpu.total_vram_gb, config.gpu.max_power_watts) == (pytest.approx(31.8), 300.0)
    await health.query_gpu_status()
    assert config.gpu.max_power_watts == 575.0


@pytest.mark.asyncio
async def test_a_memory_size_that_failed_once_is_read_again(card: _Card) -> None:
    card.readable, card.answer = True, "NVIDIA GeForce RTX 5090, [Unknown Error], 575"
    config = BrokerConfig()
    ledger = _start(config)
    assert (config.gpu.total_vram_gb, config.gpu.max_power_watts) == (8.0, 575.0)
    await health.query_gpu_status()
    assert config.gpu.total_vram_gb == pytest.approx(31.8)
    assert (await ledger.status())["total_bytes"] == int(31.8 * GB)


def test_a_guessed_memory_size_is_said_aloud(
    card: _Card, caplog: pytest.LogCaptureFixture,
) -> None:
    card.readable, card.answer = True, "Some GPU, [N/A], 120"
    with caplog.at_level("WARNING", logger="bastion.config"):
        resolve_gpu_defaults(BrokerConfig())
        resolve_gpu_defaults(BrokerConfig(gpu=GPUConfig(total_vram_gb=24.0)), {"total_vram_gb"})
    (warning,) = [r.getMessage() for r in caplog.records]
    assert "Some GPU" in warning and "8 GB" in warning and "gpu.total_vram_gb" in warning
