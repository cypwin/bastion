"""The lint that keeps internal shorthand and private names out of the public tree.

Every test works on a made-up tree with made-up names. A lint that never fires looks
the same as a clean tree, so most of these plant something and expect to be told.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINT = ROOT / "scripts" / "doc-publish-lint.py"

NAMES = """
# made-up projects
quartz-heron
PELICAN
re:(?i)\\bmy secret phrase\\b
re:NOTE_[A-Z]+_
"""


def lint(*args: str | Path, script: Path = LINT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *map(str, args)],
        capture_output=True, text=True, timeout=60, check=False,
    )


@pytest.fixture
def names(tmp_path: Path) -> Path:
    path = tmp_path / "names.txt"
    path.write_text(NAMES)
    return path


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    (path / "src").mkdir(parents=True)
    (path / "src" / "app.py").write_text("x = 1  # a comment\n")
    (path / "README.md").write_text("# A clean page\n")
    return path


def repository(path: Path) -> Path:
    """A git repository at ``path`` that carries its own copy of the lint."""
    (path / "scripts").mkdir()
    script = path / "scripts" / LINT.name
    script.write_bytes(LINT.read_bytes())
    for command in (["init", "-q"], ["add", "."]):
        subprocess.run(["git", "-C", str(path), *command], check=True, timeout=30)
    return script


def test_a_clean_folder_passes(tree: Path, names: Path) -> None:
    done = lint("--names", names, tree)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "2 file(s)" in done.stdout


@pytest.mark.parametrize("name", [
    "src/app.py", "deploy.yml", "run.sh", "page.html", "drawing.svg", "NO_SUFFIX",
    "deep/er/still/notes.toml",
])
def test_every_kind_of_text_file_is_read(tree: Path, names: Path, name: str) -> None:
    bad = tree / name
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("first line\nsee " + "S" + "131 for why\n")
    done = lint("--names", names, tree)
    assert done.returncode == 1
    assert f"{name}:2:SESSION_CODE" in done.stdout


@pytest.mark.parametrize("text", [
    "quartz-heron", "Quartz Heron", "quartz_heron", "QuartzHeron", "quartzheron",
    "the quartz-heron's job", "import quartz_heron_client", "https://x.example/quartz-heron.git",
    "a comment about quartz\n# heron that wraps", "pelican", "PELICAN_HOME", "PelicanClient",
    "my Secret Phrase", "NOTE_HERON_TO_ALL",
    "quartz.heron", "quartz%20heron", "quartz\u2011heron", "quartz\u2014heron", "quartz\u00adheron",
    "quartz%5Fheron", "url=x%2Fquartz-heron", r"\033[1mquartz-heron\033[0m",
    "quartz\u200bheron", "quartz\u2060heron",
])
def test_a_private_name_is_found_in_its_usual_spellings(
    tree: Path, names: Path, text: str,
) -> None:
    (tree / "src" / "app.py").write_text(f"# {text}\n", encoding="utf-8")
    done = lint("--names", names, tree)
    assert done.returncode == 1, text
    assert "src/app.py:1:PRIVATE_NAME" in done.stdout


@pytest.mark.parametrize("text", [
    "pelicans", "a quartz watch", "repelican", "heron quartz", "note_to_all",
    "a box of quartz. Heron and stork came later.",
])
def test_other_words_are_not_private_names(tree: Path, names: Path, text: str) -> None:
    (tree / "src" / "app.py").write_text(f"# {text}\n")
    done = lint("--names", names, tree)
    assert done.returncode == 0, done.stdout


@pytest.mark.parametrize(("name", "text"), [
    ("d.svg", "<tspan>quartz</tspan><tspan>-heron</tspan>"),
    # Rich writes every space of a saved screen like this.
    ("d.svg", '<text textLength="146">the&#160;quartz&#160;heron</text>'),
    ("d.svg", "<text>quartz</text><text>&#160;heron</text>"),
    ("d.svg", "<text>one&#10;two quartz&#160;heron</text>"),
    ("d.html", '<img alt="quartz&nbsp;heron">'),
    ("d.mmd", 'A["QUARTZ<br/>HERON"]'),
    ("d.md", "| quartz<br>heron |"),
    # Many editors write an underscore like this, and the page shows a plain one.
    ("d.md", "see QUARTZ\\_HERON"),
    ("d.md", "see quartz\\-heron"),
    # A line break as a diagram or a string writes it, inside the name and right before it.
    ("d.mmd", 'A["quartz\\nheron"]'),
    ("d.py", 'print("one\\nquartz-heron")'),
    ("d.json", '{"text": "one\\\\tquartz\\\\nheron"}'),
    # The edge of a word in a pattern: a list of private names may be one.
    ("d.py", 'NAMES = r"\\bquartz-heron\\b"'),
])
def test_a_name_that_the_markup_hides_is_found(
    tree: Path, names: Path, name: str, text: str,
) -> None:
    (tree / name).write_text(f"first line\n{text}\n")
    done = lint("--names", names, tree)
    assert done.returncode == 1
    assert f"{name}:2:PRIVATE_NAME" in done.stdout


def test_a_private_name_in_a_file_name_is_found(tree: Path, names: Path) -> None:
    (tree / "quartz-heron").mkdir()
    (tree / "quartz-heron" / "x.txt").write_text("nothing here\n")
    done = lint("--names", names, tree)
    assert done.returncode == 1
    assert "PRIVATE_NAME" in done.stdout


@pytest.mark.parametrize("content", [
    b"\x89PNG\0\0tEXtSoftware\0quartz-heron 1.2\0", "from quartz-heron\n".encode("utf-16"),
])
def test_a_private_name_inside_a_binary_file_is_found(
    tree: Path, names: Path, content: bytes,
) -> None:
    (tree / "picture.png").write_bytes(content)
    done = lint("--names", names, tree)
    assert done.returncode == 1
    assert "picture.png" in done.stdout


def test_a_pattern_is_not_looked_for_in_a_picture(tree: Path, names: Path) -> None:
    """Compressed data holds every short run of letters somewhere."""
    (tree / "picture.png").write_bytes(b"\x89PNG\0 NOTE_XY_ \0")
    assert lint("--names", names, tree).returncode == 0


def test_a_pragma_silences_shorthand_but_never_a_private_name(tree: Path, names: Path) -> None:
    code = "S" + "131"
    app = tree / "src" / "app.py"
    app.write_text(f"PART = '{code}'  # doc-lint: allow SESSION_CODE a part number\n")
    assert lint("--names", names, tree).returncode == 0
    app.write_text(f"PART = '{code}'  # doc-lint: allow TICKET_CODE the wrong name\n")
    assert lint("--names", names, tree).returncode == 1
    app.write_text("x = 'quartz-heron'  # doc-lint: allow ALL please\n")
    assert lint("--names", names, tree).returncode == 1


def test_a_linter_code_is_not_a_session_code(tree: Path, names: Path) -> None:
    (tree / "src" / "app.py").write_text("assert x  # noqa: S101\n")
    assert lint("--names", names, tree).returncode == 0


def test_an_empty_folder_is_not_called_clean(tmp_path: Path, names: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert lint("--names", names, empty).returncode == 2


def test_a_path_that_does_not_exist_is_an_error(tmp_path: Path, names: Path) -> None:
    assert lint("--names", names, tmp_path / "nowhere").returncode == 2


def test_a_names_file_that_was_asked_for_must_be_there_and_hold_names(
    tree: Path, tmp_path: Path,
) -> None:
    assert lint("--names", tmp_path / "gone.txt", tree).returncode == 2
    hollow = tmp_path / "hollow.txt"
    hollow.write_text("# only a comment\n")
    assert lint("--names", hollow, tree).returncode == 2


def test_without_a_names_file_it_says_so(tree: Path) -> None:
    script = repository(tree)
    done = lint(tree / "README.md", script=script)
    assert done.returncode == 0
    assert "no list of private names" in done.stdout


def test_a_checkout_is_scanned_by_what_git_tracks(tree: Path) -> None:
    script = repository(tree)
    (tree / "untracked.md").write_text("S" + "131\n")
    assert lint(script=script).returncode == 0
    (tree / "src" / "app.py").write_text("# S" + "131\n")
    done = lint(script=script)
    assert done.returncode == 1
    assert "src/app.py:1" in done.stdout
    assert "untracked.md" not in done.stdout


def test_a_checkout_with_a_publish_list_is_scanned_by_that_list(tree: Path) -> None:
    (tree / "attic").mkdir()
    (tree / "attic" / "old.md").write_text("S" + "131\n")
    (tree / "src" / "_private").mkdir()
    (tree / "src" / "_private" / "own.md").write_text("S" + "131\n")
    (tree / ".publish-manifest").write_text("# what goes out\nsrc\nREADME.md\nscripts\n")
    script = repository(tree)
    done = lint(script=script)
    assert done.returncode == 0, done.stdout
    assert "3 tracked file(s) are not on the publish list" in done.stdout
    (tree / "README.md").write_text("S" + "131\n")
    assert lint(script=script).returncode == 1


def test_what_this_repository_publishes_is_clean() -> None:
    if subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, check=False,
    ).stdout.strip() != str(ROOT):
        pytest.skip("not a checkout")
    done = lint()
    assert done.returncode == 0, done.stdout
