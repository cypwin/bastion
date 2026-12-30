"""GPU stress calibrator for BASTION.

Swaps two small models faster and faster and watches the temperature. When the card
can't hold a step, the rate of the step before goes into gpu-profile.yaml beside the
config, and BASTION keeps to it from its next start.

Only figures measured in the run are written, beside those of an earlier profile that
the user wants to keep. The test works through BASTION, so the limits in force hold for
it too: it can find that a card needs a tighter limit, never that it could do with a
looser one.

Requires BASTION to be running -- tests the full stack.

Usage::

    bastion --stress-test
"""

from __future__ import annotations

import asyncio
import math
import os
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml  # type: ignore[import-untyped]  # types-PyYAML not installed; stub in dev deps

from bastion.config import _find_config, calibrated_in_force, limits_loosened
from bastion.gpu.nvidia import watch_card
from bastion.health import query_gpu_status
from bastion.modelname import model_key
from bastion.models import GPUReading, GPUStatus
from bastion.paths import config_dir


@dataclass
class StressConfig:
    """Configuration for the stress calibrator."""

    bastion_url: str = "http://127.0.0.1:11434"
    thermal_cutoff_pct: float = 0.90       # Stop at 90% of thermal ceiling
    max_inference_latency_s: float = 30.0  # Stop if latency exceeds this
    baseline_duration_s: float = 30.0      # Phase 1 duration
    sample_interval_s: float = 2.0         # GPU sampling interval
    # Pause between two swaps, one step after the other. Not below 8 s: the swap brake
    # keeps loads that far apart by default, so a shorter pause would change nothing.
    swap_pauses_s: tuple[float, ...] = (20.0, 12.0, 8.0)
    swaps_per_step: int = 5
    test_prompt: str = "Count from 1 to 20. Be concise."
    max_tokens: int = 100
    config_path: Path | None = None        # As given to the broker with --config


# The one limit this test can find, by its name in the profile.
SWAP_RATE = "safe_swap_rate_per_min"


@dataclass
class PhaseResult:
    """Result of a single calibration phase."""

    phase: str
    success: bool
    data: dict = field(default_factory=dict)
    error: str | None = None


@dataclass
class CalibrationResult:
    """Aggregated results from all completed phases."""

    gpu_name: str = ""
    vram_total_mb: int = 0
    driver: str = ""
    phases: list[PhaseResult] = field(default_factory=list)
    calibrated: dict = field(default_factory=dict)  # limits BASTION applies
    measured: dict = field(default_factory=dict)    # what else the run saw
    models_used: list[str] = field(default_factory=list)


SAFETY_BANNER = """
=================================================================
  BASTION Stress Calibrator
=================================================================

  This swaps two small models on your GPU, faster in each step.

  Before continuing:
  1. Save all open work in other applications
  2. Close other GPU-intensive programs
  3. Ensure no critical processes depend on this GPU

  This test will:
  - Load and unload the two models, at most as fast as BASTION allows
  - Stop when the card gets near your own temperature limit
  - Tell you the fastest swap rate your card held
  - Take roughly 5 to 10 minutes

  If the card can't hold a step, the rate of the step before is written to
  gpu-profile.yaml beside your config, and BASTION keeps to it from its next
  start. That can only tighten your limits. If an earlier profile holds other
  limits, they stay unless you agree to drop them.

  Type 'I understand' to continue, or Ctrl+C to abort:
=================================================================
"""


