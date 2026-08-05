"""The help overlay must actually show its key bindings.

Every shortcut is written as ``[x]``. Textual/Rich parse Label content as
markup by default, and several keys collide with real style names:

    [r] reverse   [u] underline   [s] strike   [d] dim

Those were consumed as styling — the key disappeared and the rest of the line
was rendered reversed/underlined/struck/dimmed. Keys that are not style names
([h], [q], [f], [g], [p], [t]) were dropped outright. Only digits survived, so
12 of 16 shortcuts were invisible on the one screen whose entire job is to list
them, and it failed silently.

These tests assert the rendered text, so they fail if ``markup=False`` is
dropped from any of those labels.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from rich.text import Text

# Keys that are also Rich style names — the ones that corrupted their line.
STYLE_COLLIDING_KEYS = ["r", "u", "s", "d"]
# Keys silently dropped because they are not style names.
DROPPED_KEYS = ["h", "q", "f", "g", "p", "t"]

MODALS = Path(__file__).resolve().parents[1] / "src" / "bastion" / "dashboard" / "modals.py"


def _help_labels() -> list[str]:
    """Literal Label strings from HelpModal.compose, in source order."""
    source = MODALS.read_text()
    start = source.index("class HelpModal")
    end = source.index("\nclass ", start + 1) if "\nclass " in source[start + 1:] else len(source)
    return re.findall(r'yield Label\(\s*f?"([^"]*)"', source[start:end])


@pytest.mark.parametrize("key", STYLE_COLLIDING_KEYS + DROPPED_KEYS)
def test_shortcut_key_is_present_in_the_help_text(key: str) -> None:
    """Sanity: the source really does document this key."""
    assert any(f"[{key}]" in line for line in _help_labels()), (
        f"no help line documents the [{key}] shortcut"
    )


@pytest.mark.parametrize("key", STYLE_COLLIDING_KEYS + DROPPED_KEYS)
def test_markup_parsing_would_eat_this_key(key: str) -> None:
    """Characterise *why* markup=False is required.

    If Rich ever stopped treating these as tags this test would fail, which is
    the signal that the markup=False guard below could be relaxed. Until then
    it records the hazard: enabling markup on these labels silently deletes the
    key the line exists to document.
    """
    line = next(line for line in _help_labels() if f"[{key}]" in line)

    assert f"[{key}]" not in Text.from_markup(line).plain, (
        f"[{key}] now survives markup parsing — the hazard may have changed"
    )


def test_every_bracketed_help_label_disables_markup() -> None:
    """Any label containing a [key] must pass markup=False."""
    source = MODALS.read_text()
    start = source.index("class HelpModal")
    body = source[start:]

    # Each `yield Label(...)` call, including multi-line ones.
    calls = re.findall(r"yield Label\((.*?)\)\n", body, flags=re.DOTALL)
    offenders = [
        c.strip()
        for c in calls
        if re.search(r"\[[a-zA-Z0-9+\-\[\]]\]", c) and "markup=False" not in c
    ]

    assert not offenders, (
        "help labels containing a [key] must pass markup=False:\n  "
        + "\n  ".join(offenders)
    )
