#!/usr/bin/env python3
"""Print the changelog section of a release, or say why the release must not go out.

    python scripts/release_notes.py v0.7.0          the broker
    python scripts/release_notes.py client-v0.3.0   the client package

The tag, ``pyproject.toml`` and ``__version__`` have to name the same version, and the
changelog needs a dated section with some text in it. Otherwise nothing is printed and
the exit status is 1. The release workflows run this first.

Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple, NoReturn

REPOSITORY = "https://github.com/cypwin/bastion"
TAG = re.compile(r"(client-v|v)(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?)")
# A line that has to stay on its own: a heading, a list item, a table row, a rule.
STARTS_NEW = re.compile(r"\s*(?:#{1,6} |[-*+] |\d+\. |\||---)")
RELATIVE_LINK = re.compile(r"\]\((?![a-z]+:|#)([^)\s]+)\)")


class Package(NamedTuple):
    folder: str
    module: str


PACKAGES = {
    "v": Package(".", "src/bastion/__init__.py"),
    "client-v": Package("clients/bastion-client", "bastion_client/__init__.py"),
}


def stop(message: str) -> NoReturn:
    print(f"release_notes: {message}", file=sys.stderr)
    sys.exit(1)


def check_versions(folder: Path, module: str, version: str) -> None:
    project = tomllib.loads((folder / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project["version"] != version:
        stop(f"the tag says {version}, pyproject.toml says {project['version']}")
    found = re.search(r'^__version__ = "([^"]+)"', (folder / module).read_text(encoding="utf-8"),
                      re.MULTILINE)
    said = found.group(1) if found else "nothing"
    if said != version:
        stop(f"the tag says {version}, {module} says {said}")


def section(changelog: str, version: str) -> str:
    heading = re.search(
        rf"^## \[{re.escape(version)}\] - \d{{4}}-\d\d-\d\d[ ]*$", changelog, re.MULTILINE)
    if heading is None:
        stop(f"CHANGELOG.md has no line '## [{version}] - YYYY-MM-DD'")
    rest = changelog[heading.end():]
    following = re.search(r"^## \[", rest, re.MULTILINE)
    text = rest[:following.start() if following else None].strip()
    if not text:
        stop(f"the section for {version} in CHANGELOG.md is empty")
    return text


def unwrap(text: str) -> str:
    """Join wrapped lines, because a release page breaks the line at every line end."""
    lines: list[str] = []
    in_code = False
    for line in text.splitlines():
        fence = line.lstrip().startswith("```")
        quoted = line.startswith("> ") and bool(lines) and lines[-1].startswith("> ")
        joins = (
            not in_code and not fence and line.strip() and lines and lines[-1].strip()
            and not STARTS_NEW.match(line)
            and not lines[-1].lstrip().startswith(("#", "|", "```"))
            and (quoted or not line.startswith(">"))
        )
        if joins:
            split_word = re.search(r"\w-$", lines[-1])
            lines[-1] += ("" if split_word else " ") + (line[2:] if quoted else line).strip()
        else:
            lines.append(line)
        in_code ^= fence
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the changelog section of a release.")
    parser.add_argument("tag", help="v0.7.0 for the broker, client-v0.3.0 for the client")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="the repository (default: this one)")
    args = parser.parse_args(argv)

    tag = TAG.fullmatch(args.tag)
    if tag is None:
        stop(f"the tag has to look like v0.7.0 or client-v0.3.0, not {args.tag!r}")
    prefix, version = tag.groups()
    package = PACKAGES[prefix]
    folder = args.root / package.folder
    check_versions(folder, package.module, version)
    text = unwrap(section((folder / "CHANGELOG.md").read_text(encoding="utf-8"), version))
    place = "" if package.folder == "." else package.folder + "/"
    print(RELATIVE_LINK.sub(rf"]({REPOSITORY}/blob/{args.tag}/{place}\1)", text))
    return 0


if __name__ == "__main__":
    sys.exit(main())
