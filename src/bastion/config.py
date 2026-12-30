"""Configuration loading for BASTION.

Loads broker.yaml and validates with Pydantic models. Falls back to
sensible defaults if no config file is found.  GPU parameters default
to auto-detection via nvidia-smi when not explicitly set.
"""

from __future__ import annotations

import difflib
import functools
import logging
import math
import os
import subprocess
import sys
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin

import yaml  # type: ignore[import-untyped]  # types-PyYAML not installed; stub in dev deps
from pydantic import BaseModel, ValidationError
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from bastion.gpu.nvidia import ask_card, watch_card
from bastion.models import BrokerConfig, NoEffect

# Avoid circular import — BrokerConfig fields used by _apply_gpu_profile
# are accessed via attribute, not import.

logger = logging.getLogger(__name__)


def listen_address_source(config: BrokerConfig, given_host: str | None) -> str:
    """Where the listen address comes from: ``--host``, or the file that set it."""
    if given_host:
        return "--host"
    return f"server.host in {config.loaded_from or 'the built-in defaults'}"


def _build_config_search_paths() -> list[Path]:
    """The shared places a config is looked for, in order.

    ``/etc/bastion/`` is only included on Linux. The user's own config folder is
    not here: it depends on the environment, so :func:`_find_config` asks for it
    on every call.
    """
    paths = [
        Path("config/broker.yaml"),
        Path("broker.yaml"),
    ]
    if sys.platform == "linux":
        paths.append(Path("/etc/bastion/broker.yaml"))
    return paths


_CONFIG_SEARCH_PATHS = _build_config_search_paths()


class ConfigError(ValueError):
    """A config file BASTION can't use. The text says what is wrong, and where in the file."""

    def __init__(self, path: Path, problem: str) -> None:
        super().__init__(problem)
        self.path = path


def _read_config(path: Path) -> dict[str, Any]:
    """The settings in the file, with an empty section left out as if it were absent."""
    try:
        with open(path, encoding="utf-8") as f:
            loader = yaml.SafeLoader(f)
            try:
                top = loader.get_single_node()
                if top is not None:
                    _settle_doubled_keys(top, path, set())
                raw = None if top is None else loader.construct_document(top)
            finally:
                loader.dispose()
    except ConfigError:
        raise
    except yaml.MarkedYAMLError as exc:
        raise ConfigError(path, _in_plain_words(exc)) from exc
    except (yaml.YAMLError, ValueError) as exc:  # not text, or a date that does not exist
        raise ConfigError(path, f"it can't be read: {getattr(exc, 'reason', exc)}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(
            path, "it holds no settings. Write a section such as `gpu:` with its settings "
            "indented below it",
        )
    return _without_empty_sections(raw, BrokerConfig)


def _in_plain_words(exc: yaml.MarkedYAMLError) -> str:
    """Where the file stops being YAML, and what is wrong there."""
    what = exc.problem or exc.context or "this is not YAML"
    if "\\t" in what:
        what = "there is a tab here, and YAML wants spaces"
    elif "<block" in what:
        what = "the indentation does not match the lines above"
    elif what == "mapping values are not allowed here":
        what = "there is a second colon, or the indentation does not match the lines above"
    elif exc.context_mark is not None:
        what += f" (in the part that begins on line {exc.context_mark.line + 1})"
    mark = exc.problem_mark or exc.context_mark
    return f"line {mark.line + 1}: {what}" if mark else what


@functools.cache
def _warn_once(text: str) -> None:
    """``--validate`` reads the file more than once, and one line is enough."""
    logger.warning("%s", text)


