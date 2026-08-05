"""ADR-006 slice 4: per-IP lockout after consecutive auth failures.

After ``threshold`` consecutive invalid tokens from one IP, the admin dependency
locks that IP out for ``window_seconds`` (HTTP 429), regardless of credential.
A successful auth resets the counter. Disabling lockout restores plain 401s.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

import bastion.auth as auth_mod
from bastion.auth import make_admin_key_dependency
from bastion.models import AuthConfig, LockoutConfig

REMOTE = "203.0.113.9"
BAD = {"Authorization": "Bearer bad"}
GOOD = {"Authorization": "Bearer good"}


def _app(auth_config: AuthConfig) -> TestClient:
    app = FastAPI()
    verify_admin = make_admin_key_dependency(auth_config)
    router = APIRouter(prefix="/broker", dependencies=[Depends(verify_admin)])

    @router.get("/status")
    async def broker_status() -> dict:
        return {"status": "ok"}

    app.include_router(router)
    return TestClient(app, client=(REMOTE, 5555))


def _cfg(**kw) -> AuthConfig:
    return AuthConfig(enabled=True, api_keys=["good"], **kw)


def test_locks_after_threshold():
    client = _app(_cfg())
    for _ in range(5):
        assert client.get("/broker/status", headers=BAD).status_code == 401
    # 6th request is locked out — even a valid credential is refused.
    assert client.get("/broker/status", headers=GOOD).status_code == 429


def test_lockout_disabled_never_429():
    client = _app(_cfg(lockout=LockoutConfig(enabled=False)))
    for _ in range(7):
        assert client.get("/broker/status", headers=BAD).status_code == 401


def test_success_resets_counter():
    client = _app(_cfg())
    for _ in range(4):
        assert client.get("/broker/status", headers=BAD).status_code == 401
    assert client.get("/broker/status", headers=GOOD).status_code == 200  # resets
    for _ in range(4):  # 4 more must NOT lock (counter was reset)
        assert client.get("/broker/status", headers=BAD).status_code == 401


def test_lockout_expires(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(auth_mod, "_monotonic", lambda: clock["t"])
    client = _app(_cfg(lockout=LockoutConfig(enabled=True, threshold=3, window_seconds=30.0)))
    for _ in range(3):
        assert client.get("/broker/status", headers=BAD).status_code == 401
    assert client.get("/broker/status", headers=GOOD).status_code == 429  # locked
    clock["t"] += 31.0  # advance past the lockout window
    assert client.get("/broker/status", headers=GOOD).status_code == 200  # unlocked
