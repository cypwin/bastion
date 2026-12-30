"""docs/configuration.md against the settings the program takes, in both directions.

The page is called the full reference. A setting that is missing there can only be
found by reading the code, and one that is there but not in the code does nothing.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from enum import Enum
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel

import bastion
from bastion.config import _nested_model, unknown_config_keys
from bastion.models import BrokerConfig, PriorityTier, SwapBrakeConfig
from bastion.swapbrake import SwapBrake
from bastion.vram import default_num_ctx

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "docs" / "configuration.md"
EXAMPLE = REPO / "config" / "broker.example.yaml"

TOP_TEN = "## The ten settings people change"
OLD = "## Settings without effect"

# Older versions took these, and this one no longer does.
GONE = {"complexity_routing.complex_action"}
# A line for whoever reads the file. Nothing reads it, and nobody expects that.
NOTES = {"session_profiles.description"}
# These have a row, and nothing reads them yet. Once something does, the entry has to go,
# or a row that turns false again would pass.
NOT_READ_YET: set[str] = set()

BrokerConfig.model_rebuild()  # else the profiles' own settings are not known yet


# ── What the program takes ───────────────────────────────────────────────


def _settings(model: type[BaseModel] = BrokerConfig, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Each setting with its default; ``models.vram_gb`` stands for one of any model."""
    for name, field in model.model_fields.items():
        nested, _by_name = _nested_model(field.annotation)
        if nested is not None:
            yield from _settings(nested, f"{prefix}{name}.")
        else:
            yield prefix + name, (
                "required" if field.is_required() else field.get_default(call_default_factory=True)
            )


def _names_read() -> set[str]:
    """Every attribute that some line of the package reads, also through ``getattr``."""
    read = {tier.value for tier in PriorityTier}  # these are looked up by their value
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


def _without_effect() -> set[str]:
    read = _names_read()
    return {key for key, _ in _settings() if key.rsplit(".", 1)[-1] not in read} - NOTES


# ── What the page says ───────────────────────────────────────────────────


def _part(page: str, heading: str) -> str:
    """The text under a ``##`` heading, down to the next one."""
    assert page.count(f"\n{heading}\n") == 1, f"the page has no single heading {heading!r}"
    return page.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0]


def _rows(text: str, first: str) -> Iterator[list[str]]:
    """The cells of every table whose first column is called *first*."""
    inside = False
    for line in text.splitlines():
        if not line.startswith("|"):
            inside = False
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
        if cells[0] == first:
            inside = True
        elif inside and not re.fullmatch(r":?-+:?", cells[0]):
            yield cells


def _value(cell: str) -> Any:
    """A default as the page writes it, which is how it would stand in the file."""
    text = cell.strip("`")
    value = yaml.safe_load(text)
    if isinstance(value, dict) and value and set(value.values()) == {None}:
        return set(value)  # {"/api/blobs", "/api/create"}
    return value


def _documented(page: str) -> list[tuple[str, Any]]:
    """Each setting that has a row in the section of its own name, with its default."""
    found = []
    for section in re.split(r"^### ", page, flags=re.M)[1:]:
        name, _, text = section.partition("\n")
        for cells in _rows(text.split("\n## ", 1)[0], "Field"):
            found.append((f"{name.strip()}.{cells[0].strip('`')}", _value(cells[2])))
    return found


def _old(page: str) -> set[str]:
    return {cells[0].strip("`") for cells in _rows(_part(page, OLD), "Old setting")}


def _differences(page: str) -> list[str]:
    """What the page and the program do not agree on."""
    rows, old = _documented(page), _old(page)
    listed, known = dict(rows), dict(_settings())
    counted = Counter(key for key, _ in rows)
    found = [f"{key}: {times} rows" for key, times in counted.items() if times > 1]
    found += [f"{key}: the program has no such setting" for key in listed.keys() - known.keys()]
    found += [f"{key}: no row on the page" for key in known.keys() - listed.keys() - old]
    unread = _without_effect()
    false_rows = (listed.keys() & unread) - NOT_READ_YET
    found += [f"{key}: has a row, but nothing reads it" for key in false_rows]
    found += [f"{key}: is read now, so it is no exception" for key in NOT_READ_YET - unread]
    found += [f"{key}: said to do nothing, but it does" for key in listed.keys() & old]
    found += [f"{key}: said to be old, but it never was" for key in old - known.keys() - GONE]
    found += [
        f"{key}: said to do nothing, but it does"
        for key in (old & known.keys()) - listed.keys() - unread
    ]
    for key in listed.keys() & known.keys():
        default = known[key].value if isinstance(known[key], Enum) else known[key]
        if listed[key] != default:
            found.append(f"{key}: the page says {listed[key]!r}, the program {default!r}")
    return sorted(found)


# ── The page and the program ─────────────────────────────────────────────


def test_every_setting_has_a_row_and_every_row_a_setting() -> None:
    assert len(dict(_settings())) > 100, "control: the walk finds the nested sections too"
    assert _differences(PAGE.read_text(encoding="utf-8")) == []


_ROW = re.compile(r"^\| `min_spacing_seconds` .*\n", re.M)
_OLD_ROW = "| `gpu.power_headroom_pct` | Lower `gpu.max_power_watts` |\n"
_FALSE_ROW = "| `power_headroom_pct` | float | `0.0` | Holds work back earlier |\n"


