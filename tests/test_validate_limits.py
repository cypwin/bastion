"""The rules behind the lines ``Limits``, ``Model sizes`` and ``Start`` of ``--validate``.

That the broker really keeps to them is in ``test_validate_predicts_the_broker.py``.
"""

from __future__ import annotations

import pytest

from bastion.gpu_profiles import suggested_cushion
from bastion.models import (
    BrokerConfig,
    GPUConfig,
    GPUReading,
    GPUStatus,
    ModelInfo,
    SwapBrakeConfig,
)
from bastion.validate import CheckStatus, assess_model_sizes, check_limits, start_problem
from bastion.vram import VRAMTracker

# ── the limits it prints are the ones in force ──────────────────────────


READ = GPUStatus(reading=GPUReading.OK, temperature_c=41, power_draw_watts=12.5)


def _limits(
    name: str, config: BrokerConfig, status: GPUStatus = READ,
) -> tuple[CheckStatus, str]:
    result = check_limits(config, name, status)
    return result.status, result.message


def test_the_limits_come_from_the_config_and_not_from_a_table() -> None:
    config = BrokerConfig(gpu=GPUConfig(
        total_vram_gb=24, headroom_gb=5, max_temperature_c=71, max_power_watts=222,
    ))
    config.scheduler.swap_brake = SwapBrakeConfig(refill_per_minute=3)
    status, said = _limits("NVIDIA GeForce RTX 4090", config)
    assert status == CheckStatus.PASS
    for word in ("19.0 GB", "headroom_gb 5", "71 C", "222 W", "1.5 model swaps"):
        assert word in said


@pytest.mark.parametrize(
    "name",
    [
        "NVIDIA GeForce RTX 4090", "NVIDIA A100-SXM4-80GB", "Tesla L4",
        "NVIDIA GeForce RTX 5090 Laptop GPU", "NVIDIA GeForce RTX 5090 D",
    ],
)
def test_only_the_card_that_was_tested_goes_without_a_warning(name: str) -> None:
    config = BrokerConfig(gpu=GPUConfig(total_vram_gb=24))
    assert "not measured on this card" in _limits(name, config)[1]
    assert "not measured" not in _limits("NVIDIA GeForce RTX 5090", config)[1]


@pytest.mark.parametrize(
    ("heat", "power", "said", "unsaid"),
    [
        (41, 12.5, ["work waits above 83 C or 300 W"], ["no limit"]),
        (41, None, ["work waits above 83 C", "no limit on power"], ["300 W"]),
        (None, 12.5, ["work waits above 300 W", "no limit on heat"], ["83 C"]),
        (None, None, ["no limit on heat or power"], ["83 C", "300 W"]),
    ],
)
def test_a_limit_is_only_promised_when_the_card_gives_the_reading(
    heat: int | None, power: float | None, said: list[str], unsaid: list[str],
) -> None:
    status = GPUStatus(reading=GPUReading.OK, temperature_c=heat, power_draw_watts=power)
    line = _limits("Tesla L4", BrokerConfig(gpu=GPUConfig(total_vram_gb=24)), status)[1]
    assert all(word in line for word in said)
    assert not any(word in line for word in unsaid)


def test_a_headroom_larger_than_the_card_fails() -> None:
    status, said = _limits("RTX 4090", BrokerConfig(
        gpu=GPUConfig(total_vram_gb=24, headroom_gb=30),
    ))
    assert status == CheckStatus.FAIL
    assert "no model can load" in said and "gpu.headroom_gb" in said


def _advice(model_gb: float, **gpu: float) -> str:
    """What the refusal of a model booked at this size tells its user to do."""
    config = BrokerConfig(gpu=GPUConfig(**gpu), models={"a:1b": ModelInfo(vram_gb=model_gb)})
    refusal = VRAMTracker(config).over_budget("a:1b")
    assert refusal is not None
    return refusal.split("). ")[1].split(", or declare")[0]


@pytest.mark.parametrize(
    ("model_gb", "headroom", "margin", "reserve", "lowered"),
    [
        (5.7, 6, 2, 0, ["headroom_gb"]),
        (6.1, 6, 2, 0, ["headroom_gb", "hardware_margin_gb"]),
        (6.1, 2, 2, 0, ["headroom_gb", "hardware_margin_gb"]),
        (6.1, 0, 2, 0, ["hardware_margin_gb"]),
        (5.0, 2, 1, 2, ["headroom_gb"]),
        (7.0, 1, 1, 3, ["non_ollama_reserve_gb"]),
        (7.0, 2, 1, 3, ["headroom_gb", "non_ollama_reserve_gb"]),
    ],
)
def test_a_refusal_names_every_setting_that_is_in_the_way_and_no_other(
    model_gb: float, headroom: float, margin: float, reserve: float, lowered: list[str],
) -> None:
    said = _advice(
        model_gb, total_vram_gb=8, headroom_gb=headroom, hardware_margin_gb=margin,
        non_ollama_reserve_gb=reserve,
    )
    assert said == f"Lower {' and '.join(f'gpu.{name}' for name in lowered)} in the config"