async def check_prerequisites(config: StressConfig) -> tuple[bool, str]:
    """Verify BASTION is running and has enough models for testing.

    Returns (ok, message).
    """
    # Check BASTION is running
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(f"{config.bastion_url}/broker/status", timeout=5.0)
        if resp.status_code != 200:
            return False, f"BASTION responded with HTTP {resp.status_code}"
        # Measure the card the broker watches, which need not be the first one.
        watch_card((resp.json().get("gpu") or {}).get("gpu_index") or 0)
    except Exception:
        return False, (
            "BASTION is unreachable. Start it first with: bastion\n"
            "The stress test needs to go through the full proxy stack."
        )

    try:
        models = await small_text_models(config.bastion_url)
    except Exception:
        return False, "Could not query Ollama models through BASTION."
    if len(models) < 2:
        return False, (
            f"Need two small models that write text (found {len(models)}). A model for\n"
            "embeddings does not count.\n"
            "Install small models:\n"
            "  ollama pull qwen3:1.7b\n"
            "  ollama pull llama3.2:1b"
        )
    return True, f"Ready -- testing with {models[0]} and {models[1]}"


async def small_text_models(bastion_url: str) -> list[str]:
    """The two smallest models under 5 GB that can write text on this card.

    A model for embeddings refuses the test's prompt, and one that runs in Ollama's
    cloud never touches the card. Where Ollama is too old to say what a model can do,
    the model is tried.
    """
    async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(10.0)) as client:
        tags = await client.get(f"{bastion_url}/api/tags")
        small = sorted(
            (m.get("size", 0), m["name"]) for m in tags.json().get("models", [])
            if m.get("size", 0) < 5 * 1024**3
            and not (m.get("remote_host") or m.get("remote_model"))
        )
        found: list[str] = []
        if len(small) < 2:
            return [name for _size, name in small]
        for _size, name in small:
            shown = await client.post(f"{bastion_url}/api/show", json={"model": name})
            if "completion" in (shown.json().get("capabilities") or ["completion"]):
                found.append(name)
            if len(found) == 2:
                break
    return found


async def lost_card() -> str | None:
    """Why the card can't be read, tried twice; ``None`` when it can."""
    status = await _read_gpu()
    if status.reading is not GPUReading.UNKNOWN:
        return None
    return f"Lost the GPU reading: {status.reading_error}"


async def _read_gpu() -> GPUStatus:
    """Read the card, once more a second later if the first try failed."""
    status = await query_gpu_status()
    if status.reading is GPUReading.UNKNOWN:
        await asyncio.sleep(1.0)
        status = await query_gpu_status()
    return status


async def baseline_phase(
    duration_seconds: float = 30.0,
    sample_interval: float = 2.0,
) -> PhaseResult:
    """Phase 1: Measure idle GPU metrics.

    Samples GPU status repeatedly to establish baseline temperature,
    power draw, and VRAM usage.
    """
    temps: list[int] = []
    powers: list[float] = []
    vrams: list[int] = []

    end_time = time.monotonic() + duration_seconds
    while time.monotonic() < end_time:
        status = await query_gpu_status()
        if status.temperature_c is not None:
            temps.append(status.temperature_c)
        if status.power_draw_watts is not None:
            powers.append(status.power_draw_watts)
        if status.vram_used_mb is not None:
            vrams.append(status.vram_used_mb)
        await asyncio.sleep(sample_interval)

    if not temps:
        return PhaseResult(
            phase="baseline",
            success=False,
            error="Could not read GPU temperature -- is nvidia-smi working?",
        )

    return PhaseResult(
        phase="baseline",
        success=True,
        data={
            "idle_temp_c": round(statistics.median(temps)),
            "idle_power_w": round(statistics.median(powers), 1) if powers else None,
            "vram_in_use_mb": round(statistics.median(vrams)) if vrams else None,
            "temp_samples": len(temps),
        },
    )


