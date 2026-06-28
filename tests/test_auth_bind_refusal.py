"""ADR-006 slice 3: a non-loopback bind refuses to start without enforced auth.

The pure policy function ``public_bind_auth_error`` returns a fatal message when
binding to a public address without auth.enabled + a credential; ``main()`` turns
that into a ``sys.exit(1)``. Config-dir isolation (autouse conftest fixture) keeps
the on-disk-token check hermetic.
"""

from __future__ import annotations

from bastion.auth import is_public_bind, issue_token, public_bind_auth_error
from bastion.models import AuthConfig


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


def test_public_enabled_with_token_is_allowed():
    issue_token()
    assert public_bind_auth_error(AuthConfig(enabled=True), "0.0.0.0") is None
