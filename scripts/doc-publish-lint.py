#!/usr/bin/env python3
"""doc-publish-lint.py — finds internal shorthand and private names before a stranger does.

Notes written while working carry session and ticket numbers, bare commit ids, and
the names of projects that are nobody else's business. This script looks for them in
every text file, and fails when it finds one.

    python3 scripts/doc-publish-lint.py             every tracked text file
    python3 scripts/doc-publish-lint.py README.md   these files
    python3 scripts/doc-publish-lint.py some/folder every file in it, git or no git

A checkout with a ``.publish-manifest`` holds files that never go public. There, only
the tracked files on that list are read, without the folders named ``_private``.

The names to look for are not in this script, because the script itself is public.
They come from ``--names FILE``, or from ``scripts/_private/names.txt`` where that
exists. Without one, only the general patterns below are checked, and the script says
so. One name per line; ``quartz-heron`` also finds ``Quartz Heron``, ``quartz_heron``
and ``quartz.heron``, also where a page or a drawing puts markup or a backslash between
the two words. It does not find a plural, a name that runs into the next word
(``HERONBOX``), one that code puts together from two strings, or one with a character
written as its number (``\\u2011``). A line that starts with ``re:`` is a regular
expression, which is not looked for inside pictures and other binary files.

A comment on the same line or the line above silences one general pattern:

    # doc-lint: allow SESSION_CODE a part number

``ALL`` silences every general pattern. Nothing silences a private name.

Standard library only. Exit status: 0 clean, 1 something found, 2 nothing was checked.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple, NoReturn

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_NAMES = Path(__file__).resolve().parent / "_private" / "names.txt"
PUBLISH_LIST = ".publish-manifest"

PRAGMA = re.compile(r"doc-lint:\s*allow\s+([A-Za-z0-9_]+)", re.IGNORECASE)
# A linter's own codes look like session numbers.
NOQA = re.compile(r"noqa:\s*[A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*")
TAG = re.compile(r"<[^<>]*>")
# A line break or a tab as a string or a diagram writes it, the edge of a word in a
# pattern, a terminal colour code, a character as a web address writes it, and the
# backslash that Markdown puts before an underscore.
WRITTEN_SPACE = re.compile(
    r"\\+(?:(?:033|x1b|e)\[[0-9;]*m|[nrtb])|%(?!20|2D|5F)[0-9A-Fa-f]{2}")
BACKSLASH = re.compile(r"\\+")
# What may stand between the parts of a name: nothing, spaces and dashes of any kind, or
# the end of a comment line and the start of the next. Or one dot, but not a dot and a
# space, which end a sentence. Or a space, a dash or an underscore as a web address
# writes it. Some of the spaces have no width, so nobody sees them on the page.
SPACE = r"[\s_\-\u00ad\u200b-\u200d\u2060\u2010-\u2015\u2212]*"
GAP = rf"(?:\.|%(?:20|2D|5F)|{SPACE}(?:[#*/|>]+{SPACE})?)"


class Hit(NamedTuple):
    path: str
    line: int
    pattern: str
    excerpt: str


# A commit id has to follow a word that says it is one, or stand alone in backticks,
# and hold a letter. Otherwise every date and every digest would count.
GENERAL: dict[str, re.Pattern[str]] = {
    "SESSION_CODE": re.compile(r"\bS\d{2,4}\b"),
    "TICKET_CODE": re.compile(r"\bT\d{4,5}\b"),
    "WORKTREE_CODE": re.compile(r"\bWT-[A-Z0-9-]+\b"),
    "MY_CARD": re.compile(r"\bmy\s+RTX\b", re.IGNORECASE),
    "HOST_DIED": re.compile(r"\bthe\s+host\s+died\b", re.IGNORECASE),
    "ON_MY_MACHINE": re.compile(r"\bon\s+my\s+machine\b", re.IGNORECASE),
    "SHA_CITATION": re.compile(
        r"`(?=[0-9a-f]*[a-f])(?=[a-f]*[0-9])[0-9a-f]{7,40}`"
        r"|\b(?:commit|git\s+show|sha)\b\W{1,3}(?=[0-9a-f]*[a-f])(?=[a-f]*[0-9])"
        r"[0-9a-f]{7,40}\b",
        re.IGNORECASE,
    ),
}


def stop(message: str) -> NoReturn:
    print(f"doc-publish-lint: {message}", file=sys.stderr)
    sys.exit(2)


def _excerpt(text: str, longest: int = 140) -> str:
    text = " ".join(text.split())
    return text if len(text) <= longest else text[:longest].rstrip() + "..."


class Names:
    """The private names, and how to find them in a text."""

    def __init__(self, path: Path | None) -> None:
        self._plain: list[re.Pattern[str]] = []
        self._written: list[re.Pattern[str]] = []
        if path is None:
            return
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            stop(f"can't read the private names: {exc}")
        for line in (line.strip() for line in lines):
            if not line or line.startswith("#"):
                continue
            if line.startswith("re:"):
                self._written.append(re.compile(line[3:]))
            else:
                parts = [re.escape(part) for part in re.split(r"[\s_\-]+", line) if part]
                self._plain.append(re.compile(GAP.join(parts), re.IGNORECASE))
        if not self:
            stop(f"{path} holds no names, so none would be found")

    def __bool__(self) -> bool:
        return bool(self._plain or self._written)

    def find(self, text: str, plain_only: bool = False) -> Iterator[re.Match[str]]:
        for pattern in self._plain:
            for match in pattern.finditer(text):
                if _stands_alone(text, match):
                    yield match
        for pattern in () if plain_only else self._written:
            yield from pattern.finditer(text)


def _stands_alone(text: str, match: re.Match[str]) -> bool:
    """Whether the match is a word of its own: ``PelicanClient`` is, ``pelicans`` is not."""
    before = text[match.start() - 1] if match.start() else " "
    after = text[match.end()] if match.end() < len(text) else " "
    starts = not before.isalpha() or (before.islower() and match.group()[0].isupper())
    ends = not after.isalpha() or (after.isupper() and match.group()[-1].islower())
    return starts and ends


def _line_of(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _decoded(text: str) -> str:
    """The text as a reader sees it, without ``&#160;`` and backslashes, line for line."""
    text = BACKSLASH.sub("", WRITTEN_SPACE.sub(" ", text))
    return "\n".join(html.unescape(line).replace("\n", " ") for line in text.split("\n"))


