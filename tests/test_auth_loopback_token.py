"""Tests for ADR-006 slice 2: loopback exemption + on-disk bearer-token acceptance.

The admin auth dependency (a) exempts loopback requests unless
``require_auth_loopback`` is set, and (b) accepts the token written by
``bastion init`` (``token_path()``) alongside configured ``api_keys`` via a
constant-time compare. Existing ``api_keys`` behaviour is preserved.

Config-dir isolation comes from the autouse ``_isolate_bastion_config_dir``
fixture in conftest, so ``issue_token()`` writes into a per-test tmp dir.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from bastion.auth import issue_token, make_admin_key_dependency
from bastion.models import AuthConfig
from bastion.paths import token_path

LOOPBACK = "127.0.0.1"
REMOTE = "203.0.113.7"  # TEST-NET-3, guaranteed non-loopback


def _app(auth_config: AuthConfig, *, client_host: str) -> TestClient:
    app = FastAPI()
    verify_admin = make_admin_key_dependency(auth_config)
    router = APIRouter(prefix="/broker", dependencies=[Depends(verify_admin)])

    @router.get("/status")
    async def broker_status() -> dict:
        return {"status": "ok"}

    app.include_router(router)
    return TestClient(app, client=(client_host, 12345))


def test_disabled_passes_through() -> None:
    client = _app(AuthConfig(enabled=False), client_host=REMOTE)
    assert client.get("/broker/status").status_code == 200


def test_loopback_exempt_when_enabled() -> None:
    issue_token()  # a token exists, but loopback is exempt by default
    client = _app(AuthConfig(enabled=True), client_host=LOOPBACK)
    assert client.get("/broker/status").status_code == 200


def test_loopback_requires_token_when_configured() -> None:
    issue_token()
    client = _app(
        AuthConfig(enabled=True, require_auth_loopback=True), client_host=LOOPBACK
    )
    assert client.get("/broker/status").status_code == 401


def test_disk_token_accepted_non_loopback() -> None:
    issue_token()
    token = token_path().read_text(encoding="ascii").strip()
    client = _app(AuthConfig(enabled=True), client_host=REMOTE)
    assert client.get("/broker/status").status_code == 401  # no credentials
    ok = client.get("/broker/status", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200


def test_disk_token_rejected_when_wrong() -> None:
    issue_token()
    client = _app(AuthConfig(enabled=True), client_host=REMOTE)
    bad = client.get("/broker/status", headers={"Authorization": "Bearer bst_wrong"})
    assert bad.status_code == 401


def test_api_keys_still_work() -> None:
    # No issue_token() → the isolated config dir has no token file.
    client = _app(AuthConfig(enabled=True, api_keys=["secret-1"]), client_host=REMOTE)
    good = client.get("/broker/status", headers={"Authorization": "Bearer secret-1"})
    assert good.status_code == 200
    bad = client.get("/broker/status", headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401
