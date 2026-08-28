#!/usr/bin/env python3
"""doc-publish-lint.py — pre-publish leak guard for BASTION's tracked docs.

BASTION's docs get drafted with internal shorthand: session/ticket/worktree
bookkeeping codes, AI-swarm process vocabulary (design councils, agent
teams, dissent logs), internal milestone/handoff names, single-operator
provenance asides ("my RTX", "the host died"), and bare git SHAs cited as if
the reader has repo access. All of that gets scrubbed before a doc ships
publicly — this script is the gate that stops a scrubbed phrase from
silently creeping back into a later commit. It greps every git-tracked
*.md/*.rst/*.txt file (or an explicit file list) for the known leak
patterns and fails the run if any survive.

Usage:
    python3 scripts/doc-publish-lint.py
    python3 scripts/doc-publish-lint.py docs/architecture.md README.md

Suppress a specific known-safe line with an inline pragma (same line or the
line immediately above the flagged one):
    <!-- doc-lint: allow M58 legacy design doc kept for archival context -->
Suppress every pattern on a line with `allow ALL <reason>`.

STDLIB ONLY: re, subprocess, sys, argparse, pathlib. No third-party imports.
Exit status: 0 = clean, 1 = one or more hits (report printed to stdout),
2 = tool/usage error (e.g. `git ls-files` failed).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable, NamedTuple, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

# Suffixes considered "docs" when scanning the default tracked set.
DOC_SUFFIXES = {".md", ".rst", ".txt", ".mmd"}

# Known-safe files that are allowed to permanently contain leak-pattern text
# (e.g. a changelog entry describing a fixed leak, or this linter's own test
# fixtures). Paths are relative to REPO_ROOT, matched exactly as printed by
# `git ls-files`. Empty by default — prefer the inline pragma over adding
# entries here; only use this for a file where an inline pragma can't be
# placed line-by-line.
ALLOWLIST_FILES: set[str] = set()

# Inline suppression pragma:
#   <!-- doc-lint: allow PATTERN_NAME optional free-text reason -->
# PATTERN_NAME may be a pattern's `name` (see PATTERNS below) or the literal
# token ALL to suppress every pattern on the covered line(s).
_PRAGMA_RE = re.compile(
    r"<!--\s*doc-lint:\s*allow\s+([A-Za-z0-9_]+)(?:\s+.*?)?-->",
    re.IGNORECASE,
)

MatchTuple = tuple[int, int, str]
Matcher = Callable[[str], Iterable[MatchTuple]]


class Pattern:
    """A single leak pattern: either a compiled regex or a custom matcher."""

    __slots__ = ("name", "description", "_regex", "_matcher")

    def __init__(
        self,
        name: str,
        description: str,
        regex: Optional[re.Pattern[str]] = None,
        matcher: Optional[Matcher] = None,
    ) -> None:
        if (regex is None) == (matcher is None):
            raise ValueError(f"{name}: provide exactly one of regex/matcher")
        self.name = name
        self.description = description
        self._regex = regex
        self._matcher = matcher

    def finditer(self, line: str) -> Iterable[MatchTuple]:
        if self._matcher is not None:
            yield from self._matcher(line)
            return
        assert self._regex is not None
        for m in self._regex.finditer(line):
            yield m.start(), m.end(), m.group(0)


def _rx(pattern: str, ignorecase: bool = True) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE if ignorecase else 0)


# ---------------------------------------------------------------------------
# Bare-SHA-citation matcher: kept deliberately low-false-positive. A hex
# token of 7-40 chars is only flagged when it (a) sits inside backticks, or
# (b) follows a citation keyword (commit / git show / SHA) within a short
# span. Either way it must contain at least one a-f hex letter, so plain
# digit runs (dates, phone numbers, version strings) don't trip it.
# ---------------------------------------------------------------------------
_HEX_TOKEN_RE = re.compile(r"[0-9a-fA-F]{7,40}")
_BACKTICK_HEX_RE = re.compile(r"`([0-9a-fA-F]{7,40})`")
_SHA_KEYWORD_RE = re.compile(r"\b(?:commit|git\s+show|sha)\b", re.IGNORECASE)
_SHA_LOOKAHEAD_CHARS = 45


def _has_hex_letter(token: str) -> bool:
    return any(c in "abcdefABCDEF" for c in token)


def _sha_matcher(line: str) -> Iterable[MatchTuple]:
    claimed: set[int] = set()

    for m in _BACKTICK_HEX_RE.finditer(line):
        token = m.group(1)
        if _has_hex_letter(token) and m.start() not in claimed:
            claimed.add(m.start())
            yield m.start(), m.end(), m.group(0)

    for km in _SHA_KEYWORD_RE.finditer(line):
        window_start = km.end()
        window = line[window_start : window_start + _SHA_LOOKAHEAD_CHARS]
        tm = _HEX_TOKEN_RE.search(window)
        if tm is None or not _has_hex_letter(tm.group(0)):
            continue
        start = window_start + tm.start()
        end = window_start + tm.end()
        if start in claimed:
            continue
        claimed.add(start)
        yield km.start(), end, line[km.start() : end]


# ---------------------------------------------------------------------------
# Pattern catalog
# ---------------------------------------------------------------------------
PATTERNS: list[Pattern] = [
    # -- session / ticket / worktree bookkeeping codes -----------------------
    Pattern(
        "SESSION_CODE",
        "internal session bookkeeping tag, e.g. S131",
        regex=_rx(r"\bS\d{2,4}\b", ignorecase=False),
    ),
    Pattern(
        "TICKET_CODE",
        "internal ticket code, e.g. T1234",
        regex=_rx(r"\bT\d{4,5}\b", ignorecase=False),
    ),
    Pattern(
        "WORKTREE_CODE",
        "internal worktree code, e.g. WT-FOO",
        regex=_rx(r"\bWT-[A-Z0-9-]+\b", ignorecase=False),
    ),
    # -- ai-swarm process vocabulary ------------------------------------------
    Pattern("SWARM_BRAIN", '"SWARM BRAIN" process name', regex=_rx(r"\bSWARM[_\s]+BRAIN\b")),
    Pattern("DESIGN_COUNCIL", '"design council" process name', regex=_rx(r"\bdesign\s+council\b")),
    Pattern("N_LENS", '"N-lens" council-size placeholder', regex=_rx(r"\bN-lens\b")),
    Pattern(
        "LENSES_COUNT",
        '"<N> lens(es)" council-size reference',
        regex=_rx(r"\b\d+[\s-]?lens(?:es)?\b"),
    ),
    Pattern(
        "ADVERSARIAL_CROSS_EXAM",
        '"adversarial cross-exam" process phrase',
        regex=_rx(r"\badversarial\s+cross-exam\b"),
    ),
    Pattern("AGENT_TEAM", '"agent team" process phrase', regex=_rx(r"\bagent\s+team\b")),
    Pattern(
        "PARALLELIZATION_MAP",
        '"Parallelization Map" process artifact',
        regex=_rx(r"\bParallelization\s+Map\b"),
    ),
    Pattern(
        "ESTIMATED_AGENTS",
        '"Estimated agents" process artifact',
        regex=_rx(r"\bEstimated\s+agents\b"),
    ),
    Pattern("DISSENT_LOG", '"Dissent Log" process artifact', regex=_rx(r"\bDissent\s+Log\b")),
    Pattern(
        "RECORDED_POSTERITY",
        '"recorded for posterity" process phrase',
        regex=_rx(r"\brecorded\s+for\s+posterity\b"),
    ),
    # -- internal milestone / handoff naming ----------------------------------
    Pattern("M58", "internal milestone code M58", regex=_rx(r"\bM58\b")),
    Pattern(
        "BASTION_HANDOFF",
        '"BASTION Handoff" internal doc name',
        regex=_rx(r"\bBASTION\s+Handoff\b"),
    ),
    Pattern(
        "PROD_READINESS_FOLLOWUP",
        '"production-readiness follow-up" internal phrase',
        regex=_rx(r"\bproduction-readiness\s+follow-up\b"),
    ),
    # -- single-operator provenance -------------------------------------------
    Pattern("MY_RTX", '"my RTX" single-operator provenance', regex=_rx(r"\bmy\s+RTX\b")),
    Pattern(
        "HOST_DIED",
        '"the host died" single-operator provenance',
        regex=_rx(r"\bthe\s+host\s+died\b"),
    ),
    Pattern(
        "ON_MY_MACHINE",
        '"on my machine" single-operator provenance',
        regex=_rx(r"\bon\s+my\s+machine\b"),
    ),
    Pattern(
        "UNBATCHED_JURY",
        '"unbatched jury" single-operator provenance',
        regex=_rx(r"\bunbatched\s+jury\b"),
    ),
    # -- meta leak -------------------------------------------------------------
    Pattern(
        "PRIVATE_CODENAME",
        '"private codename" meta-leak phrase',
        regex=_rx(r"\bprivate\s+codename\b"),
    ),
    # -- private estate repo names / cross-repo convention --------------------
    Pattern(
        "ESTATE_REPO",
        "private estate repo name (guildhall/marshalyard/chrysalis/session-ledger)",
        regex=_rx(r"\b(?:guildhall|marshalyard|chrysalis|session-ledger)\b"),
    ),
    Pattern(
        "CROSS_REPO_NOTE",
        'internal cross-repo "_FROM_<SENDER>_..." note filename',
        regex=_rx(r"_FROM_[A-Z][A-Z0-9_]+", ignorecase=False),
    ),
    Pattern(
        "JURY_COUNCIL",
        '"jury council" process phrase',
        regex=_rx(r"\bjury\s+council\b"),
    ),
    # -- bare SHA citation (custom matcher, see above) ------------------------
    Pattern("SHA_CITATION", "bare git SHA cited as a reference", matcher=_sha_matcher),
]

class Hit(NamedTuple):
    path: str
    line: int
    pattern: str
    excerpt: str


def get_tracked_docs() -> list[Path]:
    """Return tracked *.md/*.rst/*.txt paths (relative to REPO_ROOT)."""
    try:
        result = subprocess.run(
            ["git", "ls-files"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"doc-publish-lint: error running `git ls-files`: {exc}", file=sys.stderr)
        sys.exit(2)

    docs: list[Path] = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        p = Path(line)
        if p.suffix.lower() in DOC_SUFFIXES:
            docs.append(p)
    return docs


def _parse_pragmas(lines: list[str]) -> dict[int, set[str]]:
    """Map 1-based line number -> set of pattern names (or {"ALL"}) allowed."""
    pragmas: dict[int, set[str]] = {}
    for idx, line in enumerate(lines, start=1):
        for m in _PRAGMA_RE.finditer(line):
            pragmas.setdefault(idx, set()).add(m.group(1).upper())
    return pragmas


def _excerpt(line: str, max_len: int = 140) -> str:
    s = line.strip()
    if len(s) > max_len:
        s = s[:max_len].rstrip() + "..."
    return s


def scan_text(path_label: str, text: str) -> list[Hit]:
    lines = text.splitlines()
    pragmas = _parse_pragmas(lines)
    hits: list[Hit] = []
    for idx, line in enumerate(lines, start=1):
        allowed = pragmas.get(idx, set()) | pragmas.get(idx - 1, set())
        if "ALL" in allowed:
            continue
        excerpt: Optional[str] = None
        for pattern in PATTERNS:
            if pattern.name in allowed:
                continue
            matched_any = False
            for _start, _end, _matched in pattern.finditer(line):
                matched_any = True
                break
            if matched_any:
                if excerpt is None:
                    excerpt = _excerpt(line)
                hits.append(Hit(path_label, idx, pattern.name, excerpt))
    return hits


def scan_file(path: Path, path_label: str) -> list[Hit]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"doc-publish-lint: warning: could not read {path}: {exc}", file=sys.stderr)
        return []
    return scan_text(path_label, text)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="doc-publish-lint.py",
        description=(
            "Scan tracked docs (or explicit paths) for internal-only content "
            "that must not ship publicly."
        ),
        epilog=(
            "Example: python3 scripts/doc-publish-lint.py\n"
            "         python3 scripts/doc-publish-lint.py docs/architecture.md README.md"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help=(
            "Explicit file paths to scan instead of the default tracked doc "
            "set (default: `git ls-files` filtered to *.md/*.rst/*.txt)."
        ),
    )
    args = parser.parse_args(argv)

    explicit = bool(args.paths)
    if explicit:
        targets: list[tuple[Path, str]] = [(Path(p), p) for p in args.paths]
    else:
        targets = [(REPO_ROOT / p, str(p)) for p in get_tracked_docs()]

    if not targets:
        print("doc-publish-lint: no files to scan.")
        return 0

    all_hits: list[Hit] = []
    scanned = 0
    for path, label in targets:
        if label in ALLOWLIST_FILES or str(path) in ALLOWLIST_FILES:
            continue
        if not explicit and not path.is_file():
            continue
        scanned += 1
        all_hits.extend(scan_file(path, label))

    if not all_hits:
        print(f"doc-publish-lint: clean — {scanned} file(s) scanned, 0 issues.")
        return 0

    for hit in all_hits:
        print(f"{hit.path}:{hit.line}:{hit.pattern}:{hit.excerpt}")

    touched_files = len({hit.path for hit in all_hits})
    print(
        f"\ndoc-publish-lint: {len(all_hits)} issue(s) found across "
        f"{touched_files} file(s) (scanned {scanned})."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
