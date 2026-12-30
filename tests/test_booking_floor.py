"""What a loaded model is booked at, when Ollama's figure for it is far too small.

``size_vram`` in ``/api/ps`` is a sum of lines from the model server's log. It leaves
parts out, and it has been a few per cent of what the card really held.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from tests.ollama_that_swaps import GB, Ollama, broker_for


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "only its file is known"])
@pytest.mark.parametrize("loaded_by", ["the broker", "another program"])
def test_a_booking_does_not_follow_a_figure_that_can_not_be_true(
    declared: bool, loaded_by: str, tmp_path: Path,
) -> None:
    ollama = Ollama(tmp_path, big__27b=13.0, next__13b=9.5)
    ollama.says_on_card["big:27b"] = 0.6
    models: dict[str, Any] = {"big:27b": {"vram_gb": 14.0}} if declared else {}
    if loaded_by == "another program":
        ollama.has_loaded("big:27b")
    with broker_for(ollama, models=models) as broker:
        assert broker.ask("big:27b").status_code == 200
        time.sleep(1.5)  # the ledger compares itself with Ollama's list once a second
        ledger = broker.http.get("/broker/vram").json()
        least = 14.0 if declared else 13.0
        assert ledger["model_allocations"]["big:27b"] / GB >= least - 0.01
        # 22 GB for models, so the next one does not fit beside it.
        refused = broker.http.post("/broker/preload", json={"model": "next:13b"})
        assert refused.status_code == 409
        assert "drift" not in broker.log, "nobody is told to book less"
        status = broker.http.get("/broker/status").json()
        assert status["loaded_models"][0]["size_vram"] / GB < 0.7, "it still says what Ollama said"


def test_a_model_that_takes_more_than_declared_is_booked_at_what_it_takes(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, big__27b=13.0)
    with broker_for(ollama, models={"big:27b": {"vram_gb": 9.0}}) as broker:
        assert broker.ask("big:27b").status_code == 200
        time.sleep(1.5)
        ledger = broker.http.get("/broker/vram").json()
        assert ledger["model_allocations"]["big:27b"] / GB == pytest.approx(13.0, abs=0.01)
        assert "UNDER-booked" in broker.log


def test_the_log_says_when_only_the_declared_sizes_keep_two_models_apart(tmp_path: Path) -> None:
    ollama = Ollama(tmp_path, chat__13b=12.0, code__8b=8.0)
    models = {"chat:13b": {"vram_gb": 14.0}, "code:8b": {"vram_gb": 8.5}}
    with broker_for(ollama, models=models) as broker:
        for model in ("chat:13b", "code:8b") * 2:
            assert broker.ask(model).status_code == 200
        assert broker.log.count("would fit by Ollama's figures") == 2, "once for each"
        assert "chat:13b: 14.0" in broker.log


def test_control_two_models_that_can_not_fit_are_swapped_without_that_advice(
    tmp_path: Path,
) -> None:
    ollama = Ollama(tmp_path, one__13b=12.0, other__13b=12.0)
    with broker_for(ollama) as broker:
        for model in ("one:13b", "other:13b"):
            assert broker.ask(model).status_code == 200
        assert "would fit by Ollama's figures" not in broker.log


def test_a_file_larger_than_the_card_is_not_the_least_a_model_takes(tmp_path: Path) -> None:
    """Most of it runs from RAM. Booked with the whole file, it kept every model out."""
    ollama = Ollama(tmp_path, moe__120b=60.0, embed__1b=1.0)
    ollama.in_ram["moe:120b"] = 46.0
    ollama.keep_alive = 24 * 3600.0
    ollama.has_loaded("moe:120b")
    with broker_for(ollama) as broker:
        time.sleep(1.5)
        ledger = broker.http.get("/broker/vram").json()
        assert ledger["model_allocations"]["moe:120b"] / GB == pytest.approx(14.0, abs=0.01)
        assert broker.ask("embed:1b").status_code == 200