def test_no_setting_makes_room_for_a_model_larger_than_the_card() -> None:
    assert _advice(10.8, total_vram_gb=8, headroom_gb=2) == "Use a smaller model"


@pytest.mark.parametrize(("card_gb", "model_gb"), [(24, 23.5), (8, 7.7)])
def test_a_model_as_large_as_the_card_is_no_matter_of_settings(
    card_gb: float, model_gb: float,
) -> None:
    """With both cushions near zero it is let in, and then waits for a margin for ever."""
    assert _advice(model_gb, total_vram_gb=card_gb, headroom_gb=2) == "Use a smaller model"


def test_a_model_over_the_budget_by_a_rounding_error_gets_a_setting_too() -> None:
    said = _advice(
        6.2, total_vram_gb=8, headroom_gb=1.4, hardware_margin_gb=1, non_ollama_reserve_gb=0.4,
    )
    assert said == "Lower gpu.headroom_gb in the config"


def test_validate_gives_the_same_advice_as_the_refusal() -> None:
    gpu = GPUConfig(total_vram_gb=24)
    said = assess_model_sizes({"g:27b": 20.3}, gpu, 23.0).message
    assert _advice(20.3, total_vram_gb=24)[1:] in said and "smaller model" not in said
    assert "use a smaller model" in assess_model_sizes({"q:32b": 23.5}, gpu, 23.0).message


@pytest.mark.parametrize(
    ("headroom", "margin", "reserve", "lowered"),
    [
        (2, 9, 0, "gpu.hardware_margin_gb"),
        (8, 8, 0, "gpu.headroom_gb and gpu.hardware_margin_gb"),
        (2, 1, 9, "gpu.non_ollama_reserve_gb"),
    ],
)
def test_with_no_memory_left_it_names_the_setting_that_took_it(
    headroom: float, margin: float, reserve: float, lowered: str,
) -> None:
    status, said = _limits("RTX 4060", BrokerConfig(gpu=GPUConfig(
        total_vram_gb=8, headroom_gb=headroom, hardware_margin_gb=margin,
        non_ollama_reserve_gb=reserve,
    )))
    assert status == CheckStatus.FAIL
    assert said.endswith(f". Lower {lowered}")


def test_a_brake_that_is_off_is_said_to_be_off() -> None:
    config = BrokerConfig(gpu=GPUConfig(total_vram_gb=24))
    config.scheduler.swap_brake = SwapBrakeConfig(enabled=False)
    assert "no limit on model swaps" in _limits("RTX 4090", config)[1]


@pytest.mark.parametrize("total", [6, 8, 10, 11, 12, 16, 24, 32, 80])
def test_the_suggested_cushion_leaves_most_of_the_card(total: float) -> None:
    headroom, margin = suggested_cushion(total)
    limits = GPUConfig(total_vram_gb=total, headroom_gb=headroom, hardware_margin_gb=margin)
    assert limits.max_vram_gb > total / 2
    assert margin <= headroom <= 6


def test_a_card_that_does_not_say_what_is_free_is_judged_by_the_budget_alone() -> None:
    gpu = GPUConfig(total_vram_gb=8, headroom_gb=2)
    assert assess_model_sizes({"a:1b": 5.9}, gpu, None).status == CheckStatus.PASS
    assert assess_model_sizes({"a:1b": 5.9}, gpu, 7.5).status == CheckStatus.WARN


def test_models_that_always_allowed_keeps_loaded_leave_less_for_the_others() -> None:
    gpu = GPUConfig(total_vram_gb=8, headroom_gb=2, hardware_margin_gb=1)
    sizes = {"chat:8b": 5.8, "small:1b": 1.0, "embed:v1": 0.4, "large:14b": 9.0}
    alone = assess_model_sizes(sizes, gpu, 7.4).message
    assert "always_allowed" not in alone and "chat:8b" not in alone
    beside = assess_model_sizes(sizes, gpu, 7.4, {"embed:v1"})
    assert beside.status == CheckStatus.WARN
    assert "always_allowed keeps embed:v1 (0.4 GB) loaded" in beside.message
    assert "wait until they time out: chat:8b (5.8 GB). " in beside.message
    # One that is refused anyway is never loaded, so it takes nothing from the others.
    assert assess_model_sizes(sizes, gpu, 7.4, {"large:14b"}).message == alone


# ── what keeps the broker from starting ─────────────────────────────────


@pytest.mark.parametrize(
    ("host", "backend", "loops"),
    [
        ("127.0.0.1", "127.0.0.1", True), ("0.0.0.0", "127.0.0.1", True),
        ("127.0.0.1", "localhost", True), ("0.0.0.0", "0.0.0.0", True),
        ("0.0.0.0", "ollama", False), ("192.168.1.5", "127.0.0.1", False),
        ("127.0.0.1", "192.168.1.9", False),
    ],
)
def test_the_same_port_is_only_a_loop_on_the_same_address(
    host: str, backend: str, loops: bool,
) -> None:
    config = BrokerConfig()
    config.auth.enabled, config.auth.api_keys = True, ["k"]
    config.server.host, config.server.port = host, 21434
    config.ollama.host, config.ollama.port = backend, 21434
    assert (start_problem(config) is not None) is loops
