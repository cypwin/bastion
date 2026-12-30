"""With several NVIDIA cards BASTION watches one, says which, and can be told which one.

A small card for the screens is often the first. Unnoticed, its 4 GB become the budget and
no model fits, or the big card overheats while the small one is reported as cool.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import bastion.gpu.nvidia as nvidia
import bastion.server as server
from bastion.models import BrokerConfig, GPUConfig, GPUReading
from bastion.stress import StressConfig, check_prerequisites
from tests.live_card import (
    Machine,
    card,
    environment,
    ollama,
    running_broker,
    screen_text,
)

SMALL = card("NVIDIA T400 4GB", 4096, heat=45, used_mb=10)
BIG = card("NVIDIA GeForce RTX 3090", 24576, heat=97, used_mb=20000)
MODELS = {"tiny:1b": {"vram_gb": 1.0}}


@pytest.fixture(autouse=True)
def _first_card() -> Any:
    yield
    nvidia.watch_card(0)


def _wait_for(broker: Any, words: str) -> str:
    """The broker's log, once *words* are in it. The cards are listed right after the start."""
    for _ in range(100):
        if words in broker.log:
            break
        time.sleep(0.1)
    return broker.log


def test_two_cards_and_no_choice_is_said_at_start(tmp_path: Path) -> None:
    with running_broker(Machine(tmp_path, SMALL, BIG), models=MODELS) as broker:
        log = _wait_for(broker, "Found 2")
        lines = [line for line in log.splitlines() if "Found 2 NVIDIA cards" in line]
        status = broker.status()["gpu"]
    assert len(lines) == 1, log[-2000:]
    assert "WARNING" in lines[0]
    assert "watching only card 0 (NVIDIA T400 4GB)" in lines[0] and "gpu.index" in lines[0]
    assert (status["gpu_index"], status["cards_found"]) == (0, 2)


def test_the_chosen_card_is_the_one_that_counts(tmp_path: Path) -> None:
    """Its size is the budget, its heat stops the work, and nothing has to be warned about."""
    machine = Machine(tmp_path, SMALL, BIG)
    with running_broker(machine, gpu={"index": 1}, models=MODELS) as broker:
        log = _wait_for(broker, "Found 2")
        status = broker.status()
        assert status["gpu"]["temperature_c"] == 97
        assert status["gpu"]["gpu_index"] == 1
        assert status["gpu"]["vram_total_mb"] == 24576
        assert status["max_vram_gb"] == 18.0  # 24 GB less the 6 GB of headroom
        assert status["gpu_is_safe"] is False
        health = httpx.get(f"{broker.url}/broker/health", trust_env=False).json()
        assert "97" in health["reason"]

        machine.heat(50, number=1)
        machine.heat(97, number=0)  # nobody's business now
        answer = httpx.post(
            f"{broker.url}/api/generate", json={"model": "tiny:1b", "prompt": "hi"},
            timeout=60, trust_env=False,
        )
        assert answer.status_code == 200, answer.text
        gauges = httpx.get(f"{broker.url}/broker/metrics", trust_env=False).text
    line = next(line for line in log.splitlines() if "Found 2 NVIDIA cards" in line)
    assert "INFO" in line and "watching only card 1 (NVIDIA GeForce RTX 3090)" in line
    assert 'bastion_vram_used_mb{gpu_index="1"}' in gauges
    assert 'gpu_index="0"' not in gauges


async def test_the_card_panel_says_that_there_are_other_cards(tmp_path: Path) -> None:
    machine = Machine(tmp_path, card("NVIDIA T400 4GB", 4096), card("NVIDIA A40", 46068))
    with running_broker(machine, gpu={"index": 1}) as broker:
        for _ in range(100):
            if broker.status()["gpu"]["cards_found"]:
                break
            await asyncio.sleep(0.1)
        assert "GPU card 1 (1 more, not watched)" in await screen_text(broker.url)


def test_control_one_card_is_no_news(tmp_path: Path) -> None:
    with running_broker(Machine(tmp_path, BIG | {"temperature.gpu": 45})) as broker:
        for _ in range(100):
            if broker.status()["gpu"]["cards_found"]:
                break
        status = broker.status()["gpu"]
        log = broker.log
    assert (status["gpu_index"], status["cards_found"]) == (0, 1)
    assert "NVIDIA cards" not in log


