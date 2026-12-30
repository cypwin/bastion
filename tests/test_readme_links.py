"""Every link in the README works on GitHub and on PyPI.

PyPI shows the same text as the project page, without the files around it. A relative link
leads nowhere there, and a page on PyPI can't be corrected after the upload. So a link into
the repository has to be a full address. Nothing then notices a file that was renamed, so
these tests look each address up in the checkout.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OURS = re.compile(
    r"https://(?:github\.com/cypwin/bastion/(?P<kind>blob|tree)"
    r"|raw\.githubusercontent\.com/cypwin/bastion)/main/(?P<path>[^#?]*)(?:#(?P<part>.+))?"
)


def links(page: str) -> list[str]:
    text = re.sub(r"```.*?```", "", page, flags=re.DOTALL)
    return re.findall(r"\]\(\s*<?([^)\s>]+)", text) + re.findall(
        r"""(?:href|src)=["']([^"']+)""", text) + re.findall(
        r"^\[[^\]]+\]:\s*(\S+)", text, re.MULTILINE)


def anchors(page: str) -> set[str]:
    """The ``#names`` that GitHub gives to the headings."""
    headings = re.findall(
        r"^#{1,6} +(.+?) *$", re.sub(r"```.*?```", "", page, flags=re.DOTALL), re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


def test_no_link_depends_on_the_files_around_the_page() -> None:
    found = links((ROOT / "README.md").read_text())
    assert len(found) > 20
    assert [link for link in found if not link.startswith(("https://", "#"))] == []


def test_a_link_to_a_part_of_the_page_finds_its_heading() -> None:
    page = (ROOT / "README.md").read_text()
    inside = [link.removeprefix("#") for link in links(page) if link.startswith("#")]
    assert set(inside) <= anchors(page)


def test_a_link_into_the_repository_finds_its_file() -> None:
    ours = [match for link in links((ROOT / "README.md").read_text())
            if (match := OURS.fullmatch(link))]
    assert len(ours) > 20
    for match in ours:
        target = ROOT / match["path"]
        assert target.is_dir() if match["kind"] == "tree" else target.is_file(), match[0]
        if match["part"]:
            assert match["part"] in anchors(target.read_text()), match[0]