async def single_load_phase(
    bastion_url: str,
    model: str,
    baseline_temp: int,
    test_prompt: str = "Count from 1 to 20. Be concise.",
    max_tokens: int = 100,
) -> PhaseResult:
    """Phase 2: Load one model, run inference, unload.

    Measures load time, inference latency, VRAM usage, and thermal impact.
    """
    data: dict = {}

    try:
        async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(120.0)) as client:
            # Load + inference (BASTION handles scheduling)
            t0 = time.monotonic()
            resp = await client.post(
                f"{bastion_url}/api/generate",
                json={
                    "model": model,
                    "prompt": test_prompt,
                    "stream": False,
                    "options": {"num_predict": max_tokens},
                },
            )
            t1 = time.monotonic()

            if resp.status_code != 200:
                return PhaseResult(
                    phase="single_load",
                    success=False,
                    error=f"Inference failed with HTTP {resp.status_code} {resp.text[:200]}",
                )

            result = resp.json()
            data["inference_latency_s"] = round(t1 - t0, 2)
            data["eval_count"] = result.get("eval_count", 0)

            # Check GPU after load
            status = await _read_gpu()
            if status.reading is GPUReading.UNKNOWN:
                return PhaseResult(
                    phase="single_load",
                    success=False,
                    error=f"Lost the GPU reading under load: {status.reading_error}",
                )
            data["peak_vram_mb"] = status.vram_used_mb
            data["thermal_delta_c"] = (status.temperature_c or baseline_temp) - baseline_temp

            # Unload
            await client.post(
                f"{bastion_url}/api/generate",
                json={"model": model, "keep_alive": 0},
            )

    except Exception as e:
        return PhaseResult(phase="single_load", success=False, error=str(e))

    return PhaseResult(phase="single_load", success=True, data=data)


async def _clear_card(
    client: httpx.AsyncClient, bastion_url: str, models: list[str],
) -> list[str]:
    """Unload *models*, so that the next request for one of them really loads it.

    Returns those that stayed loaded all the same.
    """
    ours = {model_key(name) for name in models}
    for attempt in range(20):
        resp = await client.get(f"{bastion_url}/api/ps", timeout=10.0)
        resp.raise_for_status()
        loaded = [
            m["name"] for m in resp.json().get("models", []) if model_key(m["name"]) in ours
        ]
        if not loaded:
            break
        if attempt == 0:
            for name in loaded:
                await client.post(
                    f"{bastion_url}/api/generate", json={"model": name, "keep_alive": 0},
                )
        else:
            await asyncio.sleep(0.25)
    return loaded


def _ollama_failed_to_load(resp: httpx.Response) -> bool:
    """Whether Ollama tried to load the model and could not, which it answers with a 500.

    Nothing else tells of the card. With any other status the request was held back,
    was wrong, or met a busy Ollama. BASTION marks a 500 of its own with a
    ``reason_code``, or sends plain text.
    """
    if resp.status_code != 500:
        return False
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and "error" in body and "reason_code" not in body


