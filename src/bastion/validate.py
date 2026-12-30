"""Pre-flight system validator for BASTION.

Runs a series of checks to verify that the system is ready to run BASTION:
Python version, GPU detection, Ollama connectivity, port availability,
config validation, and file permissions.

Usage::

    bastion --validate
"""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import logging
import os
import re
import subprocess
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import httpx

from bastion.auth import public_bind_auth_error
from bastion.config import (
    ConfigError,
    _find_config,
    _read_config,
    config_keys_without_effect,
    listen_address_source,
    load_config,
    unknown_config_keys,
)
from bastion.discovery import is_cloud_model
from bastion.gpu.nvidia import NvidiaBackend, ask_card, unwatched_cards, watch_card
from bastion.gpu_profiles import suggested_cushion
from bastion.health import query_gpu_status
from bastion.management_gate import ENV_VAR as MANAGEMENT_ENV_VAR
from bastion.management_gate import ManagementGate
from bastion.models import BrokerConfig, GPUConfig, GPUReading, GPUStatus
from bastion.openai_compat import TRANSLATED_PATHS
from bastion.vram import (
    VRAMTracker,
    budget_sum,
    default_num_ctx,
    how_to_fit,
    registry_lookup,
    what_to_lower,
)

# A built-in (Modelfile) context above this many tokens is flagged when the
# broker would not override it. The registry's own defaults top out here, and
# the KV cache past it is large enough that a booking which ignores it can
# under-count by gigabytes (a 128k context can triple an 8B model's footprint).
LONG_BUILTIN_CONTEXT_TOKENS = 8192
_NUM_CTX_PARAM = re.compile(r"^\s*num_ctx\s+(\d+)\s*$", re.MULTILINE)


class CheckStatus(StrEnum):
    """Result status for a pre-flight check."""

    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass
class CheckResult:
    """Result of a single pre-flight check."""

    name: str
    status: CheckStatus
    message: str


def check_python_version() -> CheckResult:
    """Check that Python version is >= 3.11."""
    version = sys.version_info
    version_str = f"{version.major}.{version.minor}.{version.micro}"
    if version >= (3, 11):
        return CheckResult("Python version", CheckStatus.PASS, version_str)
    return CheckResult(
        "Python version",
        CheckStatus.FAIL,
        f"{version_str} -- Python 3.11+ required",
    )


