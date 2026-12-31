"""Model discovery — queries Ollama for installed models and estimates VRAM.

Used by ``bastion --detect-models`` to generate a ``models:`` config section
that users can paste into their ``broker.yaml``.
"""

from __future__ import annotations

import logging
import math
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from bastion.models import BrokerConfig

logger = logging.getLogger(__name__)

# Well-known embedding model name fragments, for an Ollama that does not say
_EMBEDDING_HINTS = {"embed", "bge", "e5", "gte", "nomic", "minilm", "paraphrase"}


def _is_likely_embedding(name: str) -> bool:
    """Guess from the name whether this is an embedding model."""
    name_lower = name.lower()
    return any(h in name_lower for h in _EMBEDDING_HINTS)


def is_cloud_model(entry: Mapping[str, Any]) -> bool:
    """True for an ``/api/tags`` entry that runs on Ollama's servers, not on this card.

    An Ollama that does not say so still gives the name, and next to no size.
    """
    if entry.get("remote_host") or entry.get("remote_model"):
        return True
    named = str(entry.get("name", "")).endswith(("-cloud", ":cloud"))
    return named and (entry.get("size") or 0) < 1_000_000


def detect_models(
    ollama_host: str = "127.0.0.1",
    ollama_port: int = 11435,
    config: BrokerConfig | None = None,
) -> bool:
    """Query Ollama for installed models and print a YAML config section.

    Parameters
    ----------
    ollama_host : str
        Ollama host address.
    ollama_port : int
        Ollama port.
    config : BrokerConfig, optional
        The config the output is for. Its size factor and context length are used,
        so that a pasted model is treated like one that is not declared.

    Returns
    -------
    bool
        False when Ollama gave no answer, so nothing is known about its models.
    """
    config = config or BrokerConfig()
    base_url = f"http://{ollama_host}:{ollama_port}"

    # Try to get model list from Ollama API
    models = _query_ollama_models(base_url)
    answered = models is not None

    if models is None:
        # Ollama not reachable — try CLI fallback
        models = _query_ollama_cli()
        if not models:
            print(
                f"Ollama does not answer at {ollama_host}:{ollama_port}, so its models are "
                "not known. Start it on that address (docs/getting-started.md), or set "
                "ollama.host and ollama.port in broker.yaml to where it runs.",
                file=sys.stderr,
            )
            return False
        print(f"# Ollama does not answer at {ollama_host}:{ollama_port}, where BASTION will")
        print("# look for it. This list comes from the `ollama list` command, which rounds the")
        print("# sizes. Run this again once Ollama has moved.")

    if not models:
        print("No Ollama models found.\n")
        print("Install models from https://ollama.com/library")
        print("  Popular choices:")
        print("    ollama pull llama3.1:8b        # General-purpose, booked at 6 GB")
        print("    ollama pull qwen3:8b           # Fast reasoning, booked at 6 GB")
        print("    ollama pull mistral:7b         # Efficient all-rounder, booked at 5 GB")
        print("    ollama pull nomic-embed-text   # Embeddings, booked at 0.4 GB")
        print("    ollama pull codellama:7b       # Code generation, booked at 5 GB")
        print(f"\n  Until BASTION runs, put OLLAMA_HOST={ollama_host}:{ollama_port} in front.")
        print("  After pulling, run `bastion --detect-models` again.")
        return True

    cloud = [m["name"] for m in models if m.get("cloud")]
    unsized = [m["name"] for m in models if not m["size_gb"] and not m.get("cloud")]
    local = [m for m in models if m["size_gb"] and not m.get("cloud")]
    # Asked before the first line is printed, so that no log line lands in between.
    embedding = {
        m["name"] for m in local
        if (_is_embedding(base_url, m["name"]) if answered else _is_likely_embedding(m["name"]))
    }
    factor = config.gpu.disk_size_vram_factor
    total_vram = 0.0

    print(f"# Found {len(models)} model(s) in Ollama.")
    if local:
        print("# Put this into your broker.yaml. The file can have only one `models:` section,")
        print("# so if there is a line `models: {}`, delete it.\n")
        print("models:")

    for m in local:
        name = m["name"]
        # The figure the broker books for a model that is not declared, rounded up.
        vram_gb = max(0.1, math.ceil(m["size_gb"] * factor * 10) / 10)

        print(f'  "{name}":')
        print(f"    vram_gb: {vram_gb}")
        if name in embedding:
            print('    tags: ["embedding"]')
        else:
            total_vram += vram_gb
            print(f"    default_num_ctx: {config.request_overrides.default_num_ctx or 4096}")
            print('    tags: ["general"]')
        print()

    print(f"# Each vram_gb is an estimate: the size of the model file times {factor:g}.")
    print("# For a measured value, run the model and look at nvidia-smi.")
    print("# The figure in `ollama ps` can be far too low.")
    if embedding:
        print("# An embedding model is unloaded like any other when room is needed. To keep it")
        print("# loaded, add `always_allowed: true`. Every other model then has less room.")
    if cloud:
        print(f"# Left out, because Ollama runs them in its cloud: {', '.join(cloud)}")
    if unsized:
        print(f"# Left out, because their size is not known: {', '.join(unsized)}")
    print(f"# Total models: {len(models)}")
    print(f"# Total VRAM (non-embedding): {total_vram:.1f} GB")
    return True


