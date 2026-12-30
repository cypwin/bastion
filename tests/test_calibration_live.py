"""What a calibration changes, from the stress test to the limits a broker runs with.

Everything here goes through a broker in its own process (see ``live_cli_b``): the
faults were in what the profile did to the operator's limits at the next start, and in
figures the stress test wrote without having measured them.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.live_cli_b import StandInCard, StandInOllama, broker, environment

# What the stress test of 0.6.0 wrote for a healthy card: a swap rate and a number of
# models that it never tried, and three figures from a table or a guess.
NEVER_MEASURED = {
    "safe_swap_rate_per_min": 30,
    "max_concurrent_requests": 8,
    "vram_headroom_mb": 2048,
    "thermal_ceiling_c": 83,
    "cooldown_seconds": 2,
}


def _write_profile(home: Path, calibrated: dict[str, Any]) -> Path:
    path = home / ".config" / "bastion" / "gpu-profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(
        {"gpu": {"name": "Stand-in GPU"}, "calibrated": calibrated},
    ))
    return path


# ── the operator's limits ───────────────────────────────────────────────


def test_a_profile_never_loosens_what_the_operator_set(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    _write_profile(tmp_path, NEVER_MEASURED)
    config = {
        "gpu": {"max_temperature_c": 70, "headroom_gb": 10},
        "scheduler": {
            "max_concurrent_dispatches": 1, "cooldown_seconds": 10,
            "swap_brake": {"refill_per_minute": 2.0},
        },
    }
    with broker(tmp_path, environment(tmp_path, card), config) as running:
        status = running.get("/broker/status")
        log = running.log()
    assert status["max_temperature_c"] == 70
    assert status["max_vram_gb"] == 14.0, "24 GB less the 10 the operator keeps free"
    for kept in (
        "max_temperature_c (70 → 83)", "headroom_gb (10.0 → 2.0)",
        "max_concurrent_dispatches (1 → 8)", "refill_per_minute (2.0 → 30.0)",
    ):
        assert kept in log, "each refused value is named, with both figures"
    assert "cooldown_seconds" not in log, "how long a card took to cool is no pause between loads"


def test_a_profile_never_loosens_a_default_either(tmp_path: Path) -> None:
    """An old profile holds a rate that nobody tried, and it must not lift the brake."""
    card = StandInCard(tmp_path)
    _write_profile(tmp_path, NEVER_MEASURED)
    with broker(tmp_path, environment(tmp_path, card), {}) as running:
        status = running.get("/broker/status")
        log = running.log()
    assert status["max_vram_gb"] == 18.0
    assert "refill_per_minute (5.0 → 30.0)" in log
    assert "swap_rate_critical_threshold (6 → 30)" in log
    assert "max_concurrent_dispatches (3 → 8)" in log


@pytest.mark.parametrize("config", [None, {}], ids=["no config file", "an empty config file"])
def test_a_tighter_profile_counts_with_and_without_a_config_file(
    config: dict[str, Any] | None, tmp_path: Path,
) -> None:
    if config is None and Path("/etc/bastion/broker.yaml").exists():
        pytest.skip("this host has a system-wide config")
    card = StandInCard(tmp_path)
    _write_profile(tmp_path, {"thermal_ceiling_c": 71, "vram_headroom_mb": 8192})
    with broker(tmp_path, environment(tmp_path, card), config) as running:
        status = running.get("/broker/status")
        log = running.log()
    assert status["max_temperature_c"] == 71
    assert status["max_vram_gb"] == 16.0
    assert "max_temperature_c (83 → 71)" in log


def test_an_environment_variable_has_the_last_word(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    _write_profile(tmp_path, {"thermal_ceiling_c": 71})
    env = environment(tmp_path, card, BASTION_GPU_MAX_TEMP_C="78")
    with broker(tmp_path, env, {"gpu": {"max_temperature_c": 80}}) as running:
        assert running.get("/broker/status")["max_temperature_c"] == 78


# ── the stress test itself ──────────────────────────────────────────────

# The brake is out of the way and the pauses are short, so that a run takes seconds.
QUICK_BROKER: dict[str, Any] = {
    "scheduler": {
        "cooldown_seconds": 0.0, "loop_interval_seconds": 0.02,
        "residency_cache_ttl_seconds": 0.05,
        "swap_rate_warn_threshold": 1000, "swap_rate_critical_threshold": 1001,
        "swap_brake": {
            "min_spacing_seconds": 0.0, "bucket_capacity": 1000, "refill_per_minute": 60000,
        },
    },
}
# The command as a user gives it, only with shorter waits.
QUICK_RUN = """
from functools import partial
from bastion import stress
stress.StressConfig = partial(
    stress.StressConfig, baseline_duration_s=0.2, sample_interval_s=0.1,
    swap_pauses_s=PAUSES, swaps_per_step=4,
)
from bastion.__main__ import main
main()
"""
GB = 1024**3


def _calibrate(
    tmp_path: Path, card: StandInCard, ollama: StandInOllama,
    gpu: dict[str, Any] | None = None, scheduler: dict[str, Any] | None = None,
    answers: str = "\n" * 10, pauses: tuple[float, ...] = (1.0, 0.1),
    folder: Path | None = None, options: tuple[str, ...] = (),
    once_up: Callable[[], None] = lambda: None,
) -> tuple[str, dict[str, Any] | None]:
    """Run every phase against a live broker; give back what it said and what it wrote.

    The test runs in *folder*, by default the one where the broker's config lies.
    """
    env = environment(tmp_path, card, ollama.port)
    config = {"scheduler": {**QUICK_BROKER["scheduler"], **(scheduler or {})}, "gpu": gpu or {}}
    with broker(tmp_path, env, config) as running:
        once_up()
        run = subprocess.run(
            [sys.executable, "-c", QUICK_RUN.replace("PAUSES", repr(pauses)), "--stress-test",
             "--port", running.url.rpartition(":")[2], *options],
            cwd=folder or tmp_path, env=env, input=f"I understand\n{answers}",
            capture_output=True, text=True, timeout=120,
        )
    assert run.returncode == 0, run.stderr
    path = tmp_path / ".config" / "bastion" / "gpu-profile.yaml"
    return run.stdout, yaml.safe_load(path.read_text()) if path.exists() else None


def _models() -> dict[str, int]:
    return {"small:1b": 1 * GB, "other:1b": 2 * GB}


def test_a_healthy_card_gets_no_new_limits(tmp_path: Path) -> None:
    """Nothing was found, so nothing is written: neither a rate nor a guess."""
    card = StandInCard(tmp_path)
    with StandInOllama(_models()) as ollama:
        said, profile = _calibrate(tmp_path, card, ollama)
        loads = len(ollama.loads)
        together = ollama.most_running
    assert profile is not None, said
    assert profile["calibrated"] == {}
    assert profile["measured"]["swaps"] == 8
    assert loads >= 8, "each counted swap really loaded a model"
    assert together == 1, "BASTION runs one request per model, so no number of models was tried"
    assert "found no limit" in said


def _heats_up(card: StandInCard, ollama: StandInOllama) -> Callable[[], None]:
    """A weak card: hot once loads come clearly faster than in the slow step, cool when empty.

    The first run's slow step is the measure, and not a time in seconds. On a slow
    machine every load takes longer, and only the pauses still tell the steps apart:
    two of them are 1.8 s shorter in the fast step, and half of that is enough here.
    """

    def heat() -> None:
        at = [at for at, _name in ollama.loads]
        fast = len(at) > 6 and at[-1] - at[-3] < 2 * (at[4] - at[1]) / 3 - 0.9
        card.set_temperature(80 if fast and ollama.loaded else 45)

    return heat


@pytest.mark.parametrize("load_seconds", [0.0, 0.7], ids=["fast machine", "slow machine"])
def test_a_weak_card_gets_the_rate_it_really_held(load_seconds: float, tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    with StandInOllama(_models(), load_seconds) as ollama:
        ollama.on_change = _heats_up(card, ollama)
        said, profile = _calibrate(tmp_path, card, ollama)
        slow_step = [at for at, _name in ollama.loads[1:5]]
    assert profile is not None, said
    gap = (slow_step[-1] - slow_step[0]) / 3
    rate = profile["calibrated"]["safe_swap_rate_per_min"]
    assert rate == pytest.approx(60 / gap, rel=0.1), "the rate the loads really had"
    assert set(profile["calibrated"]) == {"safe_swap_rate_per_min"}
    assert "80" in said


def test_a_second_test_keeps_the_limit_that_held_it_back(tmp_path: Path) -> None:
    """The card stays cool in the second run because of the limit from the first.

    So a run without trouble does not show that the limit can go.
    """
    card = StandInCard(tmp_path)
    one_at_a_time = {"swap_brake": {
        "min_spacing_seconds": 0.0, "bucket_capacity": 1, "refill_per_minute": 60000,
    }}
    with StandInOllama(_models()) as ollama:
        ollama.on_change = _heats_up(card, ollama)
        _said, first = _calibrate(tmp_path, card, ollama, scheduler=one_at_a_time)
        said, second = _calibrate(tmp_path, card, ollama, scheduler=one_at_a_time)
    assert first is not None and second is not None
    assert first["calibrated"]["safe_swap_rate_per_min"] > 0
    assert second["measured"]["hottest_c"] == 45, "the first run's limit was in force"
    assert second["calibrated"] == first["calibrated"]
    assert "found no limit" not in said


@pytest.mark.parametrize(
    ("answer", "stays"), [("", True), ("n", True), ("y", False)], ids=["enter", "no", "yes"],
)
def test_other_limits_of_an_earlier_profile_go_only_with_a_yes(
    answer: str, stays: bool, tmp_path: Path,
) -> None:
    card = StandInCard(tmp_path)
    earlier = {"thermal_ceiling_c": 80, "vram_headroom_mb": 8192}
    _write_profile(tmp_path, earlier)
    with StandInOllama(_models()) as ollama:
        said, profile = _calibrate(
            tmp_path, card, ollama, answers=f"\n\n\n{answer}\n", pauses=(0.1,),
        )
    assert profile is not None, said
    assert "gpu.max_temperature_c: 80 with it, 83 without" in said
    assert "gpu.headroom_gb: 8.0 with it, 6.0 without" in said
    assert "keeps the ones you have" not in said
    assert profile["calibrated"] == (earlier if stays else {})


@pytest.mark.parametrize("failures", [1, 1000], ids=["once", "every time"])
def test_a_name_that_cant_be_read_costs_no_limit(failures: int, tmp_path: Path) -> None:
    """A start takes an unreadable name for no proof of another card, and so does the test."""
    card = StandInCard(tmp_path)
    _write_profile(tmp_path, {"thermal_ceiling_c": 70})
    with StandInOllama(_models()) as ollama:
        said, profile = _calibrate(
            tmp_path, card, ollama, pauses=(0.1,),
            once_up=lambda: card.fail_name_queries(failures),
        )
    assert profile is not None, said
    assert "gpu.max_temperature_c: 70 with it, 83 without" in said
    assert profile["gpu"].get("name") == ("Stand-in GPU" if failures == 1 else None)
    card.fail_name_queries(0)
    with broker(tmp_path, environment(tmp_path, card), {}) as running:
        assert running.get("/broker/status")["max_temperature_c"] == 70


def test_the_config_given_to_the_test_is_the_one_it_compares_with(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    _write_profile(tmp_path, {"thermal_ceiling_c": 85})
    with StandInOllama(_models()) as ollama:
        said, profile = _calibrate(
            tmp_path, card, ollama, gpu={"max_temperature_c": 88}, pauses=(0.1,),
            folder=card.folder, options=("--config", str(tmp_path / "broker.yaml")),
            answers="\n\n\ny\n",
        )
    assert profile is not None, said
    assert "gpu.max_temperature_c: 85 with it, 88 without" in said
    assert profile["calibrated"] == {}


def test_without_the_brokers_config_the_old_limits_stay(tmp_path: Path) -> None:
    """The defaults allow 83 degrees and keep 6 GB free, so there the profile seems idle."""
    card = StandInCard(tmp_path)
    earlier = {"thermal_ceiling_c": 85, "vram_headroom_mb": 5120}
    _write_profile(tmp_path, earlier)
    with StandInOllama(_models()) as ollama:
        said, profile = _calibrate(
            tmp_path, card, ollama, gpu={"max_temperature_c": 88, "headroom_gb": 2},
            pauses=(0.1,), folder=card.folder, answers="\n\n\ny\n",
        )
    assert profile is not None, said
    assert profile["calibrated"] == earlier
    assert f"BASTION runs with {tmp_path / 'broker.yaml'}" in said
    assert "--config" in said


def test_a_load_that_ollama_fails_is_the_cards_limit(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    with StandInOllama(_models()) as ollama:
        ollama.fails = lambda _name: (
            (500, "llama runner process has terminated") if len(ollama.loads) >= 6 else None
        )
        said, profile = _calibrate(tmp_path, card, ollama)
    assert profile is not None, said
    assert set(profile["calibrated"]) == {"safe_swap_rate_per_min"}
    assert "llama runner process has terminated" in said


def test_a_busy_ollama_is_not_the_cards_limit(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    with StandInOllama(_models()) as ollama:
        ollama.fails = lambda _name: (
            (503, "server busy, please try again") if len(ollama.loads) >= 6 else None
        )
        said, profile = _calibrate(tmp_path, card, ollama)
    assert profile is None, said
    assert "server busy" in said
    assert "says nothing about the card" in said


def test_models_that_write_no_text_are_left_out(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    with StandInOllama({"nomic-embed-text:latest": GB // 4, **_models()}) as ollama:
        ollama.only_embed = {"nomic-embed-text:latest"}
        said, profile = _calibrate(tmp_path, card, ollama)
    assert profile is not None, said
    assert profile["tested"]["models_used"] == ["small:1b", "other:1b"]


def test_one_text_model_and_one_for_embeddings_are_not_enough(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    with StandInOllama({"nomic-embed-text:latest": GB // 4, "small:1b": GB}) as ollama:
        ollama.only_embed = {"nomic-embed-text:latest"}
        said, profile = _calibrate(tmp_path, card, ollama)
        loads = len(ollama.loads)
    assert profile is None
    assert loads == 0, "that is known before the card is loaded"
    assert "two small models that write text" in said


def test_the_cut_off_follows_the_operators_own_limit(tmp_path: Path) -> None:
    """66 degrees is fine for a card allowed 83, and too close for one allowed 70."""
    card = StandInCard(tmp_path)
    with StandInOllama(_models()) as ollama:
        ollama.on_change = lambda: card.set_temperature(66 if ollama.loaded else 45)
        said, profile = _calibrate(tmp_path, card, ollama, gpu={"max_temperature_c": 70})
        loads = len(ollama.loads)
    assert profile is None, "the slowest step was too hot already, so no rate is known to be safe"
    assert "No profile was written" in said
    times = [at for at, _name in ollama.loads]
    assert loads == 2, "one to try the model, one swap, and none after the hot reading"
    assert times[1] - times[0] >= 1.0, "the first swap keeps the pause, too"


def test_models_that_stay_loaded_are_not_swaps(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    with StandInOllama(_models()) as ollama:
        ollama.keeps_models = True
        said, profile = _calibrate(tmp_path, card, ollama)
    assert profile is None
    assert "stayed loaded" in said