def _settle_doubled_keys(node: Node, path: Path, seen: set[int]) -> None:
    """Refuse a key given twice, unless one of the two is empty and can go.

    YAML keeps the last one and drops the other silently. That could be a whole section
    of safety limits, or the models someone just pasted. An empty one beside a section
    holds nothing to lose, and older example configs end with ``models: {}``. Beside
    anything else it may be meant: ``trusted_hosts: []`` trusts no host.
    """
    if id(node) in seen:  # an alias points back to a node that was looked at already
        return
    seen.add(id(node))
    if isinstance(node, SequenceNode):
        for item in node.value:
            _settle_doubled_keys(item, path, seen)
    if not isinstance(node, MappingNode):
        return
    kept: dict[str, tuple[Node, Node]] = {}
    empty: list[tuple[Node, Node]] = []
    for pair in node.value:
        key, value = pair
        if isinstance(key, ScalarNode) and key.tag != "tag:yaml.org,2002:merge":
            if key.value in kept:
                both = (kept[key.value], pair)
                lines = " and ".join(str(k.start_mark.line + 1) for k, _ in both)
                twice = f"`{key.value}` stands there twice, on lines {lines}"
                # Of two empty ones, `[]` is still a value and a key with nothing after it is not.
                empties = sorted(
                    (one for one in both if not one[1].value),
                    key=lambda one: one[1].tag != "tag:yaml.org,2002:null",
                )
                section = any(isinstance(one, MappingNode) and one.value for _, one in both)
                spare = empties[0] if empties and (section or len(empties) == 2) else None
                if spare is None:
                    raise ConfigError(
                        path, f"{twice}, and only the last one would count. Put both into one",
                    )
                line = spare[0].start_mark.line + 1
                _warn_once(f"{path}: {twice}. Line {line} is empty and does not count. Delete it")
                empty.append(spare)
                if spare is pair:
                    continue
            kept[key.value] = pair
        _settle_doubled_keys(value, path, seen)
    node.value = [pair for pair in node.value if pair not in empty]


def _without_empty_sections(raw: dict[Any, Any], model: type[BaseModel]) -> dict[Any, Any]:
    """Leave out sections and lists with nothing in them, so that they keep their defaults.

    That is what is left when every line below ``gpu:`` is commented out. A single
    setting without a value stays in and is reported.
    """
    kept: dict[Any, Any] = {}
    for key, value in raw.items():
        field = model.model_fields.get(str(key))
        if field is not None:
            nested, by_name = _nested_model(field.annotation)
            if value is None and (nested or get_origin(field.annotation) in (dict, list, set)):
                continue
            if nested is not None and not by_name and isinstance(value, dict):
                value = _without_empty_sections(value, nested)
        kept[key] = value
    return kept


_SECTION = "should be a section, with its settings indented below it"
_EXPECTED = {
    "float": "should be a number", "int": "should be a whole number",
    "bool": "should be true or false", "string": "should be text; put it in quotes",
    "list": "should be a list", "set": "should be a list", "dict": _SECTION, "model": _SECTION,
}


def _name_the_settings(exc: ValidationError) -> str:
    """The settings pydantic refused, by the names they have in the file."""
    said = []
    for error in exc.errors():
        name = ".".join(str(part) for part in error["loc"])
        kind = error["type"].split("_")[0]
        if error["type"] == "missing":
            said.append(f"`{name}` is missing")
            continue
        wanted = _EXPECTED.get(kind) or error["msg"].removeprefix("Input ")
        if error["input"] is None:
            said.append(f"`{name}` has no value; it {wanted}")
            continue
        # A value is shown only where it can't be a key or a token.
        value = f", not {error['input']!r}" if kind in ("float", "int", "bool") else ""
        said.append(f"`{name}` {wanted}{value}")
    return "; ".join(said)


def unknown_config_keys(raw: Any) -> list[tuple[str, str | None]]:
    """The keys in a raw config that no setting reads, each with a likely correction.

    Pydantic drops an unknown key without a word, so a misspelled safety limit
    kept its default and nobody was told.
    """
    found: list[tuple[str, str | None]] = []
    if isinstance(raw, dict):
        _collect_unknown(raw, BrokerConfig, "", found)
    return found


def _collect_unknown(
    raw: dict[Any, Any], model: type[BaseModel], prefix: str,
    found: list[tuple[str, str | None]],
) -> None:
    for key, value in raw.items():
        name = str(key)
        field = model.model_fields.get(name)
        if field is None:
            close = _closest_field(name, model)
            found.append((prefix + name, prefix + close if close else None))
            continue
        nested, by_name = _nested_model(field.annotation)
        if nested is None or not isinstance(value, dict):
            continue
        if by_name:  # models: {"any name": {settings}}
            for entry, settings in value.items():
                if isinstance(settings, dict):
                    _collect_unknown(settings, nested, f"{prefix}{name}.{entry}.", found)
        else:
            _collect_unknown(value, nested, f"{prefix}{name}.", found)


