"""The source package holds what is named, not everything that happens to lie about.

It is built from a folder. Whatever else is in that folder (notes, a live config, an old
copy) would go to PyPI with it, and nothing on PyPI can be taken back.
"""

from __future__ import annotations

import os
import shutil
import tarfile
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
SDIST = PROJECT["tool"]["hatch"]["build"]["targets"]["sdist"]


@pytest.fixture(scope="module")
def unpacked(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A source package, built in a folder with stray files and unpacked again."""
    sdist = pytest.importorskip("hatchling.builders.sdist", reason="hatchling is not installed")
    tmp_path = tmp_path_factory.mktemp("package")
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in ("pyproject.toml", *SDIST["only-include"]):
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if (ROOT / name).is_dir():
            shutil.copytree(ROOT / name, target, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy(ROOT / name, target)
    for stray in ("notes.md", "attic/2026/old.md", "config/broker.yaml", "tests/_private/t.py",
                  "src/bastion/_private/t.py", "src/other/x.py"):
        (tree / stray).parent.mkdir(parents=True, exist_ok=True)
        (tree / stray).write_text("private\n")
    here = Path.cwd()
    os.chdir(tree)
    try:
        built = next(iter(sdist.SdistBuilder(str(tree)).build(directory=str(tmp_path / "out"))))
    finally:
        os.chdir(here)
    with tarfile.open(built) as archive:
        archive.extractall(tmp_path / "unpacked", filter="data")
    (folder,) = (tmp_path / "unpacked").iterdir()
    return folder


def test_the_list_says_what_goes_in() -> None:
    named = SDIST["only-include"]
    assert not [name for name in named if name in (".", "/", "config") or "*" in name]
    missing = [name for name in named if not (ROOT / name).exists()]
    assert not missing


def test_a_stray_file_stays_out(unpacked: Path) -> None:
    held = {str(path.relative_to(unpacked)) for path in unpacked.rglob("*")}
    assert "src/bastion/__main__.py" in held
    assert "config/broker.example.yaml" in held
    assert "LICENSE" in held
    assert not [name for name in held
                if name.startswith(("notes", "attic", "src/other", "config/broker.yaml"))
                or "_private" in name]


def test_nothing_is_in_it_that_needs_a_file_that_is_not(unpacked: Path) -> None:
    """The tests read scripts, guides and unit files. Without those, dozens of them fail,
    and a packager could not tell that from a broken program. An image needs its config."""
    assert not (unpacked / "conftest.py").exists()
    assert not (unpacked / "tests").exists()
    assert not (unpacked / "Dockerfile").exists()


def test_the_package_built_from_it_installs_what_the_extras_say(
    unpacked: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel = pytest.importorskip("hatchling.builders.wheel")
    monkeypatch.chdir(unpacked)
    built = next(iter(wheel.WheelBuilder(str(unpacked)).build(directory=str(tmp_path))))
    with zipfile.ZipFile(built) as archive:
        (name,) = (one for one in archive.namelist() if one.endswith(".dist-info/METADATA"))
        said = Parser().parsestr(archive.read(name).decode())
        assert "bastion/broker.example.yaml" in archive.namelist()
    needs = said.get_all("Requires-Dist") or []
    # Older install commands name `a2a`. It has to exist, and to cost nothing.
    assert "a2a" in (said.get_all("Provides-Extra") or [])
    assert not [one for one in needs if "a2a" in one]
    assert [one for one in needs if one.startswith("textual") and "dashboard" in one]


def test_ci_and_the_release_can_build_one() -> None:
    """Without hatchling the tests above are skipped, and nobody would notice."""
    for name in ("ci.yml", "release.yml"):
        said = (ROOT / ".github/workflows" / name).read_text()
        installs = [line for line in said.splitlines() if 'pip install -e ".[dev' in line]
        assert installs, name
        assert all("hatchling" in line for line in installs), name
