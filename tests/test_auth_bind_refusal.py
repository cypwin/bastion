"""ADR-006 slice 3: a non-loopback bind refuses to start without enforced auth.

The pure policy function ``public_bind_auth_error`` returns a fatal message when
binding to a public address without auth.enabled + a credential; ``main()`` turns
that into a ``sys.exit(1)``. Config-dir isolation (autouse conftest fixture) keeps
the on-disk-token check hermetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bastion.auth import is_public_bind, issue_token, public_bind_auth_error
from bastion.config import load_config
from bastion.models import AuthConfig, ServerConfig


def test_loopback_is_not_public():
    assert is_public_bind("127.0.0.1") is False
    assert is_public_bind("localhost") is False
    assert is_public_bind("127.0.5.1") is False


def test_public_binds_detected():
    assert is_public_bind("0.0.0.0") is True
    assert is_public_bind("::") is True
    assert is_public_bind("192.168.1.10") is True


def test_loopback_with_auth_off_is_allowed():
    assert public_bind_auth_error(AuthConfig(enabled=False), "127.0.0.1") is None


def test_public_with_auth_off_is_refused():
    err = public_bind_auth_error(AuthConfig(enabled=False), "0.0.0.0")
    assert err is not None and "Refusing to start" in err


def test_public_enabled_with_api_keys_is_allowed():
    assert public_bind_auth_error(AuthConfig(enabled=True, api_keys=["k"]), "0.0.0.0") is None


def test_public_enabled_without_credential_is_refused():
    # isolated config dir → no token file present
    err = public_bind_auth_error(AuthConfig(enabled=True), "0.0.0.0")
    assert err is not None and "Refusing to start" in err
    # Auth is on already, so the way out is a key, in either of its two forms.
    assert "BASTION_API_KEYS" in err and "bastion init" in err
    assert "auth.enabled" not in err


def test_public_enabled_with_token_is_allowed():
    issue_token()
    assert public_bind_auth_error(AuthConfig(enabled=True), "0.0.0.0") is None


def test_default_server_bind_is_loopback():
    """ADR-006 §2 mandates a loopback default bind. If the no-config default is
    public, the shipped product trips its own §3 startup guard (auth off by
    default), the broker exits 1, and the desktop dashboard renders empty."""
    assert is_public_bind(ServerConfig().host) is False


@pytest.mark.parametrize("cfg_name", ["broker.yaml", "broker.example.yaml"])
def test_shipped_config_starts_without_auth(cfg_name):
    """Regression (2026-06-29): the desktop launcher runs
    ``python -m bastion --config config/broker.yaml``. The shipped config must
    not trigger the ADR-006 §3 non-loopback-bind refusal, or the broker dies on
    startup and the dashboard polls a dead broker — every panel renders empty."""
    repo_root = Path(__file__).resolve().parent.parent
    cfg_path = repo_root / "config" / cfg_name
    if not cfg_path.exists():
        # broker.yaml is a gitignored local copy — absent in CI's fresh checkout.
        # broker.example.yaml is the shipped template and always covers this.
        pytest.skip(f"{cfg_name} not present (gitignored local config)")
    config = load_config(cfg_path)
    assert public_bind_auth_error(config.auth, config.server.host) is None
