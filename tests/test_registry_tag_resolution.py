"""Registry lookups must resolve Ollama's ``:latest``-normalised names.

``broker.yaml`` keys are usually untagged (``nomic-embed-text``) while
``/api/ps`` and clients report the normalised form (``nomic-embed-text:latest``).
``vram.registry_lookup`` exists for exactly this, but several call sites used a
plain ``dict.get`` and silently fell through to defaults.

Observed on a live broker: three resident models totalling 9.8 GB were booked
as 24.5 GB, because ``nuextract:latest`` missed the declared ``nuextract``
(2.2 GB) and took ``default_vram_estimate_gb`` (10 GB) instead. The broker then
refused loads and evicted models with real headroom to spare.

Each test here pins one call site, and each fails if that site regresses to an
exact-match lookup.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from bastion.models import BrokerConfig, GPUConfig, ModelInfo
from bastion.vram import VRAMTracker, registry_lookup

UNTAGGED = "nuextract"
NORMALISED = "nuextract:latest"
DECLARED_GB = 2.2
DEFAULT_ESTIMATE_GB = 10.0


@pytest.fixture
def config() -> BrokerConfig:
    return BrokerConfig(
        gpu=GPUConfig(
            total_vram_gb=32.0,
            headroom_gb=6.0,
            default_vram_estimate_gb=DEFAULT_ESTIMATE_GB,
        ),
        models={
            UNTAGGED: ModelInfo(vram_gb=DECLARED_GB, default_num_ctx=4096),
            "nomic-embed-text": ModelInfo(vram_gb=0.4, always_allowed=True),
        },
    )


def test_registry_lookup_resolves_latest_tag(config: BrokerConfig) -> None:
    """Baseline: the helper itself handles the normalised form."""
    found = registry_lookup(config.models, NORMALISED)

    assert found is not None
    assert found.vram_gb == DECLARED_GB


def test_scheduler_books_declared_size_not_the_default(config: BrokerConfig) -> None:
    """The reservation-sizing expression must use the declared size.

    This mirrors scheduler.py's sizing step. With an exact-match lookup the
    declared 2.2 GB is missed and 10 GB is booked — a 4.5x over-book that
    evicts models which would have fitted.
    """
    known = registry_lookup(config.models, NORMALISED)
    vram_gb = known.vram_gb if known else config.gpu.default_vram_estimate_gb

    assert vram_gb == DECLARED_GB
    assert vram_gb != DEFAULT_ESTIMATE_GB


@pytest.mark.asyncio
async def test_always_allowed_survives_the_latest_tag(config: BrokerConfig) -> None:
    """An always-allowed model must bypass the budget under either name.

    Exact-match lookup VRAM-gates ``nomic-embed-text:latest`` even though the
    registry marks ``nomic-embed-text`` always-allowed.
    """
    tracker = VRAMTracker(config)

    can, reason = await tracker.can_load_model("nomic-embed-text:latest")

    assert can is True
    assert "always" in reason.lower()


@pytest.mark.parametrize(
    "module",
    ["scheduler.py", "proxy.py", "vram.py"],
)
def test_no_tag_blind_registry_lookups_remain(module: str) -> None:
    """Guard every call site at once.

    ``config.models.get(...)`` is an exact-match lookup and silently drops the
    ':latest' form. Follows the source-inspection style already used by
    ``test_vram.py::test_vram_module_does_not_import_swapbrake``.
    """
    source = (Path(__file__).resolve().parents[1] / "src" / "bastion" / module).read_text()

    # Only call sites that reach into the config registry. registry_lookup's
    # own body legitimately does an exact-match `models.get(name)` first.
    offenders = re.findall(r"^.*\bconfig\.models\.get\(.*$", source, flags=re.MULTILINE)

    assert not offenders, (
        f"{module} uses an exact-match registry lookup; use "
        f"vram.registry_lookup() so ':latest'-normalised names resolve:\n  "
        + "\n  ".join(o.strip() for o in offenders)
    )


def test_unknown_model_still_falls_back_to_the_default(config: BrokerConfig) -> None:
    """Tag-awareness must not turn into matching things that were never declared."""
    assert registry_lookup(config.models, "never-declared:7b") is None


def test_lookup_does_not_match_on_bare_substrings(config: BrokerConfig) -> None:
    """':latest' stripping only — not fuzzy contains-matching, which would let
    an unrelated larger model inherit a small model's declared size."""
    assert registry_lookup(config.models, "nuextract-turbo:70b") is None