async def swap_ramp_phase(
    bastion_url: str,
    models: list[str],
    thermal_ceiling: int,
    thermal_cutoff_pct: float = 0.90,
    test_prompt: str = "Say hello.",
    pauses_s: Sequence[float] = StressConfig.swap_pauses_s,
    swaps_per_step: int = StressConfig.swaps_per_step,
) -> PhaseResult:
    """Phase 3: Swap models with a shorter pause in each step.

    Before each request the test models are unloaded, so that every swap is a real
    load. The rate of a step is counted from the moments its loads were done: BASTION's
    own brakes may hold a request back, and then the card had a longer rest than the
    pause says.

    Stops when the card comes near ``thermal_ceiling`` or Ollama fails to load a model.
    Then ``safe_swap_rate_per_min`` is the rate of the last step that went well. Without
    such a step the phase fails: no rate was seen to be safe. When every step goes
    well, no limit was found and there is no such figure either.

    A request that failed for another reason ends the phase as failed. It says nothing
    about the card, so there is no limit to take from it.
    """
    cutoff_temp = int(thermal_ceiling * thermal_cutoff_pct)
    held: float | None = None  # swaps per minute in the last step that went well
    fastest: float | None = None
    hottest: int | None = None
    durations: list[float] = []

    def failed(error: str) -> PhaseResult:
        return PhaseResult(phase="swap_ramp", success=False, error=error)

    def stopped(reason: str) -> PhaseResult:
        if held is None:
            return failed(
                f"{reason}. That was in the slowest step, so no swap rate was seen to be safe",
            )
        return finished(reason, **{SWAP_RATE: held})

    def finished(reason: str, **limit: float) -> PhaseResult:
        return PhaseResult(phase="swap_ramp", success=True, data={
            **limit,
            "swaps": len(durations),
            "fastest_swaps_per_min": fastest,
            "hottest_c": hottest,
            "stop_reason": reason,
            "swap_duration_avg_s": round(statistics.mean(durations), 2),
        })

    async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(120.0)) as client:
        for pause in pauses_s:
            loaded_at: list[float] = []
            for _ in range(swaps_per_step):
                await asyncio.sleep(pause)  # also before the first: phase 2 just loaded a model
                problem: str | None = None
                on_the_card = False
                try:
                    stuck = await _clear_card(client, bastion_url, models)
                    if stuck:
                        return failed(
                            f"{', '.join(stuck)} stayed loaded after the request to unload, "
                            "so no swap could be timed",
                        )
                    t0 = time.monotonic()
                    resp = await client.post(
                        f"{bastion_url}/api/generate",
                        json={
                            "model": models[len(durations) % len(models)],
                            "prompt": test_prompt,
                            "stream": False,
                            "options": {"num_predict": 10},
                        },
                    )
                    if resp.status_code != 200:
                        problem = f"HTTP {resp.status_code} {resp.text[:200]}"
                        on_the_card = _ollama_failed_to_load(resp)
                except httpx.TimeoutException as exc:
                    problem = f"no answer in time ({type(exc).__name__})"
                except Exception as exc:
                    problem = str(exc) or type(exc).__name__
                if problem is not None:
                    # A lost card shows up as a failed request first. That is no sign
                    # of a safe rate.
                    if lost := await lost_card():
                        return failed(lost)
                    if on_the_card:
                        return stopped(f"Ollama could not load a model: {problem}")
                    return failed(
                        f"A request failed: {problem}. That says nothing about the card, "
                        "so there is no result. Try again when nothing else uses BASTION",
                    )
                loaded_at.append(time.monotonic())
                durations.append(loaded_at[-1] - t0)

                status = await _read_gpu()
                if status.reading is GPUReading.UNKNOWN:
                    # Ramping on would drive a card nobody can see, and a profile
                    # written from it would call the rate safe.
                    return failed(
                        f"Lost the GPU reading during the ramp: {status.reading_error}",
                    )
                if status.temperature_c is not None:
                    hottest = max(hottest or 0, status.temperature_c)
                    if status.temperature_c >= cutoff_temp:
                        return stopped(
                            f"The card reached {status.temperature_c}C, and the test stops "
                            f"at {cutoff_temp}C",
                        )

            # Rounded down: the figure must not promise more than the card was seen to hold.
            took = max(loaded_at[-1] - loaded_at[0], 0.001)
            held = math.floor(600 * (len(loaded_at) - 1) / took) / 10
            fastest = max(fastest or 0.0, held)

    return finished("every step went well")


