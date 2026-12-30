"""Tests for the DNS-rebinding guard (ADR-006 hardening, backlog B2).

DNS rebinding: a malicious page resolves an attacker-controlled name to
127.0.0.1, so the victim's browser fires requests at the loopback-bound
broker carrying a foreign ``Host`` (and ``Origin``) header — riding the
ADR-006 loopback auth exemption. Kernel loopback routing is NOT a security
boundary against in-browser attackers; this guard is (CVE-2024-28224 was
this exact gap in Ollama).

Contract:

* Host allowlist (loopback names + bind host + public_url host +
  ``server.trusted_hosts``) — enforced on loopback binds (the auth-exempt
  surface) and on any bind once ``trusted_hosts`` is configured. 400 on
  mismatch. ``conftest`` lets in ``testserver``, the TestClient's own Host.
* Origin validation on ``/broker`` + ``/a2a``: a present Origin whose host
  is not allowlisted is a foreign browser page → 403, before routing.
* Wide-open public binds (no trusted_hosts) skip the Host check, as clients may
  use arbitrary names. There a rebound name needs the key, although it calls from
  loopback: see ``test_web_pages``, which also has the rules for ``/api``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from bastion.models import BrokerConfig
from bastion.rebindguard import ORIGIN_GUARDED_PREFIXES, _hostname
from bastion.server import create_admin_app, create_app, create_proxy_app


def _client(
    bind_host: str = "127.0.0.1",
    trusted_hosts: list[str] | None = None,
    public_url: str | None = None,
    factory=create_app,
) -> TestClient:
    config = BrokerConfig()
    config.server.host = bind_host
    config.server.trusted_hosts = trusted_hosts or []
    config.server.public_url = public_url
    return TestClient(factory(config))


# ---------------------------------------------------------------------------
# Host allowlist
# ---------------------------------------------------------------------------


class TestHostAllowlist:
    def test_loopback_bind_rejects_foreign_host(self) -> None:
        client = _client()
        resp = client.get("/broker/livez", headers={"Host": "evil.example"})
        assert resp.status_code == 400
        assert "trusted_hosts" in resp.json()["error"]

    def test_loopback_bind_allows_loopback_names(self) -> None:
        client = _client()
        for host in ("localhost", "127.0.0.1", "localhost:11434", "127.0.0.1:11434"):
            resp = client.get("/broker/livez", headers={"Host": host})
            assert resp.status_code == 200, f"Host {host!r} should be allowed"

    def test_trusted_hosts_extends_allowlist(self) -> None:
        client = _client(trusted_hosts=["bastion.lan"])
        resp = client.get("/broker/livez", headers={"Host": "bastion.lan"})
        assert resp.status_code == 200

    def test_public_url_host_allowed(self) -> None:
        client = _client(public_url="https://bastion.example.com:8443/base")
        resp = client.get("/broker/livez", headers={"Host": "bastion.example.com"})
        assert resp.status_code == 200

    def test_public_bind_without_trusted_hosts_skips_host_check(self) -> None:
        client = _client(bind_host="0.0.0.0")
        resp = client.get("/broker/livez", headers={"Host": "whatever.lan"})
        assert resp.status_code == 200

    def test_public_bind_with_trusted_hosts_enforces(self) -> None:
        client = _client(bind_host="0.0.0.0", trusted_hosts=["myhost.lan"])
        ok = client.get("/broker/livez", headers={"Host": "myhost.lan"})
        bad = client.get("/broker/livez", headers={"Host": "other.lan"})
        assert ok.status_code == 200
        assert bad.status_code == 400

    def test_admin_app_guarded(self) -> None:
        client = _client(factory=create_admin_app)
        resp = client.get("/broker/livez", headers={"Host": "evil.example"})
        assert resp.status_code == 400

    def test_proxy_app_guarded(self) -> None:
        client = _client(factory=create_proxy_app)
        resp = client.get("/", headers={"Host": "evil.example"})
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Origin validation (/broker, /a2a)
# ---------------------------------------------------------------------------


class TestOriginValidation:
    def test_foreign_origin_rejected_on_broker_paths(self) -> None:
        client = _client()
        resp = client.post(
            "/broker/drain", headers={"Origin": "http://evil.example"}
        )
        assert resp.status_code == 403

    def test_foreign_origin_rejected_on_a2a_paths(self) -> None:
        client = _client()
        resp = client.post(
            "/a2a/tasks", headers={"Origin": "https://evil.example:8443"}
        )
        assert resp.status_code == 403

    def test_local_origin_passes_through(self) -> None:
        client = _client()
        resp = client.post(
            "/broker/drain", headers={"Origin": "http://localhost:8080"}
        )
        assert resp.status_code != 403  # 503 without scheduler — but not blocked

    def test_no_origin_header_untouched(self) -> None:
        client = _client()
        assert client.get("/broker/livez").status_code == 200

    def test_proxy_paths_are_not_under_the_rule_for_the_controls(self) -> None:
        """They have a rule of their own, which lets Ollama's front ends in."""
        assert not any(p.startswith("/api") for p in ORIGIN_GUARDED_PREFIXES)
        assert "/broker" in ORIGIN_GUARDED_PREFIXES
        assert "/a2a" in ORIGIN_GUARDED_PREFIXES


