"""Presence + content-lint for the observability-expansion governance ADRs (T3).

Phase 4 of the inference-correlated observatory (see the observability-expansion
design spec, §5.6/§9) is largely a documentation deliverable: ADR-005-B and an
ADR-009 addendum record the two load-bearing governance contracts. This module
asserts those anchors are actually written down:

* ADR-005-B references the ``mcp_adapter`` gate (ADR-007) and records the
  MCP ``broker_snapshot_v1`` tool as the third operational surface
  (ADR-005 gating event #1).
* ADR-009's addendum names the observability-expansion baseline.

The metric-freeze proposal and the GATED Grafana panel catalogue are
developer-local design specs under ``docs/design/specs/`` (gitignored, not
part of the published tree / CI checkout), so their presence is no longer
asserted here.

These are cheap, non-flaky structural checks — they do not parse Markdown
semantics, only assert the kept ADR is present and contains the governance
anchors the task requires.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# Repo root = two levels up from this test file (tests/ -> repo root).
_REPO_ROOT = Path(__file__).resolve().parent.parent

ADR_005_B = _REPO_ROOT / "docs" / "adrs" / "ADR-005-B-mcp-third-surface.md"
ADR_009 = _REPO_ROOT / "docs" / "adrs" / "ADR-009-tui-deprecation-trigger.md"

# The NEW doc this task produces (the ADR-009 addendum is appended to the
# existing ADR-009, so it is checked separately, not as a new file).
_NEW_DOCS = [ADR_005_B]


@pytest.mark.parametrize("doc", _NEW_DOCS, ids=lambda p: p.name)
def test_new_doc_exists_and_nonempty(doc: Path) -> None:
    """Each new governance doc exists and has real content."""
    assert doc.exists(), f"expected doc missing: {doc}"
    assert doc.stat().st_size > 0, f"doc is empty: {doc}"


def test_adr_005_b_references_mcp_adapter_gate_and_third_surface() -> None:
    """ADR-005-B records the mcp_adapter gate + the third-surface trigger."""
    text = ADR_005_B.read_text(encoding="utf-8")
    assert "mcp_adapter" in text, "ADR-005-B must name the mcp_adapter package gate"
    assert "broker_snapshot_v1" in text, "ADR-005-B must name the MCP tool"
    assert "ADR-007" in text, "ADR-005-B must cite ADR-007 (MCP versioning)"
    # The governance anchor: this is ADR-005 gating event #1 / the third surface.
    lowered = text.lower()
    assert "gating event #1" in lowered, "ADR-005-B must record ADR-005 gating event #1"
    assert "third operational surface" in lowered or "third surface" in lowered, (
        "ADR-005-B must record the third-operational-surface trigger"
    )
    # And that the subscriber/pub-sub bus stays deferred.
    assert "subscriber" in lowered, "ADR-005-B must address the subscriber-bus deferral"


def test_adr_009_addendum_references_observability_baseline() -> None:
    """ADR-009 has a dated addendum naming the observability expansion baseline."""
    text = ADR_009.read_text(encoding="utf-8")
    assert "Addendum" in text, "ADR-009 must carry the dated addendum heading"
    assert "2026-06-19" in text, "ADR-009 addendum must be dated 2026-06-19"
    lowered = text.lower()
    assert "baseline" in lowered, (
        "ADR-009 addendum must record the TUI-instrumentation baseline reference"
    )
    assert "observability" in lowered, (
        "ADR-009 addendum must reference the observability expansion"
    )
