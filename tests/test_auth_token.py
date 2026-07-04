"""Tests for ADR-006 slice 1: on-disk auth token issuance.

Covers ``bastion.paths.token_path`` and ``bastion.auth.generate_token`` /
``bastion.auth.issue_token`` — the ``bastion init`` first-run token, written
0600 to ``${XDG_CONFIG_HOME:-~/.config}/bastion/token``.
"""

from __future__ import annotations

import stat

from bastion import auth
from bastion.paths import token_path


def test_token_path_under_xdg_config(tmp_path, monkeypatch):
    monkeypatch.delenv("BASTION_CONFIG_DIR", raising=False)  # test the XDG fallback
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert token_path() == tmp_path / "bastion" / "token"


def test_generate_token_format():
    t = auth.generate_token()
    assert t.startswith("bst_")
    assert len(t) == 47  # 'bst_' + 43-char urlsafe(32 bytes), no padding
    # urlsafe alphabet only after the prefix
    body = t[len("bst_"):]
    assert all(c.isalnum() or c in "-_" for c in body)


def test_issue_token_creates_0600(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path, created = auth.issue_token()
    assert created is True
    assert path == token_path()
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().startswith("bst_")


def test_issue_token_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    p1, c1 = auth.issue_token()
    assert c1 is True
    first = p1.read_text()
    p2, c2 = auth.issue_token()
    assert c2 is False
    assert p2.read_text() == first  # unchanged, not regenerated


def test_issue_token_rotate_replaces(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    p1, _ = auth.issue_token()
    first = p1.read_text()
    p2, c2 = auth.issue_token(rotate=True)
    assert c2 is True
    assert p2.read_text() != first
    assert stat.S_IMODE(p2.stat().st_mode) == 0o600
