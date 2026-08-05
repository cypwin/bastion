"""Disk-size estimation (B) and estimate-vs-measured drift reporting (A).

An undeclared model used to book ``gpu.default_vram_estimate_gb`` regardless of
its real size — the same 10 GB for a 2 GB model and an 80 GB one. For 30b-class
models that under-books by 7-9 GB, so the ledger can admit a load that cannot
fit and only the nvidia-smi hardware gate stands between it and an OOM. Ollama
already reports on-disk size via ``/api/tags``, so it is used when available.

Separately, ``/api/ps`` reports ``size_vram`` — real resident bytes — on every
poll. That measurement was previously discarded; it is now compared against
what the ledger booked so a wrong or missing registry entry surfaces.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from bastion.models import BrokerConfig, GPUConfig, ModelInfo
from bastion.vram import VRAMTracker

GB = 1024**3


def _config(**gpu: object) -> BrokerConfig:
    return BrokerConfig(
        gpu=GPUConfig(total_vram_gb=32.0, headroom_gb=6.0, **gpu),  # type: ignore[arg-type]
        models={"declared:8b": ModelInfo(vram_gb=4.5)},
    )


def _tags_response(**sizes_gb: float) -> httpx.Response:
    return httpx.Response(
        200,
        json={"models": [
            {"name": n.replace("__", ":"), "size": int(g * GB)}
            for n, g in sizes_gb.items()
        ]},
        request=httpx.Request("GET", "http://mock"),
    )


# --------------------------------------------------------------------------
# B — estimate from disk size
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_undeclared_model_is_sized_from_disk_not_the_flat_default() -> None:
    """A 30b-class model must not book the 10 GB default."""
    tracker = VRAMTracker(_config(default_vram_estimate_gb=10.0, disk_size_vram_factor=1.25))
    with patch.object(
        tracker._http, "get", new_callable=AsyncMock,
        return_value=_tags_response(**{"big__30b": 17.3}),
    ):
        await tracker.refresh_disk_sizes()

    estimate = tracker._estimate_vram("big:30b")

    assert estimate == pytest.approx(17.3 * 1.25)
    assert estimate > 10.0, "must not under-book relative to the flat default"


@pytest.mark.asyncio
async def test_small_undeclared_model_is_not_over_booked() -> None:
    """The same path fixes the wasteful direction too."""
    tracker = VRAMTracker(_config(default_vram_estimate_gb=10.0, disk_size_vram_factor=1.25))
    with patch.object(
        tracker._http, "get", new_callable=AsyncMock,
        return_value=_tags_response(**{"tiny__3b": 2.0}),
    ):
        await tracker.refresh_disk_sizes()

    assert tracker._estimate_vram("tiny:3b") == pytest.approx(2.5)


@pytest.mark.asyncio
async def test_disk_size_lookup_tolerates_latest_normalisation() -> None:
    tracker = VRAMTracker(_config())
    with patch.object(
        tracker._http, "get", new_callable=AsyncMock,
        return_value=_tags_response(**{"model__latest": 4.0}),
    ):
        await tracker.refresh_disk_sizes()

    assert tracker._disk_size_lookup("model") == pytest.approx(4.0)
    assert tracker._disk_size_lookup("model:latest") == pytest.approx(4.0)


def test_falls_back_to_the_flat_default_without_disk_data() -> None:
    """No /api/tags data (fetch failed, or Ollama unreachable) -> old behaviour."""
    tracker = VRAMTracker(_config(default_vram_estimate_gb=10.0))

    assert tracker._estimate_vram("unknown:7b") == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_disk_estimation_can_be_disabled() -> None:
    tracker = VRAMTracker(_config(estimate_from_disk_size=False, default_vram_estimate_gb=10.0))
    with patch.object(
        tracker._http, "get", new_callable=AsyncMock,
        return_value=_tags_response(**{"big__30b": 17.3}),
    ):
        await tracker.refresh_disk_sizes()

    assert tracker._estimate_vram("big:30b") == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_declared_models_still_win_over_disk_size() -> None:
    """Explicit configuration must not be overridden by a heuristic."""
    tracker = VRAMTracker(_config())
    with patch.object(
        tracker._http, "get", new_callable=AsyncMock,
        return_value=_tags_response(**{"declared__8b": 99.0}),
    ):
        await tracker.refresh_disk_sizes()

    assert tracker._estimate_vram("declared:8b") == pytest.approx(4.5)


@pytest.mark.asyncio
async def test_refresh_never_raises_on_a_failing_ollama() -> None:
    """Estimation is an aid; a failure must not affect admission."""
    tracker = VRAMTracker(_config())
    with patch.object(
        tracker._http, "get", new_callable=AsyncMock,
        side_effect=httpx.ConnectError("down"),
    ):
        await tracker.refresh_disk_sizes()

    assert tracker._disk_size_gb == {}


# --------------------------------------------------------------------------
# A — drift reporting
# --------------------------------------------------------------------------

def test_under_booking_is_reported_and_named_as_such(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The dangerous direction must say so explicitly."""
    tracker = VRAMTracker(_config())

    with caplog.at_level(logging.WARNING):
        tracker.report_drift("big:30b", measured_gb=18.0, booked_gb=10.0)

    assert "UNDER-booked" in caplog.text
    assert "big:30b" in caplog.text


def test_over_booking_is_reported_distinctly(caplog: pytest.LogCaptureFixture) -> None:
    tracker = VRAMTracker(_config())

    with caplog.at_level(logging.WARNING):
        tracker.report_drift("tiny:3b", measured_gb=2.2, booked_gb=10.0)

    assert "over-booked" in caplog.text
    assert "UNDER-booked" not in caplog.text


def test_drift_is_reported_once_per_model(caplog: pytest.LogCaptureFixture) -> None:
    """Residency is polled every couple of seconds; this must not spam."""
    tracker = VRAMTracker(_config())

    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            tracker.report_drift("big:30b", measured_gb=18.0, booked_gb=10.0)

    # Count records, not name occurrences — the message names the model twice.
    drift_records = [r for r in caplog.records if "drift" in r.getMessage()]
    assert len(drift_records) == 1


def test_small_divergence_is_not_reported(caplog: pytest.LogCaptureFixture) -> None:
    """Both a percentage and an absolute floor must be exceeded."""
    tracker = VRAMTracker(_config(vram_drift_warn_pct=25.0, vram_drift_warn_min_gb=1.0))

    with caplog.at_level(logging.WARNING):
        tracker.report_drift("declared:8b", measured_gb=4.7, booked_gb=4.5)  # 4%
        tracker.report_drift("tiny:1b", measured_gb=0.9, booked_gb=0.5)      # 80% but 0.4GB

    assert caplog.text == ""


def test_undeclared_model_drift_suggests_declaring_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracker = VRAMTracker(_config())

    with caplog.at_level(logging.WARNING):
        tracker.report_drift("nowhere:30b", measured_gb=18.0, booked_gb=10.0)

    assert "undeclared" in caplog.text
    assert "vram_gb: 18.0" in caplog.text