def config_keys_without_effect(
    raw: Any, model: type[BaseModel] = BrokerConfig, prefix: str = "",
) -> list[tuple[str, str]]:
    """The keys in a raw config that are known and do nothing, each with what to set instead."""
    found: list[tuple[str, str]] = []
    if not isinstance(raw, dict):
        return found
    for name, field in model.model_fields.items():
        if name not in raw:
            continue
        found += [(prefix + name, m.instead) for m in field.metadata if isinstance(m, NoEffect)]
        nested, by_name = _nested_model(field.annotation)
        if nested is not None and not by_name:
            found += config_keys_without_effect(raw[name], nested, f"{prefix}{name}.")
    return found


def _closest_field(name: str, model: type[BaseModel]) -> str | None:
    fields = list(model.model_fields)
    close = difflib.get_close_matches(name, fields, n=1, cutoff=0.7)
    if close:
        return close[0]
    # A part of the real name: num_ctx for default_num_ctx.
    containing = [f for f in fields if len(name) >= 5 and name in f]
    return containing[0] if len(containing) == 1 else None


def _nested_model(annotation: Any) -> tuple[type[BaseModel] | None, bool]:
    """The settings class behind a field, and whether it sits in a mapping by name."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation, False
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in (Union, UnionType):
        for arg in args:
            nested, by_name = _nested_model(arg)
            if nested is not None:
                return nested, by_name
    if origin is dict and len(args) == 2:
        nested, _ = _nested_model(args[1])
        return nested, True
    return None, False


def load_config(path: Path | None = None, *, with_profile: bool = True) -> BrokerConfig:
    """Load and validate BASTION configuration.

    Parameters
    ----------
    path : Path, optional
        Explicit path to broker.yaml. If None, searches standard locations.
    with_profile : bool
        ``False`` leaves the calibrated GPU profile out, to see what it changes.

    Returns
    -------
    BrokerConfig
        Validated configuration with defaults for missing fields.

    Raises
    ------
    ConfigError
        The file is there but can't be used. Its text is meant for the user.
    """
    config_path = _find_config(path)

    if config_path is None:
        logger.info(
            "No config file found \u2014 using defaults. "
            "Run `bastion --init-config` to generate a config file, "
            "then `bastion --detect-models` to discover your Ollama models."
        )
        config = BrokerConfig()
        # _loaded_from stays None for default/no-file configs.
        _apply_what_the_file_does_not_say(config, with_profile=with_profile)
        return config

    logger.info("Loading config from %s", config_path)

    raw = _read_config(config_path)

    for key, meant in unknown_config_keys(raw):
        logger.warning(
            "Config key '%s' in %s is not a BASTION setting, so it does nothing%s",
            key, config_path, f". Did you mean '{meant}'?" if meant else "",
        )
    for key, instead in config_keys_without_effect(raw):
        logger.warning(
            "Config key '%s' in %s has no effect: BASTION accepts it and does nothing "
            "with it%s", key, config_path, f". Set '{instead}' instead" if instead else "",
        )

    # Remember which GPU fields the user explicitly set
    user_gpu = raw.get("gpu", {}) if isinstance(raw.get("gpu"), dict) else {}

    try:
        config = BrokerConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(config_path, _name_the_settings(exc)) from exc
    # Record the source path so /broker/catalog can surface registry_source.
    # ``resolve()`` makes it absolute and follows symlinks — stable for ops.
    try:
        config._loaded_from = config_path.resolve()
    except OSError:
        config._loaded_from = config_path
    _apply_what_the_file_does_not_say(
        config, explicit_gpu_fields=set(user_gpu.keys()), with_profile=with_profile,
    )

    if not config.models:
        logger.info(
            "No models registered in config. BASTION will estimate VRAM for "
            "unknown models. Run `bastion --detect-models` to auto-discover "
            "installed Ollama models."
        )

    return config


def _apply_what_the_file_does_not_say(
    config: BrokerConfig, explicit_gpu_fields: set[str] | None = None,
    *, with_profile: bool = True,
) -> None:
    """Ask the card, then the calibrated profile, then the environment.

    The environment comes last because it overrides everything else. All three
    count without a config file too.
    """
    resolve_gpu_defaults(config, explicit_fields=explicit_gpu_fields)
    gpu_profile = _load_gpu_profile() if with_profile else None
    if gpu_profile:
        _apply_gpu_profile(config, gpu_profile, detected_gpu_name=_detect_gpu_name())
    _apply_env_overrides(config)


# What nvidia-smi is asked for when the config does not say.
_DETECTED_FIELDS = frozenset({"total_vram_gb", "max_power_watts"})


def resolve_gpu_defaults(
    config: BrokerConfig,
    explicit_fields: set[str] | None = None,
) -> None:
    """Auto-detect GPU parameters that weren't explicitly configured.

    Queries ``nvidia-smi`` for total VRAM, GPU name, and TDP.
    Only overwrites fields that were left at their defaults (i.e. not
    present in the user's ``broker.yaml``).

    Where the card does not tell, conservative figures stand in, and the config
    remembers which ones. The first reading that has them replaces them.

    Parameters
    ----------
    config : BrokerConfig
        Configuration to mutate in-place.
    explicit_fields : set[str], optional
        Field names the user explicitly set in their config file.
        These will NOT be overwritten by auto-detection, except
        ``total_vram_gb: 0``, which means "auto-detect" (older example configs
        have that line).
    """
    explicit = set(explicit_fields or ())
    if config.gpu.total_vram_gb <= 0:
        explicit.discard("total_vram_gb")

    watch_card(config.gpu.index)
    config.gpu._assumed = frozenset()
    if explicit >= _DETECTED_FIELDS:
        return  # User specified everything — skip detection

    try:
        result = subprocess.run(
            ask_card(
                "--query-gpu=name,memory.total,power.limit", "--format=csv,noheader,nounits",
            ),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip())

        line = result.stdout.strip().split("\n")[0]
        parts = [p.strip() for p in line.split(",")]
        gpu_name = parts[0] if len(parts) > 0 else "Unknown GPU"
        # Each figure stands alone: a laptop card says "[N/A]" for its power limit.
        vram_mb = _positive(parts[1]) if len(parts) > 1 else 0.0
        power_limit_w = _positive(parts[2]) if len(parts) > 2 else 0.0

        if "total_vram_gb" not in explicit:
            config.gpu.total_vram_gb = round(vram_mb / 1024, 1) if vram_mb else 8.0
            if not vram_mb:
                config.gpu._assumed |= {"total_vram_gb"}
                logger.warning(
                    "%s does not report its memory size \u2014 assuming 8 GB. Set "
                    "gpu.total_vram_gb to the real size", gpu_name,
                )

        if "max_power_watts" not in explicit:
            if power_limit_w:
                config.gpu.max_power_watts = power_limit_w
            else:
                config.gpu._assumed |= {"max_power_watts"}

        logger.info(
            "Auto-detected GPU: %s, %.0f MB VRAM (%.1f GB), %.0f W TDP",
            gpu_name, vram_mb, config.gpu.total_vram_gb, config.gpu.max_power_watts,
        )

    except FileNotFoundError:
        logger.info(
            "nvidia-smi not found \u2014 running without GPU monitoring. "
            "Install NVIDIA drivers for full functionality."
        )
        config.gpu._assumed = _DETECTED_FIELDS - explicit
        if "total_vram_gb" not in explicit:
            config.gpu.total_vram_gb = 8.0  # Conservative fallback
    except Exception as e:
        config.gpu._assumed = _DETECTED_FIELDS - explicit
        logger.warning(
            "GPU auto-detection failed: %s \u2014 using conservative defaults until the "
            "card can be read", e,
        )
        if "total_vram_gb" not in explicit:
            config.gpu.total_vram_gb = 8.0


def _positive(text: str) -> float:
    """The number nvidia-smi gave, or 0 when it gave none, as in ``[N/A]``."""
    try:
        return max(0.0, float(text))
    except ValueError:
        return 0.0


def _apply_env_overrides(config: BrokerConfig) -> None:
    """Apply BASTION_* environment variable overrides to the config.

    Environment variables take highest precedence — they override both
    config file values and defaults.  This is the primary configuration
    mechanism for Docker / CI / systemd environments.

    Supported variables:

    - ``BASTION_OLLAMA_HOST`` — Ollama backend host
    - ``BASTION_OLLAMA_PORT`` — Ollama backend port
    - ``BASTION_PORT`` — BASTION listen port
    - ``BASTION_ADMIN_PORT`` — Admin/A2A port (0 = disabled)
    - ``BASTION_GPU_TOTAL_VRAM_GB`` — Total GPU VRAM in GB
    - ``BASTION_GPU_MAX_TEMP_C`` — Max GPU temperature threshold
    - ``BASTION_GPU_MAX_POWER_W`` — Max GPU power threshold
    - ``BASTION_AUTH_ENABLED`` — Enable auth (true/false/1/0)
    - ``BASTION_API_KEYS`` — Comma-separated admin API keys
    - ``BASTION_AUDIT_TIER`` — Audit tier (1, 2, or 3)
    """
    overrides_applied = []

    def _env_str(key: str) -> str | None:
        return os.environ.get(key)

    def _env_int(key: str) -> int | None:
        val = os.environ.get(key)
        if val is not None:
            try:
                return int(val)
            except ValueError:
                logger.warning("Invalid integer for %s: %r", key, val)
        return None

    def _env_float(key: str) -> float | None:
        val = os.environ.get(key)
        if val is not None:
            try:
                return float(val)
            except ValueError:
                logger.warning("Invalid float for %s: %r", key, val)
        return None

    def _env_bool(key: str) -> bool | None:
        val = os.environ.get(key)
        if val is not None:
            return val.lower() in ("true", "1", "yes")
        return None

    # Ollama
    if (sv := _env_str("BASTION_OLLAMA_HOST")) is not None:
        config.ollama.host = sv
        overrides_applied.append("BASTION_OLLAMA_HOST")
    if (iv := _env_int("BASTION_OLLAMA_PORT")) is not None:
        config.ollama.port = iv
        overrides_applied.append("BASTION_OLLAMA_PORT")

    # Server
    if (iv := _env_int("BASTION_PORT")) is not None:
        config.server.port = iv
        overrides_applied.append("BASTION_PORT")
    if (iv := _env_int("BASTION_ADMIN_PORT")) is not None:
        config.server.admin_port = iv
        overrides_applied.append("BASTION_ADMIN_PORT")

    # GPU
    if (fv := _env_float("BASTION_GPU_TOTAL_VRAM_GB")) is not None:
        config.gpu.total_vram_gb = fv
        config.gpu._assumed -= {"total_vram_gb"}
        overrides_applied.append("BASTION_GPU_TOTAL_VRAM_GB")
    if (iv := _env_int("BASTION_GPU_MAX_TEMP_C")) is not None:
        config.gpu.max_temperature_c = iv
        overrides_applied.append("BASTION_GPU_MAX_TEMP_C")
    if (fv := _env_float("BASTION_GPU_MAX_POWER_W")) is not None:
        config.gpu.max_power_watts = fv
        config.gpu._assumed -= {"max_power_watts"}
        overrides_applied.append("BASTION_GPU_MAX_POWER_W")

    # Auth
    if (bv := _env_bool("BASTION_AUTH_ENABLED")) is not None:
        config.auth.enabled = bv
        overrides_applied.append("BASTION_AUTH_ENABLED")
    if (sv := _env_str("BASTION_API_KEYS")) is not None:
        config.auth.api_keys = [k.strip() for k in sv.split(",") if k.strip()]
        overrides_applied.append("BASTION_API_KEYS")

    # Audit
    if (iv := _env_int("BASTION_AUDIT_TIER")) is not None:
        config.audit.tier = iv
        overrides_applied.append("BASTION_AUDIT_TIER")

    # Persistence
    if (bv := _env_bool("BASTION_PERSISTENCE_ENABLED")) is not None:
        config.persistence.enabled = bv
        overrides_applied.append("BASTION_PERSISTENCE_ENABLED")
    if (sv := _env_str("BASTION_PERSISTENCE_DB_PATH")) is not None:
        config.persistence.database_path = sv
        overrides_applied.append("BASTION_PERSISTENCE_DB_PATH")

    if overrides_applied:
        logger.info("Config overrides from environment: %s", ", ".join(overrides_applied))


def _load_gpu_profile(path: Path | None = None) -> dict | None:
    """Load calibrated GPU profile if it exists.

    Parameters
    ----------
    path : Path, optional
        Explicit path. If None, checks ~/.config/bastion/gpu-profile.yaml.

    Returns
    -------
    dict or None
        Parsed profile data, or None if no profile exists.
    """
    from bastion.paths import token_path

    try:
        # Beside the token, and like it without creating the folder: a service user
        # may read its home and not write to it.
        path = path or token_path().parent / "gpu-profile.yaml"
        if not path.exists():
            return None
    except (OSError, RuntimeError) as exc:  # RuntimeError: the user has no home at all
        logger.warning("Not looking for a calibrated GPU profile: %s", exc)
        return None

    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if isinstance(data, dict) and "calibrated" in data:
            logger.info(
                "Using calibrated GPU profile from %s (tested %s on %s)",
                path,
                data.get("tested", {}).get("date", "unknown"),
                data.get("gpu", {}).get("name", "unknown"),
            )
            return data
    except Exception as e:
        logger.warning("Failed to load GPU profile from %s: %s", path, e)

    return None


def _detect_gpu_name() -> str | None:
    """Query ``nvidia-smi`` for the detected GPU name.

    Used to verify a calibrated ``gpu-profile.yaml`` was recorded on the card
    that is actually present. Returns ``None`` when no card can be detected
    (no driver / container / non-NVIDIA host) — in which case staleness cannot
    be proven and the profile is NOT refused on name grounds.
    """
    try:
        result = subprocess.run(
            ask_card("--query-gpu=name", "--format=csv,noheader"),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        name = result.stdout.strip().split("\n")[0].strip()
        return name or None
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None


def _gpu_names_match(recorded: str, detected: str) -> bool:
    """Case-insensitive, whitespace-tolerant GPU-name equality."""
    return recorded.strip().casefold() == detected.strip().casefold()


def _made_on_another_card(profile: dict, detected_gpu_name: str | None) -> str | None:
    """The card a profile was recorded on, when that is not the one in this machine."""
    gpu = profile.get("gpu")
    recorded = str(gpu.get("name") or "").strip() if isinstance(gpu, dict) else ""
    if detected_gpu_name and recorded and not _gpu_names_match(recorded, detected_gpu_name):
        return recorded
    return None


def calibrated_in_force(detected_gpu_name: str | None) -> dict[str, Any]:
    """The limits a start takes from the profile on disk; empty when it takes none."""
    profile = _load_gpu_profile() or {}
    calibrated = profile.get("calibrated")
    if not isinstance(calibrated, dict) or _made_on_another_card(profile, detected_gpu_name):
        return {}
    return calibrated


def limits_loosened(
    kept: dict[str, Any], left: dict[str, Any], path: Path | None = None,
) -> list[str]:
    """What gets looser when a profile holds the limits *left* and no longer those *kept*.

    One line for each setting, with both figures as a start with the config at *path*
    would have them. Empty when the config or the environment has the say anyway.
    """
    level = logger.level
    logger.setLevel(logging.CRITICAL)  # a start says all this, and none is happening here
    try:
        plain = load_config(path, with_profile=False)

        def started_with(calibrated: dict[str, Any]) -> dict[str, Any]:
            config = plain.model_copy(deep=True)
            _apply_gpu_profile(config, {"calibrated": calibrated})
            _apply_env_overrides(config)
            return config.model_dump()

        return _differences(started_with(kept), started_with(left))
    finally:
        logger.setLevel(level)


def _differences(kept: dict[str, Any], left: dict[str, Any], prefix: str = "") -> list[str]:
    lines: list[str] = []
    for key, value in kept.items():
        if isinstance(value, dict):
            lines += _differences(value, left[key], f"{prefix}{key}.")
        elif value != left[key]:
            lines.append(f"{prefix}{key}: {value} with it, {left[key]} without")
    return lines


def _figure(calibrated: dict, key: str) -> float | None:
    """A figure from the profile; ``None`` when it is missing or not a number."""
    if key not in calibrated:
        return None
    try:
        value = float(calibrated[key])
    except (TypeError, ValueError):
        value = math.nan
    if math.isfinite(value):
        return value
    logger.warning(
        "Calibrated GPU profile: %s is %r, not a number, so it does nothing",
        key, calibrated[key],
    )
    return None


def _apply_gpu_profile(
    config: BrokerConfig,
    profile: dict,
    detected_gpu_name: str | None = None,
) -> None:
    """Tighten limits with a calibrated GPU profile. It can never loosen one.

    That holds for a value from ``broker.yaml`` and for a default alike. The stress
    test works through the broker, so it can't have tried anything the limits in force
    did not allow. A looser figure therefore was not measured. Older versions wrote
    such figures, and their profiles are still on people's disks.

    A profile recorded on another card than ``detected_gpu_name`` is refused as a whole.

    Every figure that is applied or refused is logged with both values.
    """
    # --- Staleness guard: refuse a profile recorded on a different card -------
    recorded_name = _made_on_another_card(profile, detected_gpu_name)
    if recorded_name is not None:
        logger.warning(
            "GPU profile stale for detected GPU: profile was calibrated on %r but "
            "the detected card is %r — REFUSING to apply; running on the "
            "conservative portable floor (swap brake stays enabled).",
            recorded_name, detected_gpu_name,
        )
        return

    cal = profile.get("calibrated")
    if not isinstance(cal, dict):
        cal = {}
    scheduler, brake = config.scheduler, config.scheduler.swap_brake
    tightened: list[str] = []
    refused: list[str] = []

    def tighten(target: BaseModel, attr: str, value: float, *, more_is_tighter: bool) -> None:
        current = getattr(target, attr)
        if value == current:
            return
        change = f"{attr} ({current} → {value})"
        if (value > current) == more_is_tighter:
            setattr(target, attr, value)
            tightened.append(change)
        else:
            refused.append(change)

    if (rate := _figure(cal, "safe_swap_rate_per_min")) is not None:
        # At least 1, so that a card is slowed down and not shut out for good.
        tighten(brake, "refill_per_minute", max(1.0, rate), more_is_tighter=False)
        critical = max(2, round(rate))
        tighten(scheduler, "swap_rate_critical_threshold", critical, more_is_tighter=False)
        tighten(scheduler, "swap_rate_warn_threshold", critical - 1, more_is_tighter=False)
    if (burst := _figure(cal, "safe_burst_depth")) is not None:
        # At least one token, else no swap could ever proceed.
        tighten(brake, "bucket_capacity", max(1.0, burst), more_is_tighter=False)
    if (together := _figure(cal, "max_concurrent_requests")) is not None:
        tighten(
            scheduler, "max_concurrent_dispatches", max(1, int(together)), more_is_tighter=False,
        )
    if (ceiling := _figure(cal, "thermal_ceiling_c")) is not None:
        tighten(config.gpu, "max_temperature_c", int(ceiling), more_is_tighter=False)
    if (headroom_mb := _figure(cal, "vram_headroom_mb")) is not None:
        tighten(config.gpu, "headroom_gb", headroom_mb / 1024.0, more_is_tighter=True)
    # A profile from an older version also holds a cooldown_seconds. It is not used: it is
    # half the time the card took to cool down, up to a minute, and not a pause that
    # loads need. scheduler.cooldown_seconds stays as it is set.

    # Warn has to come before critical, or the first step of the slowdown is skipped.
    if scheduler.swap_rate_warn_threshold >= scheduler.swap_rate_critical_threshold:
        scheduler.swap_rate_warn_threshold = max(1, scheduler.swap_rate_critical_threshold - 1)

    if tightened:
        logger.info("Calibrated GPU profile tightens: %s", ", ".join(tightened))
    if refused:
        logger.warning(
            "Calibrated GPU profile would RELAX: %s. Kept as before: a profile can only "
            "tighten a limit. To allow more, set the value in broker.yaml. A new "
            "`bastion --stress-test` replaces the profile",
            ", ".join(refused),
        )
    if not tightened and not refused:
        logger.info("Calibrated GPU profile: nothing in it is tighter than the limits in force")


def _find_config(explicit_path: Path | None) -> Path | None:
    """Find the config file: the explicit path, else the first one that exists.

    A folder named by ``BASTION_CONFIG_DIR`` comes first, because someone chose
    it. Otherwise the user's own config folder comes after the shared places.
    ``~/.config/bastion`` is always the last resort, wherever the variables point:
    a config there holds someone's safety limits.
    """
    if explicit_path is not None:
        if explicit_path.exists():
            return explicit_path
        raise FileNotFoundError(
            f"Config file not found: {explicit_path}. "
            "Mount your broker.yaml at /etc/bastion/broker.yaml "
            "or pass --config /path/to/broker.yaml. "
            "Template: https://github.com/cypwin/bastion/blob/main/config/broker.example.yaml"
        )

    places = list(_CONFIG_SEARCH_PATHS)
    if chosen := os.environ.get("BASTION_CONFIG_DIR"):  # empty counts as unset
        places.insert(0, Path(chosen) / "broker.yaml")
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        places.append(Path(xdg) / "bastion" / "broker.yaml")
    for search_path in places:
        if search_path.exists():
            return search_path
    return _config_in_home()


def _config_in_home() -> Path | None:
    """The last resort. Nobody named this place, so not being let in is no error."""
    try:
        path = Path.home() / ".config" / "bastion" / "broker.yaml"
        return path if path.exists() else None
    except (OSError, RuntimeError) as exc:  # RuntimeError: the user has no home at all
        logger.warning("Not looking for a config in the home folder: %s", exc)
        return None