@pytest.mark.parametrize(("change", "complaint"), [
    (lambda page: _ROW.sub("", page),
     "scheduler.swap_brake.min_spacing_seconds: no row on the page"),
    (lambda page: _ROW.sub(lambda row: row[0] + "| `made_up` | int | `1` | Nothing |\n", page),
     "scheduler.swap_brake.made_up: the program has no such setting"),
    (lambda page: _ROW.sub("| `min_spacing_seconds` | float | `9.0` | A pause |\n", page),
     "scheduler.swap_brake.min_spacing_seconds: the page says 9.0, the program 8.0"),
    (lambda page: page.replace("| `gpu.power_headroom_pct` |", "| `gpu.headroom_gb` |"),
     "gpu.headroom_gb: said to do nothing, but it does"),
    (lambda page: page.replace("| `gpu.power_headroom_pct` |", "| `gpu.power_made_up` |"),
     "gpu.power_made_up: said to be old, but it never was"),
    (lambda page: page.replace(_OLD_ROW, "").replace(
        "| `headroom_gb` |", _FALSE_ROW + "| `headroom_gb` |"),
     "gpu.power_headroom_pct: has a row, but nothing reads it"),
])
def test_control_a_page_that_drifted_is_noticed(change: Any, complaint: str) -> None:
    page = PAGE.read_text(encoding="utf-8")
    changed = change(page)
    assert changed != page
    assert complaint in _differences(changed)


@pytest.mark.parametrize(("section", "named"), [
    # The count of reloads is a stand-in for this figure of Ollama's.
    ("scheduler.swap_brake", "`expires_at`"),
    # A busy processor is on neither of the two correlation routes.
    ("observability.correlation", "`/broker/snapshot`"),
])
def test_a_section_names_what_decides_whether_its_settings_show(section: str, named: str) -> None:
    text = PAGE.read_text(encoding="utf-8").split(f"\n### {section}\n", 1)[1]
    assert named in re.split(r"^##", text, flags=re.M)[0]


def test_the_page_links_to_headings_it_has() -> None:
    page = PAGE.read_text(encoding="utf-8")
    anchors = set(re.findall(r'<a id="([^"]+)">', page))
    for heading in re.findall(r"^#+ (.+)$", page, flags=re.M):
        anchors.add(re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-"))
    links = set(re.findall(r"\]\(#([^)]+)\)", page))
    assert links
    assert links - anchors == set()


# ── The ten settings, on the page and in the example ─────────────────────


def _top_ten() -> dict[str, Any]:
    rows = _rows(_part(PAGE.read_text(encoding="utf-8"), TOP_TEN), "Setting")
    return {re.sub(r"[`\[\]]|\(#.*?\)", "", cells[0]): _value(cells[1]) for cells in rows}


def _leaves(raw: dict[str, Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    for key, value in raw.items():
        if isinstance(value, dict) and value and prefix + key != "models":
            yield from _leaves(value, f"{prefix}{key}.")
        else:
            yield prefix + key, value


def test_the_page_opens_with_ten_settings_and_their_defaults() -> None:
    page = PAGE.read_text(encoding="utf-8")
    assert re.findall(r"^## .+$", page, flags=re.M)[0] == TOP_TEN
    ten = _top_ten()
    assert len(ten) == 10
    known = {**dict(_settings()), "models": {}}
    assert ten == {key: known.get(key) for key in ten}


def test_the_example_holds_the_ten_settings_and_no_more() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    active = dict(_leaves(yaml.safe_load(text)))
    ten = _top_ten()
    assert ten.pop("models") == {}
    assert active == ten, "they stand there with their defaults, so the file changes nothing"
    assert "docs/configuration.md" in text


def _said_first(key: str) -> dict[str, str]:
    """What the opening table and the example say about one of the ten."""
    rows = _rows(_part(PAGE.read_text(encoding="utf-8"), TOP_TEN), "Setting")
    line = rf"^ *{key.rsplit('.', 1)[-1]}:.*\n(?: +#.*\n)*"
    comment = re.search(line, EXAMPLE.read_text(encoding="utf-8"), flags=re.M)
    assert comment is not None
    return {
        "page": next(" ".join(cells[2:]) for cells in rows if f"`{key}`" in cells[0]),
        "example": comment[0],
    }


def _seconds_for_a_swap(**settings: float) -> float:
    """How long the brake holds a swap that unloads another model, after many of them."""
    now = 0.0
    brake = SwapBrake(SwapBrakeConfig(**settings), clock=lambda: now)
    began = now
    for _ in range(10):
        began = now
        for step in (brake.record_unload, brake.record_load):
            while brake.peek("a-model").action != "proceed":
                now += 0.5
            step("a-model")
    return now - began


def test_the_pause_between_loads_is_not_said_to_speed_up_every_switch() -> None:
    usual = _seconds_for_a_swap()
    assert _seconds_for_a_swap(min_spacing_seconds=1.0) == usual == 24.0
    assert _seconds_for_a_swap(refill_per_minute=20.0) < usual / 2
    for place, text in _said_first("scheduler.swap_brake.min_spacing_seconds").items():
        assert "refill_per_minute" in text and "24" in text, place


def test_the_general_context_size_is_not_said_to_reach_a_listed_model() -> None:
    config = BrokerConfig.model_validate({
        "request_overrides": {"default_num_ctx": 16384}, "models": {"listed": {"vram_gb": 5.8}},
    })
    assert [default_num_ctx(config, name) for name in ("listed", "other")] == [4096, 16384]
    for place, text in _said_first("request_overrides.default_num_ctx").items():
        assert "listed under `models`" in text, place


def test_the_models_in_the_example_work_once_uncommented() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    block = re.search(r"^# models:\n(?:#   .*\n)+", text, flags=re.M)
    assert block is not None
    raw = yaml.safe_load(text + re.sub(r"^# ", "", block[0], flags=re.M))
    assert unknown_config_keys(raw) == []
    assert BrokerConfig(**raw).models
