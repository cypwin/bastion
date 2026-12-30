"""SRV2: /broker/status brake snapshot + POST /broker/swap-brake admin override.

Both app factories (create_app, create_admin_app) must expose the swap-brake
snapshot on /broker/status and accept the auto-expiring admin override on
POST /broker/swap-brake. These run the real lifespan so a genuine Scheduler
(hence a real SwapBrake) is wired into the module globals.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager, nullcontext

import pytest
from fastapi.testclient import TestClient

import bastion.audit as audit
import bastion.server as srv
from bastion.models import BrokerConfig
from bastion.server import create_admin_app, create_app

_BRAKE_STATUS_KEYS = (
    "brake_state",
    "brake_reason",
    "cooloff_remaining_s",
    "windowed_rate_per_min",
    "backoff_level",
    "pinned_models",
    "pinned_vram_gb",
    "hardware_gate_blind",
    # F-5 — force-release visibility (was dropped by _embed_brake_snapshot).
    "force_release_active",
    "force_release_remaining_s",
    # Both leave brake_state at "closed", so the state alone would say that all is well.
    "force_engage_active",
    "brake_enabled",
    # What the state leaves out: whether a load would be held now, and which models are refused.
    "brake_holding",
    "brake_hold_reason",
    "brake_hold_remaining_s",
    "brake_latched_models",
)


@contextmanager
def _client(factory, client_addr: tuple[str, int] = ("127.0.0.1", 50000), config=None):
    # Default to a loopback peer: force-release is loopback-gated when auth is
    # not enforced (NH-5), and these tests run with the default (auth-off) config.
    config = config if config is not None else BrokerConfig()
    config.ollama.port = 9  # nothing answers there; this machine may run an Ollama
    app = factory(config)
    # The admin app starts nothing itself: in two-port mode the proxy app does.
    # Without it these tests lived off the scheduler an earlier test had left.
    broker = TestClient(create_app(config)) if factory is create_admin_app else nullcontext()
    with tempfile.TemporaryDirectory() as tmpdir:
        audit_path = os.path.join(tmpdir, "bastion-audit.jsonl")
        from unittest.mock import patch

        with (
            patch("bastion.paths.audit_log_path", return_value=audit_path),
            broker,
            TestClient(app, client=client_addr) as client,
        ):
            yield client


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_status_exposes_brake_snapshot(factory):
    with _client(factory) as client:
        resp = client.get("/broker/status")

    assert resp.status_code == 200
    data = resp.json()
    for key in _BRAKE_STATUS_KEYS:
        assert key in data, f"missing brake snapshot key '{key}'"
    # A freshly-started broker has a CLOSED brake.
    assert data["brake_state"] == "closed"
    assert isinstance(data["backoff_level"], int)
    assert isinstance(data["pinned_models"], list)
    assert data["cooloff_remaining_s"] == 0.0
    assert isinstance(data["hardware_gate_blind"], bool)
    assert (data["force_engage_active"], data["brake_enabled"]) == (False, True)
    # A broker that has just started counts as one that has just loaded a model.
    assert (data["brake_holding"], data["brake_hold_reason"]) == (True, "min-spacing")
    assert data["brake_latched_models"] == []


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_status_tells_a_brake_held_by_hand_from_a_free_one(factory):
    with _client(factory) as client:
        client.post("/broker/swap-brake", json={"release": False, "ttl_s": 30.0})
        data = client.get("/broker/status").json()
    assert (data["brake_state"], data["force_engage_active"]) == ("closed", True)
    assert (data["brake_holding"], data["brake_hold_reason"]) == (True, "force-engaged")
    assert 0 < data["brake_hold_remaining_s"] <= 30.0


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_status_sends_the_power_limit_beside_the_heat_limit(factory):
    config = BrokerConfig()
    config.gpu.max_power_watts, config.gpu.max_temperature_c = 451.0, 81
    with _client(factory, config=config) as client:
        data = client.get("/broker/status").json()
    assert (data["max_power_watts"], data["max_temperature_c"]) == (451.0, 81)


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_swap_brake_force_engage_and_auto_expire(factory):
    with _client(factory) as client:
        brake = srv._scheduler.swap_brake  # real SwapBrake from lifespan
        # Drive the brake on a controllable clock well past its init epoch so
        # min-spacing/tokens are satisfied when the override is NOT active.
        base = brake._clock()
        t = {"now": base + 100_000.0}
        brake._clock = lambda: t["now"]

        resp = client.post("/broker/swap-brake", json={"release": False, "ttl_s": 50.0})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "force_engage"
        assert body["ttl_s"] == 50.0
        assert "snapshot" in body

        # Engaged now: the gate stalls with the force-engaged reason.
        decision = brake.peek("any-model")
        assert decision.action == "stall"
        assert decision.reason == "force-engaged"

        # Auto-expiry: advance the clock past ttl_s — the override lifts itself.
        t["now"] += 100.0
        assert brake.peek("any-model").reason != "force-engaged"


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_swap_brake_force_release_maps_to_force(factory):
    with _client(factory) as client:
        brake = srv._scheduler.swap_brake
        base = brake._clock()
        t = {"now": base + 100_000.0}
        brake._clock = lambda: t["now"]

        resp = client.post("/broker/swap-brake", json={"release": True, "ttl_s": 30.0})
        assert resp.status_code == 200
        assert resp.json()["status"] == "force_release"

        # Force-release is active: acquire proceeds with the force-released reason.
        decision = brake.acquire("any-model")
        assert decision.action == "proceed"
        assert decision.reason == "force-released"


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_swap_brake_emits_audit_event(factory):
    with _client(factory) as client:
        resp = client.post("/broker/swap-brake", json={"release": False, "ttl_s": 10.0})
        assert resp.status_code == 200
        events = audit.recent_events(50)
    assert any(e.get("event") == "swap_brake_override" for e in events)


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_swap_brake_rejects_negative_ttl(factory):
    with _client(factory) as client:
        resp = client.post("/broker/swap-brake", json={"release": False, "ttl_s": -1.0})
    assert resp.status_code == 400


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_force_release_from_remote_refused_when_auth_disabled(factory):
    """NH-5 — force-RELEASE disarms the crash backstop. On the unauthenticated-by-
    default admin surface (ADR-006), a force-release from a NON-loopback peer must be
    refused (403). Force-engage (holds the brake — fails safe) is NOT gated."""
    with _client(factory, client_addr=("10.0.0.5", 1234)) as client:
        release = client.post("/broker/swap-brake", json={"release": True, "ttl_s": 30.0})
        engage = client.post("/broker/swap-brake", json={"release": False, "ttl_s": 30.0})

    assert release.status_code == 403
    assert release.json()["reason_code"] == "force_release_forbidden"
    # Force-engage from the same remote peer is allowed (it only tightens safety).
    assert engage.status_code == 200


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_force_release_from_loopback_allowed_when_auth_disabled(factory):
    with _client(factory, client_addr=("127.0.0.1", 9999)) as client:
        resp = client.post("/broker/swap-brake", json={"release": True, "ttl_s": 30.0})
    assert resp.status_code == 200
    assert resp.json()["status"] == "force_release"


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_force_release_loopback_gate_applies_when_auth_enabled_but_no_keys(factory):
    """NH-5 hardening — auth.enabled=True with EMPTY api_keys must not leave the brake
    open to a remote peer. The key check refuses it first now, because there is no key it
    could have. The loopback gate behind it still stands for a broker with auth off."""
    from bastion.models import AuthConfig
    cfg = BrokerConfig(auth=AuthConfig(enabled=True, api_keys=[]))
    with _client(factory, client_addr=("10.0.0.5", 1234), config=cfg) as client:
        resp = client.post("/broker/swap-brake", json={"release": True, "ttl_s": 30.0})
    assert resp.status_code == 401
    assert "bastion init" in resp.json()["detail"]


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_force_release_clamps_excessive_ttl_and_audits(factory):
    """F-5 — an absurd force-release ttl_s must be CLAMPED to the configured max
    (not honoured for ~31000 years) AND emit a loud audit so the clamp is visible."""
    with _client(factory) as client:
        cap = srv._config.scheduler.swap_brake.force_release_max_ttl_seconds
        resp = client.post("/broker/swap-brake", json={"release": True, "ttl_s": 1e12})
        assert resp.status_code == 200
        body = resp.json()
        # The effective ttl is the clamp, never the absurd request.
        assert body["ttl_s"] <= cap
        # Status surfaces the active override + its (clamped) remaining window.
        status = client.get("/broker/status").json()
        assert status["force_release_active"] is True
        assert status["force_release_remaining_s"] <= cap
        events = audit.recent_events(50)
    assert any(e.get("event") == "swap_brake_override_clamped" for e in events)


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_force_release_within_cap_is_not_clamped(factory):
    from unittest.mock import patch
    with _client(factory) as client:
        cap = srv._config.scheduler.swap_brake.force_release_max_ttl_seconds
        # Request-scoped audit capture (the global ring buffer leaks across tests).
        with patch("bastion.audit.emit") as emit:
            resp = client.post("/broker/swap-brake", json={"release": True, "ttl_s": cap - 1.0})
        assert resp.status_code == 200
        assert resp.json()["ttl_s"] == cap - 1.0
    emitted = [c.args[0] for c in emit.call_args_list if c.args]
    assert "swap_brake_override_clamped" not in emitted  # within cap → no clamp
    assert "swap_brake_override" in emitted               # normal override still audited


def test_force_release_remote_allowed_with_disk_token_auth() -> None:
    """NH-5 + ADR-006: a token-only setup (auth.enabled, no api_keys, disk
    token issued) IS enforced auth — a remote force-release presenting the
    valid bearer token must be accepted, not 403'd as an unauthenticated
    surface. Pre-fix, auth_enforced keyed on api_keys alone."""
    from bastion.auth import issue_token
    from bastion.models import AuthConfig
    from bastion.paths import token_path

    issue_token()
    token = token_path().read_text(encoding="ascii").strip()
    config = BrokerConfig()
    config.auth = AuthConfig(enabled=True)

    with _client(
        create_app, client_addr=("203.0.113.7", 50000), config=config
    ) as client:
        resp = client.post(
            "/broker/swap-brake",
            json={"release": True, "ttl_s": 5.0},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "force_release"


@pytest.mark.parametrize("factory", [create_app, create_admin_app])
def test_failed_swaps_are_on_the_status_page_and_in_the_snapshot(factory):
    with _client(factory) as client:
        srv._scheduler._failed_swaps = 3
        assert client.get("/broker/status").json()["failed_model_swaps"] == 3
        assert client.portal.call(srv._collect_broker_status_lite).failed_model_swaps == 3