async def concurrent_load_phase(
    bastion_url: str,
    model: str,
    test_prompt: str = "Say hello.",
    max_latency_s: float = 30.0,
) -> PhaseResult:
    """Phase 4: Send 2, 4, then 8 requests for one loaded model at the same moment.

    BASTION sends Ollama one request per model at a time, so this keeps the card busy
    without a rest. It says nothing about running several models side by side, and no
    limit is taken from it. Stops at the first error or slow answer.
    """
    concurrency_levels = [2, 4, 8]
    last_safe_level = 1

    async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(60.0)) as client:
        # Pre-load the model
        await client.post(
            f"{bastion_url}/api/generate",
            json={"model": model, "prompt": "warmup", "stream": False,
                  "options": {"num_predict": 5}},
        )

        for level in concurrency_levels:

            async def _single_request() -> float:
                t0 = time.monotonic()
                resp = await client.post(
                    f"{bastion_url}/api/generate",
                    json={"model": model, "prompt": test_prompt, "stream": False,
                          "options": {"num_predict": 20}},
                )
                t1 = time.monotonic()
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                return t1 - t0

            try:
                latencies = await asyncio.gather(
                    *[_single_request() for _ in range(level)]
                )
                p95 = sorted(latencies)[int(len(latencies) * 0.95)]
                if p95 > max_latency_s:
                    return PhaseResult(
                        phase="concurrent_load",
                        success=True,
                        data={
                            "requests_answered": last_safe_level,
                            "stopped_at_level": level,
                            "stop_reason": f"p95 latency {p95:.1f}s > {max_latency_s}s",
                        },
                    )
                last_safe_level = level
            except Exception as e:
                return PhaseResult(
                    phase="concurrent_load",
                    success=True,
                    data={
                        "requests_answered": last_safe_level,
                        "stopped_at_level": level,
                        "stop_reason": str(e),
                    },
                )

    return PhaseResult(
        phase="concurrent_load",
        success=True,
        data={
            "requests_answered": last_safe_level,
            "stopped_at_level": concurrency_levels[-1],
            "stop_reason": "completed all levels",
        },
    )


async def recovery_phase(
    bastion_url: str,
    baseline_temp: int,
    temp_tolerance: int = 3,
    timeout_seconds: float = 120.0,
) -> PhaseResult:
    """Phase 5: Unload everything and wait for GPU to cool down."""
    # Unload all models via admin API
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            status_resp = await client.get(f"{bastion_url}/broker/status", timeout=5.0)
            if status_resp.status_code == 200:
                data = status_resp.json()
                for model_info in data.get("loaded_models", []):
                    model_name = model_info.get("name", "")
                    if model_name:
                        await client.post(
                            f"{bastion_url}/api/generate",
                            json={"model": model_name, "keep_alive": 0},
                            timeout=10.0,
                        )
    except Exception:
        pass  # Best effort unload

    # Wait for cooldown
    target_temp = baseline_temp + temp_tolerance
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_seconds:
        status = await query_gpu_status()
        if status.temperature_c and status.temperature_c <= target_temp:
            return PhaseResult(
                phase="recovery",
                success=True,
                data={
                    "cooldown_duration_s": round(time.monotonic() - t0, 1),
                    "final_temp_c": status.temperature_c,
                },
            )
        await asyncio.sleep(2.0)

    status = await query_gpu_status()
    return PhaseResult(
        phase="recovery",
        success=True,
        data={
            "cooldown_duration_s": round(time.monotonic() - t0, 1),
            "final_temp_c": status.temperature_c,
            "note": "timeout -- GPU did not fully cool down",
        },
    )


def _another_config(runs_with: str | None, config_path: Path | None) -> str | None:
    """Why the config found here is no use, when BASTION runs with another one.

    ``runs_with`` is what BASTION's catalog says: a path with ``~`` for the home folder,
    or ``<unknown>`` when it was started without a config file.
    """
    found = _find_config(config_path)
    here = str(found.resolve()) if found else "<unknown>"
    there = os.path.expanduser(runs_with or "a config it does not name")
    if there == here:
        return None
    there, here = (name.replace("<unknown>", "no config file") for name in (there, here))
    return (
        f"BASTION runs with {there},\n"
        f"  and this test found {here}. To see what the limits do, start the\n"
        "  test as you start BASTION: in the same folder and with the same --config."
    )