def _is_embedding(base_url: str, name: str) -> bool:
    """Ask Ollama what the model can do, and go by its name when that is not said."""
    try:
        import httpx

        resp = httpx.post(
            f"{base_url}/api/show", json={"model": name}, timeout=5.0, trust_env=False,
        )
        resp.raise_for_status()
        said = resp.json().get("capabilities")
    except Exception as e:
        logger.debug("Ollama did not describe %s: %s", name, e)
        said = None
    if not said:
        return _is_likely_embedding(name)
    return "embedding" in said and "completion" not in said


def _query_ollama_models(base_url: str) -> list[dict] | None:
    """Query Ollama HTTP API for model list."""
    try:
        import httpx

        resp = httpx.get(f"{base_url}/api/tags", timeout=5.0, trust_env=False)
        resp.raise_for_status()
        data = resp.json()

        models = []
        for m in data.get("models", []):
            name = m.get("name", "unknown")
            models.append({"name": name, "size_gb": (m.get("size") or 0) / (1024**3)})
            if is_cloud_model(m):
                models[-1]["cloud"] = True

        return sorted(models, key=lambda x: x["name"])

    except Exception as e:
        logger.debug("Ollama API query failed: %s", e)
        return None


def _query_ollama_cli() -> list[dict]:
    """Fallback: query models via `ollama list` CLI."""
    try:
        result = subprocess.run(
            ["ollama", "list"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return []

        models = []
        for line in result.stdout.strip().split("\n")[1:]:  # skip header
            parts = line.split()
            if not parts:
                continue
            name = parts[0]
            # Parse size from ollama list output (e.g., "4.7 GB")
            size_gb = _parse_size_from_ollama_list(parts)
            models.append({"name": name, "size_gb": size_gb})

        return sorted(models, key=lambda x: x["name"])

    except FileNotFoundError:
        logger.debug("ollama CLI not found")
        return []
    except Exception as e:
        logger.debug("ollama CLI query failed: %s", e)
        return []


def _parse_size_from_ollama_list(parts: list[str]) -> float:
    """Extract size in GB from ollama list output columns."""
    # ollama list format: NAME  ID  SIZE  MODIFIED
    # SIZE can be "4.7 GB" or "274 MB". Those are decimal units, and the broker
    # counts in binary ones.
    units = {"GB": 1000**3, "MB": 1000**2}
    for number, unit in zip(parts, parts[1:], strict=False):
        if unit.upper() in units:
            try:
                return float(number) * units[unit.upper()] / 1024**3
            except ValueError:
                pass
    return 0.0
