"""Every place that names the version names the same one.

``pyproject.toml`` decides. A place that is left behind makes the program report a version
it is not, or tells the users of a new release that nobody supports it.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
SERIES = ".".join(VERSION.split(".")[:2]) + ".x"
CLIENT = ROOT / "clients/bastion-client"


@pytest.mark.parametrize(("page", "pattern", "wanted"), [
    ("src/bastion/__init__.py", r'^__version__ = "(.+)"', VERSION),
    # The newest release that has a date. `[Unreleased]` above it is for the next one.
    ("CHANGELOG.md", r"\A(?:.*\n)*?## \[(\d[^\]]*)\] - ", VERSION),
    ("docs/api.md", r'^ *"version": "(.+)"', VERSION),
    ("SECURITY.md", r"\bBASTION `(\d.*?)`", VERSION),
    ("SECURITY.md", r"^\| +(\S+) +\| :white_check_mark:", SERIES),
    ("SECURITY.md", r"^\| < (\S+) +\| :x:", SERIES.removesuffix(".x")),
])
def test_this_place_names_the_version(page: str, pattern: str, wanted: str) -> None:
    if wanted != VERSION and re.search("[a-z]", VERSION):
        pytest.skip("a test version changes nothing about which series is supported")
    named = re.findall(pattern, (ROOT / page).read_text(), re.MULTILINE)
    assert named, f"{page} no longer names a version like this; find out where it went"
    assert set(named) == {wanted}, page


def test_no_other_page_names_a_version_as_the_present_one() -> None:
    """A command or an example with a version in it goes stale with the next release."""
    pages = [ROOT / "README.md", ROOT / "Dockerfile", ROOT / "docker-compose.yml",
             *ROOT.glob("docs/*.md"), *ROOT.glob("examples/**/*.*"), *ROOT.glob("config/*.yaml")]
    pattern = re.compile(
        r"(?:bastion-broker==|cypwin/bastion:|\bbastion |/blob/v)(\d+\.\d+\.\d+\S*)")
    stale = [f"{page.relative_to(ROOT)}: {found[0]}" for page in pages
             if page.name != "releasing.md"  # its examples name the release to come
             for found in pattern.finditer(page.read_text()) if found[1] != VERSION]
    assert len(pages) > 15
    assert stale == []


def test_the_client_package_names_one_version_too() -> None:
    package = tomllib.loads((CLIENT / "pyproject.toml").read_text())["project"]["version"]
    module = (CLIENT / "bastion_client/__init__.py").read_text()
    assert re.findall(r'^__version__ = "(.+)"', module, re.MULTILINE) == [package]