# ---------------------------------------------------------------------------
# Hostname extraction helper
# ---------------------------------------------------------------------------


class TestHostnameParsing:
    def test_bare_host(self) -> None:
        assert _hostname("localhost") == "localhost"

    def test_host_with_port(self) -> None:
        assert _hostname("bastion.lan:11434") == "bastion.lan"

    def test_origin_url(self) -> None:
        assert _hostname("https://Bastion.Example.com:8443") == "bastion.example.com"

    def test_bracketed_ipv6(self) -> None:
        assert _hostname("[::1]:11434") == "::1"

    def test_bare_ipv6(self) -> None:
        assert _hostname("::1") == "::1"

    def test_empty(self) -> None:
        assert _hostname("") is None


# ---------------------------------------------------------------------------
# A Host header is a name and a port, nothing else
# ---------------------------------------------------------------------------

_SHIFTING_HOSTS = [
    "127.0.0.1:11434/api/delete#",
    "127.0.0.1/api/delete",
    "127.0.0.1#",
    "127.0.0.1?x=1",
    "localhost:11434@evil.example",
    "evil.example@localhost",
    "localhost\\evil",
    "local host",
    "[::1]evil.example",
    "[::1]:11434/broker/drain",
    "[::1",
    "[localhost]",
    "[127.0.0.1]",
    "[::1%/broker/drain]",
    "::1%[x",
    "::1%x]",
    "localhost:evil.example",
    "localhost:abc",
    "localhost:123456",
]


class TestMalformedHost:
    """Older Starlette glues the Host header in front of the path to build ``request.url``.

    So a Host that carries ``/`` or ``#`` moves ``request.url.path`` away from the
    path the route was matched on, and a rule keyed on it could be sidestepped.
    """

    @pytest.mark.parametrize("bind", ["127.0.0.1", "0.0.0.0"])
    @pytest.mark.parametrize("host", _SHIFTING_HOSTS)
    def test_host_with_anything_but_a_name_and_port_is_400(self, host: str, bind: str) -> None:
        client = _client(bind_host=bind)
        resp = client.get("/broker/livez", headers={"Host": host})
        assert resp.status_code == 400, f"Host {host!r} was accepted"

    @pytest.mark.parametrize("bind", ["127.0.0.1", "0.0.0.0"])
    @pytest.mark.parametrize(
        "host", ["localhost", "LOCALHOST:11434", "127.0.0.1:11434", "[::1]:11434", "[::1]", "::1"],
    )
    def test_control_ordinary_hosts_pass(self, host: str, bind: str) -> None:
        client = _client(bind_host=bind)
        assert client.get("/broker/livez", headers={"Host": host}).status_code == 200

    def test_the_path_a_rule_reads_is_the_path_that_was_matched(self) -> None:
        """The reason for the refusal, shown on a Starlette that still has the fault."""
        scope = {
            "type": "http", "method": "GET", "scheme": "http", "path": "/broker/livez",
            "raw_path": b"/broker/livez", "query_string": b"", "root_path": "",
            "headers": [(b"host", b"127.0.0.1:11434/api/delete#")],
            "server": ("127.0.0.1", 11434), "client": ("127.0.0.1", 1),
        }
        read = Request(scope).url.path
        if read == scope["path"]:
            pytest.skip("this Starlette leaves out a Host it can't parse")
        assert read.startswith("/api/delete")