def _validate(tmp_path: Path, config: str, *cards: dict[str, Any]) -> tuple[int, str]:
    machine = Machine(tmp_path, *cards)
    with ollama() as port:
        path = machine.folder / "broker.yaml"
        path.write_text(f"ollama:\n  port: {port}\n{config}")
        done = subprocess.run(
            [sys.executable, "-m", "bastion", "--validate", "--config", str(path)],
            capture_output=True, text=True, timeout=60, check=False,
            env=environment(machine), cwd=machine.folder,
        )
    return done.returncode, done.stdout


def _line(output: str, name: str) -> str:
    return next((line for line in output.splitlines() if f" {name}: " in line), "")


def test_validate_names_the_card_nobody_watches(tmp_path: Path) -> None:
    _code, output = _validate(tmp_path, "", SMALL, BIG)
    line = _line(output, "NVIDIA cards")
    assert line.startswith("[WARN]"), output
    assert "Found 2" in line and "only card 0 (NVIDIA T400 4GB)" in line and "gpu.index" in line


def test_validate_checks_the_chosen_card(tmp_path: Path) -> None:
    _code, output = _validate(tmp_path, "gpu:\n  index: 1\n", SMALL, BIG)
    assert _line(output, "NVIDIA cards").startswith("[PASS]"), output
    assert "NVIDIA GeForce RTX 3090, 24576 MB" in _line(output, "NVIDIA GPU")


def test_validate_fails_on_a_card_that_is_not_there(tmp_path: Path) -> None:
    code, output = _validate(tmp_path, "gpu:\n  index: 2\n", SMALL, BIG)
    assert code == 1
    assert _line(output, "NVIDIA GPU").startswith("[FAIL]"), output
    line = _line(output, "NVIDIA cards")
    assert line.startswith("[FAIL]") and "gpu.index is 2" in line and "is 1" in line


def test_control_validate_says_nothing_about_one_card(tmp_path: Path) -> None:
    _code, output = _validate(tmp_path, "", BIG)
    assert _line(output, "NVIDIA GPU").startswith("[PASS]"), output
    assert "NVIDIA cards" not in output


async def test_the_stress_test_measures_the_card_the_broker_watches(tmp_path: Path) -> None:
    with running_broker(Machine(tmp_path, SMALL, BIG), gpu={"index": 1}) as broker:
        await check_prerequisites(StressConfig(bastion_url=broker.url))
    assert nvidia.ask_card("--query-gpu=name")[-2:] == ["-i", "1"]


@pytest.mark.parametrize("there", [True, False], ids=["then it fails", "it was never there"])
async def test_an_unreadable_card_keeps_its_number(there: bool, tmp_path: Path) -> None:
    """The stress test takes its card from this answer, and would measure the first one."""
    machine = Machine(tmp_path, *([SMALL, BIG] if there else [SMALL]))
    with running_broker(machine, gpu={"index": 1}) as broker:
        assert broker.status()["gpu"]["gpu_index"] == 1
        machine.change(lost=there)
        for _ in range(100):
            if broker.status()["gpu_state"] == "unknown":
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(2.5)  # past the broker's own next reading
        for _ in range(3):
            status = broker.status()
            assert status["gpu_state"] == "unknown"
            assert status["gpu"]["gpu_index"] == 1
        health = httpx.get(f"{broker.url}/broker/health", trust_env=False).json()
        assert health["gpu"]["gpu_index"] == 1
        await check_prerequisites(StressConfig(bastion_url=broker.url))
    assert nvidia.ask_card("--query-gpu=name")[-2:] == ["-i", "1"]


async def test_a_reading_that_crashed_names_the_watched_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_config", BrokerConfig(gpu=GPUConfig(index=1)))
    monkeypatch.setattr(server, "query_gpu_status", AsyncMock(side_effect=RuntimeError("bug")))
    snapshot = await server._collect_machine_snapshot(1)
    assert snapshot.gpu.reading is GPUReading.UNKNOWN
    assert snapshot.gpu.gpu_index == 1
