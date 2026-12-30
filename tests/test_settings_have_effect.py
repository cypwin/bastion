"""Every setting does something, or whoever sets it is told that it does not."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo

import bastion
from bastion.config import _nested_model
from bastion.models import (
    BrokerConfig,
    NoEffect,
    PriorityTier,
    TelemetryConfig,
    ThrashingDetectionConfig,
)

BrokerConfig.model_rebuild()  # else the profiles' own settings are not known yet

# A line for whoever reads the file. It promises nothing, so it needs no reader.
NOTES = {"session_profiles.description"}


def _settings(model: type[BaseModel], prefix: str = "") -> Iterator[tuple[str, FieldInfo]]:
    for name, field in model.model_fields.items():
        yield prefix + name, field
        nested, _by_name = _nested_model(field.annotation)
        if nested is not None:
            yield from _settings(nested, f"{prefix}{name}.")


def _names_read() -> set[str]:
    """Every attribute that some line of the package reads, also through ``getattr``."""
    read = {tier.value for tier in PriorityTier}  # base_priority() looks them up by value
    for source in Path(bastion.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                read.add(node.attr)
            elif (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "getattr" and isinstance(node.args[1], ast.Constant)
            ):
                read.add(str(node.args[1].value))
    return read


def test_a_setting_that_nothing_reads_is_marked_as_such() -> None:
    read = _names_read()
    unread = {key for key, _ in _settings(BrokerConfig) if key.split(".")[-1] not in read}
    marked = {
        key for key, field in _settings(BrokerConfig)
        if any(isinstance(m, NoEffect) for m in field.metadata)
    }
    assert "gpu.headroom_gb" not in unread, "control: this one is read"
    assert unread - NOTES == marked


def test_what_a_mark_names_instead_exists() -> None:
    known = {key for key, _ in _settings(BrokerConfig)}
    named = {
        m.instead for _, field in _settings(BrokerConfig)
        for m in field.metadata if isinstance(m, NoEffect) and m.instead
    }
    assert named and named <= known


def test_the_docs_and_the_example_offer_no_setting_without_effect() -> None:
    root = Path(__file__).resolve().parents[1]
    page = (root / "docs" / "configuration.md").read_text(encoding="utf-8")
    offered, _, gone = page.partition("\n## Settings without effect\n")
    assert gone, "control: the page has the list of old settings, and it comes last"
    offered += (root / "config" / "broker.example.yaml").read_text(encoding="utf-8")
    dead = [
        key for key, field in _settings(BrokerConfig)
        if any(isinstance(m, NoEffect) for m in field.metadata)
        and re.search(rf"\b{key.split('.')[-1]}\b", offered)
    ]
    assert dead == []


@pytest.mark.parametrize(
    ("section", "key", "typed", "meant"),
    [
        (ThrashingDetectionConfig, "mode", "Strict", "strict"),
        (TelemetryConfig, "exporter", " OTLP", "otlp"),
    ],
)
def test_a_word_counts_however_it_is_typed_and_a_wrong_one_is_refused(
    section: type[BaseModel], key: str, typed: str, meant: str,
) -> None:
    assert getattr(section(**{key: typed}), key) == meant
    with pytest.raises(ValidationError):
        section(**{key: "otpl"})