def scan_general(label: str, text: str) -> Iterator[Hit]:
    allowed_above: set[str] = set()
    for number, line in enumerate(text.splitlines(), start=1):
        allowed_here = {name.upper() for name in PRAGMA.findall(line)}
        allowed = allowed_here | allowed_above
        allowed_above = allowed_here
        if "ALL" in allowed:
            continue
        cleaned = NOQA.sub("", line)
        for name, pattern in GENERAL.items():
            if name not in allowed and pattern.search(cleaned):
                yield Hit(label, number, name, _excerpt(line))


def scan_names(label: str, text: str, names: Names, is_text: bool = True) -> Iterator[Hit]:
    for match in names.find(label):
        yield Hit(label, 0, "PRIVATE_NAME", f"{match.group()!r} in the path")
    lines = text.splitlines()
    versions = [text]
    if is_text:
        # A drawing can put each half of a name into an element of its own, and a page or
        # a diagram can break a line inside one.
        without_tags = TAG.sub(lambda tag: "\n" * tag.group().count("\n"), text)
        versions += [_decoded(text), _decoded(without_tags)]
    seen: set[tuple[int, str]] = set()
    for version in versions:
        for match in names.find(version, plain_only=not is_text):
            number = _line_of(version, match.start())
            found = " ".join(match.group().split())
            if (number, found.lower()) in seen:
                continue
            seen.add((number, found.lower()))
            line = lines[number - 1] if is_text and number <= len(lines) else ""
            around = f" in: {line}" if 0 < len(line) < 300 else ""
            yield Hit(label, number, "PRIVATE_NAME", _excerpt(f"{found!r}{around}"))


def scan_file(path: Path, label: str, names: Names) -> tuple[list[Hit], bool]:
    """The findings in one file, and whether it was text."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        stop(f"can't read {label}: {exc}")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text, is_text = raw.decode("utf-16", "replace"), True
    else:
        is_text = b"\0" not in raw
        text = raw.decode("utf-8" if is_text else "latin-1", "replace")
    hits = list(scan_names(label, text, names, is_text))
    if is_text:
        hits += scan_general(label, text)
    return sorted(hits), is_text


def publish_list(root: Path) -> list[str] | None:
    """The paths that may go public, or None where everything here is public already."""
    try:
        lines = (root / PUBLISH_LIST).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    return [line.strip().rstrip("/") for line in lines
            if line.strip() and not line.strip().startswith("#")]


def tracked_files(root: Path) -> list[str]:
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        stop(f"`git ls-files` failed: {exc}")
    return [name for name in listed.split("\0") if name and (root / name).is_file()]


def from_checkout() -> tuple[list[tuple[Path, str]], str]:
    files = tracked_files(REPO_ROOT)
    allowed = publish_list(REPO_ROOT)
    note = ""
    if allowed is not None:
        kept = [name for name in files if "_private" not in Path(name).parts
                and any(name == entry or name.startswith(entry + "/") for entry in allowed)]
        note = f"{len(files) - len(kept)} tracked file(s) are not on the publish list; not read."
        files = kept
    return [(REPO_ROOT / name, name) for name in files], note


def from_paths(paths: Iterable[str]) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    for given in paths:
        path = Path(given)
        if path.is_dir():
            for folder, folders, files in os.walk(path):
                folders[:] = sorted(name for name in folders if name != ".git")
                found += [(Path(folder, name), str(Path(folder, name).relative_to(path)))
                          for name in sorted(files)]
        elif path.is_file():
            found.append((path, given))
        else:
            stop(f"no such file or folder: {given}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="doc-publish-lint.py",
        description="Look for internal shorthand and private names in what may go public.",
    )
    parser.add_argument("paths", nargs="*", metavar="PATH",
                        help="files or folders; without any, every tracked text file")
    parser.add_argument("--names", type=Path, metavar="FILE",
                        help="the private names (default: scripts/_private/names.txt, if there)")
    args = parser.parse_args(argv)

    names_file = args.names or (DEFAULT_NAMES if DEFAULT_NAMES.exists() else None)
    names = Names(names_file)
    targets, note = (from_paths(args.paths), "") if args.paths else from_checkout()
    if not targets:
        stop("no files to read, so nothing was checked")

    hits: list[Hit] = []
    binary = 0
    for path, label in targets:
        found, is_text = scan_file(path, label, names)
        hits += found
        binary += not is_text

    for hit in hits:
        print(f"{hit.path}:{hit.line}:{hit.pattern}: {hit.excerpt}")
    if note:
        print(f"doc-publish-lint: {note}")
    if not names:
        print("doc-publish-lint: no list of private names here; only the general patterns ran.")
    read = f"{len(targets)} file(s) read"
    if binary:
        read += f", {binary} of them binary and searched for names only"
    if hits:
        files = len({hit.path for hit in hits})
        print(f"doc-publish-lint: {len(hits)} finding(s) in {files} file(s); {read}.")
        return 1
    print(f"doc-publish-lint: clean; {read}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