def limits_to_write(
    found: float | None,
    fastest: float,
    gpu_name: str,
    config_path: Path | None,
    runs_with: str | None,
    may_drop: Callable[[list[str]], bool],
) -> tuple[dict[str, Any], str]:
    """The limits for the new profile, and what to tell the user about them.

    ``found`` is the swap rate the card held, if this run met a limit, and ``fastest``
    the highest rate it tried. An earlier profile was in force during the run. So a run
    without trouble says nothing against its swap rate, unless it swapped faster, and
    this test tries none of the other limits an older version wrote. What would get
    looser goes to ``may_drop``, one line for each setting.

    That can only be told with the config BASTION runs with, which it calls
    ``runs_with``. With another one at hand every old limit stays.
    """
    if found is None:
        new: dict[str, Any] = {}
        said = "The test found no limit, so BASTION keeps the ones you have."
    else:
        new = {SWAP_RATE: found}
        said = (
            f"Your card held {found} swaps a minute and no more. From its next start\n"
            "  BASTION swaps no faster than that over time, or slower if your config says so."
        )
    earlier = calibrated_in_force(gpu_name)
    if not earlier:
        return new, said

    kept = {**earlier, **new}
    before = earlier.get(SWAP_RATE)
    held_back = False
    if isinstance(before, (int, float)):
        kept[SWAP_RATE] = before if found is None else min(before, found)
        held_back = found is None and fastest <= before
    looser: list[str] = []
    try:
        in_the_way = _another_config(runs_with, config_path)
        if in_the_way is None:
            if held_back and limits_loosened({SWAP_RATE: before}, {}, config_path):
                new = {SWAP_RATE: before}
                said = (
                    f"The test never swapped faster than {before} a minute, the limit from an\n"
                    "  earlier test, so that limit stays. To test without it, move the old\n"
                    "  profile away, restart BASTION and run the test again."
                )
            looser = limits_loosened(kept, new, config_path)
    except Exception as exc:  # whatever is wrong with the config, no limit may go for it
        in_the_way = f"your config could not be loaded:\n  {exc}"
    if in_the_way is not None:
        new, said = kept, f"The limits of the earlier profile stay, because {in_the_way}"
    elif not looser:
        return new, said
    elif may_drop(looser):
        said = "From its next start BASTION runs without those limits."
    else:
        new, said = kept, "The limits of the earlier profile stay."
    if found is not None and new[SWAP_RATE] == found:
        said += f"\n  The {found} swaps a minute your card held in this test are a limit now, too."
    return new, said


def write_profile(result: CalibrationResult) -> Path:
    """Write calibration results to gpu-profile.yaml.

    What nobody could read is left out: a figure is not written as zero, and a card
    without its name is not taken for another one at the next start.

    Returns the path to the written file.
    """
    profile = {
        "gpu": {
            **({"name": result.gpu_name} if result.gpu_name else {}),
            "vram_total_mb": result.vram_total_mb or "unknown",
            "driver": result.driver,
        },
        "calibrated": result.calibrated,
        "measured": {k: v for k, v in result.measured.items() if v is not None},
        "tested": {
            "date": time.strftime("%Y-%m-%d"),
            "phases_completed": len([p for p in result.phases if p.success]),
            "models_used": result.models_used,
        },
    }

    # Add baseline data if available
    for phase in result.phases:
        if phase.phase == "baseline" and phase.success:
            profile["baseline"] = {
                key: phase.data[key]
                for key in ("idle_temp_c", "idle_power_w", "vram_in_use_mb")
                if phase.data.get(key) is not None
            }
            break

    dest = config_dir() / "gpu-profile.yaml"
    header = (
        f"# Written by `bastion --stress-test` on {time.strftime('%Y-%m-%d')}\n"
        "# BASTION reads `calibrated` at start and only ever tightens a limit with it.\n"
        "# Empty means: the test found no limit. A limit of an earlier profile stays here\n"
        "# until you agree to drop it. The rest is for you to read.\n\n"
    )

    dest.write_text(header + yaml.dump(profile, default_flow_style=False), encoding="utf-8")
    return dest