def _query_gpu_name(timeout_seconds: float = 5) -> str | None:
    """Query GPU name from nvidia-smi (sync, for validator only)."""
    try:
        result = subprocess.run(
            ask_card("--query-gpu=name", "--format=csv,noheader,nounits"),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().split("\n")[0].strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


async def check_gpu(config: GPUConfig | None = None) -> CheckResult:
    """Check that there is an NVIDIA GPU, and that it can be read.

    A card BASTION can't read is a FAIL: the broker would start, and then hold
    all new work back (ADR-014). *config* gives the time limit and the fail mode
    the broker itself would use; without it the built-in defaults apply.
    """
    config = config or GPUConfig()
    watch_card(config.index)
    gpu_name = _query_gpu_name(config.nvidia_smi_timeout_seconds)
    status = await query_gpu_status(config.nvidia_smi_timeout_seconds)
    if status.reading is GPUReading.UNKNOWN:
        runs_blind = config.hardware_gate_fail_mode == "open"
        return CheckResult(
            "NVIDIA GPU",
            CheckStatus.WARN if runs_blind else CheckStatus.FAIL,
            f"{gpu_name or 'nvidia-smi is installed, but the card'} can't be read: "
            f"{status.reading_error} -- "
            + (
                "work would run without readings, because "
                "gpu.hardware_gate_fail_mode is open"
                if runs_blind else "BASTION would hold back all new work"
            ),
        )
    if gpu_name is None:
        return CheckResult(
            "NVIDIA GPU",
            CheckStatus.FAIL,
            "nvidia-smi not found or no GPU detected -- install NVIDIA drivers",
        )

    if status.temperature_c is None and status.vram_total_mb is None:
        return CheckResult(
            "NVIDIA GPU",
            CheckStatus.WARN,
            f"{gpu_name} reports no temperature and no memory size -- BASTION can't "
            "check its safety limits on this card",
        )
    if status.vram_total_mb is None:
        return CheckResult(
            "NVIDIA GPU",
            CheckStatus.WARN,
            f"{gpu_name} reports no memory size -- set gpu.total_vram_gb yourself",
        )

    vram_mb = status.vram_total_mb
    driver = _query_driver_version()
    parts = [gpu_name]
    if vram_mb > 0:
        parts.append(f"{vram_mb} MB VRAM")
    if driver:
        parts.append(f"driver {driver}")

    return CheckResult("NVIDIA GPU", CheckStatus.PASS, ", ".join(parts))


_SET_THE_SIZE = "the card did not tell its size, so set gpu.total_vram_gb to it"


async def check_other_cards(config: GPUConfig) -> CheckResult | None:
    """Say which card is watched when there are several; ``None`` when there is one."""
    names = await NvidiaBackend().list_cards(config.nvidia_smi_timeout_seconds)
    words = unwatched_cards(names)
    if words is None:
        return None
    if "index" in config.model_fields_set:
        exists = config.index < len(names)
        return CheckResult("NVIDIA cards", CheckStatus.PASS if exists else CheckStatus.FAIL, words)
    return CheckResult(
        "NVIDIA cards", CheckStatus.WARN,
        f"{words} -- set gpu.index to the card Ollama uses (docs/configuration.md)",
    )




def _smaller_cushion(gpu: GPUConfig) -> tuple[str, GPUConfig] | None:
    """The settings to change on a card this small, and the limits they would give."""
    if gpu.size_is_assumed:  # it may be a large card, and then its margins are right
        return None
    headroom, margin = suggested_cushion(gpu.total_vram_gb)
    better = {
        name: value
        for name, value in (("headroom_gb", headroom), ("hardware_margin_gb", margin))
        if value < getattr(gpu, name)
    }
    if not better:
        return None
    text = " and ".join(f"gpu.{name}: {value:g}" for name, value in better.items())
    return text, gpu.model_copy(update=better)


def _heat_and_power(gpu: GPUConfig, status: GPUStatus) -> str:
    """The limits on heat and power, as far as the card gives readings to hold them to."""
    heat, power = f"{gpu.max_temperature_c} C", f"{gpu.max_power_watts:.0f} W"
    if status.temperature_c is None and status.power_draw_watts is None:
        return "no limit on heat or power, because the card reports neither"
    if status.power_draw_watts is None:
        return f"work waits above {heat}; no limit on power, because the card does not report it"
    if status.temperature_c is None:
        return f"work waits above {power}; no limit on heat, because the card does not report it"
    return f"work waits above {heat} or {power}"


def check_limits(config: BrokerConfig, gpu_name: str | None, status: GPUStatus) -> CheckResult:
    """Say which limits the broker will apply. They are the config's own, not a table's."""
    gpu, brake = config.gpu, config.scheduler.swap_brake
    budget_gb = gpu.max_vram_gb
    if budget_gb <= 0:
        return CheckResult(
            "Limits", CheckStatus.FAIL,
            f"no memory is left for models, so no model can load: {budget_sum(gpu)}. "
            # 1 GB: room for a small model at least.
            + (_SET_THE_SIZE.capitalize() if gpu.size_is_assumed else what_to_lower(gpu, 1.0)),
        )
    parts = [f"{budget_gb:.1f} GB for models ({budget_sum(gpu)})"]
    if gpu_name is None or status.reading is GPUReading.UNKNOWN:
        parts.append("no card could be read")
    else:
        parts.append(_heat_and_power(gpu, status))
    if brake.enabled:
        # A swap is an unload and a load, and each of the two takes a token.
        a_minute = brake.refill_per_minute / (2 if brake.count_evictions else 1)
        if brake.min_spacing_seconds > 0:
            a_minute = min(a_minute, 60 / brake.min_spacing_seconds)
        parts.append(f"about {a_minute:.1f} model swaps a minute in the long run")
    else:
        parts.append("no limit on model swaps, because scheduler.swap_brake.enabled is false")
    # The whole name: the laptop card and the 5090 D are other cards.
    if gpu_name is not None and not gpu_name.endswith("GeForce RTX 5090"):
        parts.append(
            "BASTION's defaults were chosen on one RTX 5090 and not measured on this card"
        )
    if gpu.size_is_assumed:
        return CheckResult("Limits", CheckStatus.WARN, "; ".join([*parts, _SET_THE_SIZE]))
    smaller = _smaller_cushion(gpu)
    if smaller is None or budget_gb > gpu.total_vram_gb / 2:
        return CheckResult("Limits", CheckStatus.PASS, "; ".join(parts))
    text, better = smaller
    parts.append(
        f"half the card or more is kept free, so set {text} to have "
        f"{better.max_vram_gb:.1f} GB for models"
    )
    return CheckResult("Limits", CheckStatus.WARN, "; ".join(parts))


async def check_model_sizes(config: BrokerConfig, proxy_port: int | None = None) -> CheckResult:
    """Name the installed models that could not run on this card with this config.

    The sizes come from the broker's own estimator, and the two limits are the ones
    the scheduler applies: the budget, and the memory that is free on the card.
    """
    from bastion.scheduler import _ROOM_SLACK_GB

    # The estimator logs every model it sizes. Here the result says it once.
    vram_log = logging.getLogger("bastion.vram")
    level = vram_log.level
    vram_log.setLevel(logging.ERROR)
    names: list[str] | None = None
    try:
        for port in (config.ollama.port, proxy_port):
            if names is not None or port is None:
                continue
            backend = config.ollama.model_copy(update={"port": port})
            tracker = VRAMTracker(config.model_copy(update={"ollama": backend}))
            try:
                names = await tracker.installed_models()
                loaded = await tracker.get_loaded_models() if names else None
                sizes = {name: tracker.estimate_vram_gb(name) for name in names or []}
            finally:
                await tracker.close()
    finally:
        vram_log.setLevel(level)
    if names is None:
        return CheckResult("Model sizes", CheckStatus.WARN, "could not query Ollama models")
    if not names:
        return CheckResult("Model sizes", CheckStatus.PASS, "no model to check")
    free_mb = (await query_gpu_status(config.gpu.nvidia_smi_timeout_seconds)).vram_free_mb
    free_gb = None if free_mb is None else free_mb / 1024
    if free_gb is not None and loaded:
        free_gb += sum(m.vram_gb for m in loaded) + _ROOM_SLACK_GB
    kept = {
        name for name in sizes
        if (info := registry_lookup(config.models, name)) and info.always_allowed
    }
    return assess_model_sizes(sizes, config.gpu, free_gb, kept)


def assess_model_sizes(
    sizes: Mapping[str, float], gpu: GPUConfig, free_gb: float | None,
    kept: Collection[str] = (),
) -> CheckResult:
    """Judge booked sizes against the limits. Pure; see :func:`check_model_sizes`.

    *free_gb* is what the card has free once Ollama has unloaded its models, or
    ``None`` when the card does not say. *kept* are the models that ``always_allowed``
    keeps loaded, so that the others have to fit beside them.
    """

    def refused(name: str, limits: GPUConfig) -> bool:
        return sizes[name] > limits.max_vram_gb

    def waits(name: str, limits: GPUConfig, taken_gb: float = 0.0) -> bool:
        need_gb = sizes[name] + taken_gb
        return need_gb > limits.max_vram_gb or (
            free_gb is not None and free_gb < need_gb + limits.hardware_margin_gb
        )

    def listed(names: list[str]) -> str:
        return ", ".join(f"{name} ({sizes[name]:.1f} GB)" for name in names)

    too_big = [name for name in sorted(sizes) if refused(name, gpu)]
    no_room = [name for name in sorted(sizes) if name not in too_big and waits(name, gpu)]
    unfit = too_big + no_room
    staying = sorted(set(kept) - set(unfit))
    crowded_out = [
        name for name in sorted(sizes)
        if name not in unfit
        and waits(name, gpu, sum(sizes[other] for other in staying if other != name))
    ]
    budget = f"{max(0.0, gpu.max_vram_gb):.1f} GB for models"
    if not unfit and not crowded_out:
        return CheckResult(
            "Model sizes", CheckStatus.PASS,
            f"all {len(sizes)} installed model(s) fit the {budget}",
        )
    parts = []
    if too_big:
        parts.append(
            f"BASTION will refuse these, because each is booked at more than the {budget}: "
            f"{listed(too_big)}"
        )
    if no_room:
        parts.append(
            f"These will wait until they time out, because the card has {free_gb:.1f} GB free "
            f"now and each needs its size plus gpu.hardware_margin_gb "
            f"{gpu.hardware_margin_gb:g}: {listed(no_room)}"
        )
    if crowded_out:
        parts.append(
            f"always_allowed keeps {listed(staying)} loaded after the first use, and these "
            f"will then wait until they time out: {listed(crowded_out)}. Remove always_allowed, "
            "so that the models can take turns"
        )
    if unfit and gpu.size_is_assumed:
        parts.append(_SET_THE_SIZE.capitalize())
        return CheckResult("Model sizes", CheckStatus.WARN, ". ".join(parts))
    helped: list[str] = []
    smaller = _smaller_cushion(gpu)
    if smaller is not None:
        text, better = smaller
        helped = [name for name in unfit if not refused(name, better) and not waits(name, better)]
        if helped:
            parts.append(f"To run {', '.join(helped)}, set {text}")
    by_hand = {
        name: how_to_fit(gpu, sizes[name]) for name in too_big if name not in helped
    }
    for name, advice in by_hand.items():
        if advice.startswith("Lower"):
            parts.append(f"For {name}: {advice[0].lower()}{advice[1:]}")
            helped.append(name)
    if len(helped) < len(unfit):
        rest = "the others" if helped else "these"
        parts.append(
            f"For {rest}, use a smaller model, or declare the vram_gb you measured if it is less"
        )
    return CheckResult("Model sizes", CheckStatus.WARN, ". ".join(parts))


_MOVE_OLLAMA = (
    "BASTION takes that port, so move Ollama to 11435: start it with "
    "OLLAMA_HOST=127.0.0.1:11435 (docs/getting-started.md)"
)


async def _who_listens(port: int, host: str = "127.0.0.1") -> str | None:
    """Name what answers HTTP on a port: ``bastion``, ``ollama``, ``other`` or ``None``.

    BASTION passes Ollama's own pages through, so ``/`` and ``/api/tags`` look the
    same on both. ``/broker/livez`` tells them apart, except in two-port mode, where
    it lives on the other port; there the server's own header does.
    """
    try:
        # trust_env=False: a proxy set in the environment must not answer for us.
        async with httpx.AsyncClient(trust_env=False, timeout=2.0) as client:
            live = await client.get(f"http://{host}:{port}/broker/livez")
            if live.status_code == 200 and live.text.strip() == "ok":
                return "bastion"
            root = await client.get(f"http://{host}:{port}/")
    except Exception:  # noqa: BLE001 — nothing there, or nothing that speaks HTTP
        return None
    if "Ollama is running" not in root.text:
        return "other"
    return "bastion" if "uvicorn" in root.headers.get("server", "") else "ollama"


async def check_ollama(
    port: int = 11435,
    host: str = "127.0.0.1",
    proxy_port: int | None = None,
) -> CheckResult:
    """Check if Ollama is reachable on the backend port.

    When ``proxy_port`` is provided and the direct probe to ``port`` fails,
    retry via the BASTION proxy on ``proxy_port``. A successful proxy
    probe yields WARN (not FAIL) so users with locked-down direct access
    (e.g. nftables GID restriction) don't see a misleading failure.

    An Ollama that still sits on BASTION's port answers that retry just as well,
    so it is told apart first and is a FAIL.
    """
    url = f"http://{host}:{port}"
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(url, timeout=5.0)
        if resp.status_code == 200:
            return CheckResult(
                "Ollama",
                CheckStatus.PASS,
                f"reachable on {host}:{port}",
            )
        direct_err = f"HTTP {resp.status_code}"
    except Exception as e:  # noqa: BLE001
        direct_err = str(e) or "unreachable"

    if proxy_port is None:
        return CheckResult(
            "Ollama",
            CheckStatus.FAIL,
            f"unreachable on {host}:{port} -- is Ollama running on that port?",
        )

    if await _who_listens(proxy_port, host) == "ollama":
        return CheckResult(
            "Ollama",
            CheckStatus.FAIL,
            f"nothing on {host}:{port}, but Ollama itself listens on {proxy_port}. "
            f"{_MOVE_OLLAMA}",
        )

    # Fallback via BASTION proxy
    proxy_url = f"http://{host}:{proxy_port}/api/tags"
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(proxy_url, timeout=5.0)
        if resp.status_code == 200:
            return CheckResult(
                "Ollama",
                CheckStatus.WARN,
                f"direct probe {host}:{port} failed ({direct_err}); "
                f"reachable via BASTION proxy on :{proxy_port} — "
                "likely nftables lockdown (normal)",
            )
    except Exception:  # noqa: BLE001
        pass
    return CheckResult(
        "Ollama",
        CheckStatus.FAIL,
        f"unreachable on {host}:{port} ({direct_err}) and not reachable via "
        f"BASTION proxy on :{proxy_port} -- is Ollama running?",
    )


async def check_models(
    port: int = 11435,
    host: str = "127.0.0.1",
    proxy_port: int | None = None,
) -> CheckResult:
    """Check installed Ollama models and VRAM compatibility."""
    urls = [f"http://{host}:{port}/api/tags"]
    if proxy_port is not None:
        urls.append(f"http://{host}:{proxy_port}/api/tags")
    for url in urls:
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await client.get(url, timeout=5.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
            models = data.get("models", [])
            if not models:
                return CheckResult(
                    "Installed models",
                    CheckStatus.WARN,
                    "no models installed -- run: OLLAMA_HOST="
                    f"{url.split('/')[2]} ollama pull llama3.1:8b",
                )
            model_names = [m.get("name", "?") for m in models]
            return CheckResult(
                "Installed models",
                CheckStatus.PASS,
                f"{len(models)} model(s): {', '.join(model_names[:5])}"
                + (f" (+{len(models) - 5} more)" if len(models) > 5 else ""),
            )
        except Exception:  # noqa: BLE001
            continue
    return CheckResult("Installed models", CheckStatus.WARN, "could not query Ollama models")


def assess_model_registry(
    installed: Mapping[str, int | None],
    config: BrokerConfig,
    unreadable: Sequence[str] = (),
) -> tuple[CheckResult, CheckResult]:
    """Judge installed models against the registry. Pure; see check_model_registry.

    Parameters
    ----------
    installed : Mapping[str, int | None]
        Installed model name -> its built-in (Modelfile) ``num_ctx``, or
        ``None`` when the model sets none.
    config : BrokerConfig
        The broker configuration whose ``models[]`` and request overrides apply.
    unreadable : Sequence[str]
        Installed models whose built-in context could not be read. They count
        toward the registry check and make the context check WARN by name.

    Returns
    -------
    tuple[CheckResult, CheckResult]
        ("Model registry", "Built-in context") results.
    """
    global_ctx = config.request_overrides.default_num_ctx
    every_model = sorted(set(installed) | set(unreadable))
    unregistered = [n for n in every_model if registry_lookup(config.models, n) is None]
    if unregistered:
        runs_at = (
            f"run at the global num_ctx {global_ctx}" if global_ctx is not None
            else "no num_ctx injected"
        )
        registry = CheckResult(
            "Model registry",
            CheckStatus.WARN,
            f"{len(unregistered)} installed model(s) not in models[] "
            f"(sized by estimate, {runs_at}): {', '.join(unregistered)} "
            "-- declare vram_gb for each, or run: bastion --detect-models",
        )
    else:
        registry = CheckResult(
            "Model registry", CheckStatus.PASS,
            f"all {len(every_model)} installed model(s) declared in models[]",
        )

    unbounded: list[str] = []
    for name in sorted(installed):
        builtin = installed[name]
        if builtin is None or builtin <= LONG_BUILTIN_CONTEXT_TOKENS:
            continue
        entry = registry_lookup(config.models, name)
        # Mirrors the proxy's precedence: a truthy per-model default, else the
        # global default; only when both are absent does the Modelfile apply.
        overridden = bool(entry and entry.default_num_ctx) or global_ctx is not None
        if not overridden:
            unbounded.append(f"{name} ({builtin})")
    problems: list[str] = []
    if unbounded:
        problems.append(
            f"{', '.join(unbounded)} carry a built-in num_ctx above "
            f"{LONG_BUILTIN_CONTEXT_TOKENS} that /api/* requests run at in full (no "
            "default_num_ctx for them and request_overrides.default_num_ctx is null), "
            "so their KV cache is outside every VRAM booking -- give each a "
            "default_num_ctx, or a vram_gb sized at that context"
        )
    if unreadable:
        problems.append(
            f"could not read the built-in context of {', '.join(sorted(unreadable))}"
        )
    if problems:
        context = CheckResult("Built-in context", CheckStatus.WARN, "; ".join(problems))
    else:
        context = CheckResult(
            "Built-in context", CheckStatus.PASS,
            f"no installed model runs a built-in context above "
            f"{LONG_BUILTIN_CONTEXT_TOKENS} tokens unbounded",
        )
    return registry, context


def assess_context_size(
    installed: Mapping[str, int | None], config: BrokerConfig,
) -> CheckResult:
    """Say how much of a long prompt a model gets to see. Pure.

    The broker sends its own ``num_ctx`` with a request that names none. That wins
    over the model file, and Ollama cuts what does not fit without an error.
    """
    smaller = []
    for name, builtin in sorted(installed.items()):
        sent = default_num_ctx(config, name)
        if builtin is not None and sent is not None and builtin > sent:
            smaller.append(f"{name} (its own is {builtin}, it gets {sent})")
    if smaller:
        return CheckResult(
            "Context size",
            CheckStatus.WARN,
            f"{', '.join(smaller)}: a request that names no num_ctx gets less context "
            "than the model file sets, and Ollama cuts a longer prompt without an error "
            "-- raise default_num_ctx for the model in models[], and its vram_gb with it",
        )
    size = config.request_overrides.default_num_ctx
    if size is None:
        message = "Ollama decides, except for models with a default_num_ctx in models[]"
    else:
        message = (
            f"{size} tokens for a request that names no num_ctx, unless models[] says "
            "otherwise; Ollama cuts a longer prompt without an error"
        )
    return CheckResult("Context size", CheckStatus.PASS, message)


async def _read_builtin_num_ctx(
    client: httpx.AsyncClient, base: str, name: str,
) -> int | None:
    """A model's Modelfile ``num_ctx`` from ``/api/show``; None if it sets none.

    Raises on a failed request or a non-200 answer, so the caller can name the
    model as unreadable instead of passing it silently.
    """
    show = await client.post(f"{base}/api/show", json={"model": name}, timeout=5.0)
    show.raise_for_status()
    match = _NUM_CTX_PARAM.search(show.json().get("parameters", "") or "")
    return int(match.group(1)) if match else None


async def check_model_registry(
    config: BrokerConfig,
    port: int = 11435,
    host: str = "127.0.0.1",
    proxy_port: int | None = None,
) -> tuple[CheckResult, ...]:
    """Flag installed models the broker cannot size, or whose context it cannot bound.

    Reads ``/api/tags`` (direct Ollama first, then the BASTION proxy) and each
    model's ``/api/show`` parameters, then defers to
    :func:`assess_model_registry`. A model whose parameters cannot be read is
    named, not dropped; an unreachable Ollama is a WARN on both results, never
    a silent PASS. The third result, from :func:`assess_context_size`, needs the
    same answers and is there only when they could be read.
    """
    urls = [f"http://{host}:{port}"]
    if proxy_port is not None:
        urls.append(f"http://{host}:{proxy_port}")
    for base in urls:
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await client.get(f"{base}/api/tags", timeout=5.0)
                if resp.status_code != 200:
                    continue
                # A cloud model never touches the card, so it needs no entry.
                names = [
                    m["name"] for m in resp.json().get("models", [])
                    if m.get("name") and not is_cloud_model(m)
                ]
                installed: dict[str, int | None] = {}
                unreadable: list[str] = []
                for name in names:
                    try:
                        installed[name] = await _read_builtin_num_ctx(client, base, name)
                    except Exception:  # noqa: BLE001 — named in the result instead
                        unreadable.append(name)
            return (
                *assess_model_registry(installed, config, unreadable),
                assess_context_size(installed, config),
            )
        except Exception:  # noqa: BLE001
            continue
    unreachable = "could not query Ollama models"
    return (
        CheckResult("Model registry", CheckStatus.WARN, unreachable),
        CheckResult("Built-in context", CheckStatus.WARN, unreachable),
    )


def check_openai_routes(config: BrokerConfig) -> CheckResult:
    """Say which OpenAI routes are scheduled, and warn when none are (ADR-013).

    The config is all this check can see; the traffic that actually went
    around the scheduler is counted live under ``openai_routes`` on
    ``/broker/status``.
    """
    proxy = config.proxy
    routes = ", ".join(sorted(TRANSLATED_PATHS))
    if not proxy.openai_translation and proxy.openai_unscheduled == "refuse":
        return CheckResult(
            "OpenAI routes",
            CheckStatus.WARN,
            "proxy.openai_translation is false with the refuse policy: every /v1 "
            "inference request is refused",
        )
    if not proxy.openai_translation:
        return CheckResult(
            "OpenAI routes",
            CheckStatus.WARN,
            "proxy.openai_translation is false: every /v1 request runs unscheduled "
            "-- no queue, VRAM booking, swap brake, use_mmap or num_ctx",
        )
    if proxy.openai_unscheduled == "refuse":
        rest = "other /v1 inference paths are refused"
    else:
        rest = (
            "other /v1 inference paths (e.g. /v1/messages, /v1/responses) run "
            "unscheduled; /broker/status counts them under openai_routes"
        )
    return CheckResult("OpenAI routes", CheckStatus.PASS, f"{routes} scheduled; {rest}")


def check_management_gate(config: BrokerConfig) -> CheckResult:
    """Say whether model management and the safety controls need a token.

    This reads this shell's environment and the config file. A service that
    gets the hash from a systemd drop-in is not visible from here; the running
    broker reports its own state under ``management_gate`` on ``/broker/status``.
    """
    gate = ManagementGate.from_config(config.auth)
    where = "/broker/status shows the running broker's state under management_gate"
    if gate.state == "misconfigured":
        return CheckResult(
            "Model management",
            CheckStatus.FAIL,
            f"the token hash is not 64 hex characters; pull, push, delete, copy, "
            f"create, blob uploads, restart, drain, resume and the swap-brake override "
            f"will be refused. Fix {MANAGEMENT_ENV_VAR} or "
            "auth.management_token_sha256",
        )
    if gate.state == "off":
        return CheckResult(
            "Model management",
            CheckStatus.WARN,
            f"open to every local process: anything on this host can pull, delete or "
            f"replace models, restart the broker or release its swap brake. Set "
            f"{MANAGEMENT_ENV_VAR} to the SHA-256 of a token (docs/security.md); {where}",
        )
    source = MANAGEMENT_ENV_VAR if gate.status()["source"] == "env" else (
        "auth.management_token_sha256"
    )
    return CheckResult(
        "Model management", CheckStatus.PASS, f"token required (hash from {source})",
    )


def _config_for_checks(config_path: Path | None = None) -> tuple[BrokerConfig, bool]:
    """The config the broker would run with (``--config`` first), and whether it loads.

    When it does not, the defaults stand in, and nothing in them is about this card.
    """
    try:
        return load_config(config_path or _find_config_path()), True
    except Exception:  # noqa: BLE001 — check_config reports the parse error
        return BrokerConfig(), False


def _not_checked(name: str) -> CheckResult:
    return CheckResult(name, CheckStatus.WARN, "not checked, because the config does not load")


async def _why_not_listen(host: str, port: int) -> tuple[str | None, str | None]:
    """Who holds this address, and why BASTION can't listen there; two ``None`` if it can.

    It binds the way the server does, so the address counts as free when only the
    last traces of closed connections are left on it.
    """
    if not 1 <= port <= 65535:  # Linux would quietly take 99999 for 34463
        return None, f"{port} is not a port. Use a number from 1 to 65535"
    try:
        probe = await asyncio.get_running_loop().create_server(
            asyncio.Protocol, host, port, start_serving=False,
        )
    except OSError as exc:
        problem = exc
    else:
        probe.close()
        return None, None
    if problem.errno in (errno.EACCES, errno.EPERM):
        return None, (
            f"this user may not listen on port {port}. Ports below 1024 need special rights, "
            "so choose a higher one"
        )
    if problem.errno != errno.EADDRINUSE:
        number = problem.errno or 0  # below zero for a host name that nobody knows
        why = os.strerror(number) if number > 0 else problem.strerror or problem
        return None, (
            f"can't listen on {host}:{port} ({why}). server.host must be an address of this "
            "machine; 127.0.0.1 always works"
        )
    asked = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    who = await _who_listens(port, f"[{asked}]" if ":" in asked else asked)
    if who == "bastion":
        return who, f"BASTION is already running on port {port}"
    if who == "ollama":
        return who, f"Ollama itself listens on port {port}. {_MOVE_OLLAMA}"
    return who, (
        f"port {port} is in use by another program. See which one with: "
        f"sudo ss -tlnp | grep :{port}"
    )


async def check_port(
    port: int = 11434, host: str = "127.0.0.1", name: str = "Port",
) -> CheckResult:
    """Check that BASTION can listen on this address, or already does."""
    who, problem = await _why_not_listen(host, port)
    if problem is None:
        return CheckResult(name, CheckStatus.PASS, f"{port}: available")
    if who == "bastion":
        return CheckResult(name, CheckStatus.PASS, f"{port}: BASTION already running")
    return CheckResult(name, CheckStatus.FAIL, problem)


async def port_problem(config: BrokerConfig, host: str, port: int) -> str | None:
    """Why the broker can't listen on its port or its admin port, or ``None``."""
    ports = [port, config.server.admin_port] if config.server.two_port_mode else [port]
    for one in ports:
        _who, problem = await _why_not_listen(host, one)
        if problem is not None:
            return problem
    return None


def _find_config_path() -> Path | None:
    """Find config file using BASTION's search logic."""
    return _find_config(None)


def check_config(config_path: Path | None = None) -> CheckResult:
    """Check that the config file exists and that the broker can load it.

    ``config_path`` is the ``--config`` file; without it the standard search
    locations apply. When the file does not load, the other checks have run on
    the built-in defaults, and the message says so.
    """
    if config_path is not None and not config_path.is_file():
        return CheckResult(
            "Config", CheckStatus.FAIL, f"{config_path}: no such file (given with --config)",
        )
    try:
        config_path = config_path or _find_config_path()
    except OSError as exc:
        return CheckResult("Config", CheckStatus.FAIL, f"the config can't be read: {exc}")
    if config_path is None:
        return CheckResult(
            "Config",
            CheckStatus.WARN,
            "no config file found -- run: bastion --init-config",
        )

    try:
        load_config(config_path)
        return CheckResult(
            "Config",
            CheckStatus.PASS,
            f"{config_path} valid",
        )
    except Exception as e:
        return CheckResult(
            "Config",
            CheckStatus.FAIL,
            f"{config_path} does not load, so the broker will not start; the checks "
            f"above that need a config used the built-in defaults. Error: {e}",
        )


def check_config_keys(config_path: Path | None = None) -> CheckResult | None:
    """Name the config keys that do nothing; ``None`` when there are none.

    A file that does not parse is :func:`check_config`'s to report.
    """
    try:
        path = config_path or _find_config_path()
        if path is None:
            return None
        raw = _read_config(path)
    except (OSError, ConfigError):
        return None
    said: list[str] = []
    if unknown := unknown_config_keys(raw):
        said.append("these do nothing, check the spelling: " + "; ".join(
            f"{key} (did you mean {meant}?)" if meant else key for key, meant in unknown
        ))
    if idle := config_keys_without_effect(raw):
        said.append("BASTION accepts these and does nothing with them: " + "; ".join(
            f"{key} (set {instead} instead)" if instead else key for key, instead in idle
        ))
    return CheckResult("Config keys", CheckStatus.WARN, ". ".join(said)) if said else None


def _same_place(host: str, backend: str) -> bool:
    """True when Ollama's address is one that BASTION listens on itself."""
    here = {"localhost", "127.0.0.1", "::1"}
    if backend in ("", "0.0.0.0", "::"):  # as a place to connect to, these mean this machine
        backend = "127.0.0.1"
    if host in ("", "0.0.0.0", "::"):
        return backend in here or backend.startswith("127.")
    return backend == host or ("localhost" in (host, backend) and {host, backend} <= here)


def start_problem(
    config: BrokerConfig, host: str | None = None, port: int | None = None,
) -> str | None:
    """Why the broker would not start with this config, or ``None``.

    ``bastion`` asks this too, so ``--validate`` can't promise a start it refuses.
    """
    address = host or config.server.host
    refusal = public_bind_auth_error(config.auth, address)
    if refusal is not None:
        return refusal
    own = {"server.port": port or config.server.port}
    if config.server.two_port_mode:
        own["server.admin_port"] = config.server.admin_port
    for name, number in {**own, "ollama.port": config.ollama.port}.items():
        if not 1 <= number <= 65535:
            return f"{name} is {number}. Use a number from 1 to 65535"
    for name, number in own.items():
        if number == config.ollama.port and _same_place(address, config.ollama.host):
            return (
                f"{name} and ollama.port are both {number}, so BASTION would send every "
                "request to itself. Run Ollama on another port, such as 11435, and set "
                "ollama.port to it"
            )
    if config.persistence.enabled and importlib.util.find_spec("aiosqlite") is None:
        return (
            "persistence.enabled is on, but the package it needs is missing. Install it "
            'with: pip install "bastion-broker[persistence]"'
        )
    return None


def check_start(
    config: BrokerConfig, host: str | None = None, port: int | None = None,
) -> CheckResult:
    """Say whether the broker would start on this address, by the rule ``bastion`` uses."""
    refusal = start_problem(config, host, port)
    if refusal is not None:
        source = listen_address_source(config, host)
        return CheckResult("Start", CheckStatus.FAIL, f"{refusal} The address is from {source}")
    address = host or config.server.host
    return CheckResult(
        "Start", CheckStatus.PASS, f"may listen on {address}:{port or config.server.port}",
    )


def check_permissions() -> CheckResult:
    """Check GPU device node permissions."""
    dev_nvidia = Path("/dev/nvidia0")
    if not dev_nvidia.exists():
        return CheckResult(
            "Permissions",
            CheckStatus.WARN,
            "/dev/nvidia0 not found -- GPU device nodes may not be created yet "
            "(run: sudo nvidia-modprobe)",
        )

    if dev_nvidia.stat().st_mode & 0o004:  # world-readable
        return CheckResult("Permissions", CheckStatus.PASS, "GPU device nodes accessible")

    # Check if current user can read it
    try:
        with open(dev_nvidia, "rb"):
            pass
        return CheckResult("Permissions", CheckStatus.PASS, "GPU device nodes accessible")
    except PermissionError:
        return CheckResult(
            "Permissions",
            CheckStatus.FAIL,
            "/dev/nvidia0 not readable -- add user to 'video' group: "
            "sudo usermod -aG video $USER",
        )


def _query_driver_version() -> str | None:
    """Query NVIDIA driver version from nvidia-smi."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().split("\n")[0].strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


async def run_all_checks(
    ollama_port: int | None = None,
    bastion_port: int | None = None,
    ollama_host: str | None = None,
    config_path: Path | None = None,
    host: str | None = None,
    admin_port: int | None = None,
) -> list[CheckResult]:
    """Run all pre-flight checks in order.

    ``config_path`` is the file the service runs (``--config``); without it the
    standard search locations apply. Ports and hosts come from that config unless
    given here, as they do for the broker itself.

    Returns
    -------
    list[CheckResult]
        Results for each check, in order.
    """
    results: list[CheckResult] = []
    service_config, config_loads = _config_for_checks(config_path)
    ollama_port = ollama_port or service_config.ollama.port
    ollama_host = ollama_host or service_config.ollama.host
    bastion_port = bastion_port or service_config.server.port
    # Some checks read the config, so it has to say what the command line says.
    service_config.ollama.host, service_config.ollama.port = ollama_host, ollama_port
    service_config.server.port = bastion_port
    if admin_port is not None:
        service_config.server.admin_port = admin_port
    listen_on = host or service_config.server.host

    # 1. Python version (sync)
    results.append(check_python_version())

    # 2. GPU detection (async)
    gpu_result = await check_gpu(service_config.gpu)
    results.append(gpu_result)

    # 3. The limits the broker will apply
    if config_loads:
        time_limit = service_config.gpu.nvidia_smi_timeout_seconds
        gpu_name, gpu_status = _query_gpu_name(time_limit), await query_gpu_status(time_limit)
        results.append(check_limits(service_config, gpu_name, gpu_status))
    else:
        results.append(_not_checked("Limits"))

    # 3b. Cards that nobody watches (async)
    other_cards = await check_other_cards(service_config.gpu)
    if other_cards is not None:
        results.append(other_cards)

    # 4. Ollama reachable (async) — with proxy fallback
    results.append(
        await check_ollama(port=ollama_port, host=ollama_host, proxy_port=bastion_port)
    )

    # 5. Installed models (async) — with proxy fallback
    results.append(
        await check_models(port=ollama_port, host=ollama_host, proxy_port=bastion_port)
    )

    # 5b. Installed models the broker cannot size or bound (async)
    results.extend(
        await check_model_registry(
            service_config, port=ollama_port, host=ollama_host,
            proxy_port=bastion_port,
        )
    )

    # 5c. Installed models that could not run on this card
    results.append(
        await check_model_sizes(service_config, proxy_port=bastion_port)
        if config_loads else _not_checked("Model sizes")
    )

    # 5d. OpenAI routes scheduled, or left unscheduled by config
    results.append(check_openai_routes(service_config))

    # 5e. Model management behind a token, or open to every local process
    results.append(check_management_gate(service_config))

    # 6. Port availability (async -- may do HTTP check)
    results.append(await check_port(bastion_port, listen_on))
    if service_config.server.two_port_mode:
        results.append(
            await check_port(service_config.server.admin_port, listen_on, "Admin port")
        )

    # 6b. Would the broker refuse this address?
    results.append(check_start(service_config, host, bastion_port))

    # 7. Config validation (sync)
    results.append(check_config(config_path))
    dead_keys = check_config_keys(config_path)
    if dead_keys is not None:
        results.append(dead_keys)

    # 8. Permissions (sync)
    results.append(check_permissions())

    return results


def format_results(results: list[CheckResult]) -> str:
    """Format check results for terminal output."""
    lines = ["", "BASTION Pre-flight Check", "=" * 24, ""]

    for r in results:
        tag = f"[{r.status.value}]"
        lines.append(f"{tag:6s} {r.name}: {r.message}")

    passed = sum(1 for r in results if r.status == CheckStatus.PASS)
    warned = sum(1 for r in results if r.status == CheckStatus.WARN)
    failed = sum(1 for r in results if r.status == CheckStatus.FAIL)

    lines.append("")
    lines.append(f"Result: {passed} passed, {warned} warning(s), {failed} failed")

    return "\n".join(lines)


def compute_exit_code(results: list[CheckResult]) -> int:
    """Compute exit code from results: 0 = all pass/warn, 1 = any fail."""
    if any(r.status == CheckStatus.FAIL for r in results):
        return 1
    return 0
