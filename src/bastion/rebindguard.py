"""Host/Origin guard against DNS rebinding (ADR-006 hardening).

DNS rebinding: a malicious page resolves an attacker-controlled name to
127.0.0.1, so the victim's browser fires requests at the loopback-bound
broker with a foreign ``Host`` (and ``Origin``) header — riding ADR-006's
loopback auth exemption. Kernel loopback routing is NOT a security boundary
against in-browser attackers; this middleware is. CVE-2024-28224 shipped
this exact off-by-default gap in Ollama.

Two checks:

* **Host allowlist** — loopback names + the bind host + the ``public_url``
  host + ``server.trusted_hosts``. Enforced whenever the broker binds
  loopback (the auth-exempt surface), or on any bind once ``trusted_hosts``
  is configured. Mismatch → 400 before routing. Wide-open public binds with
  no ``trusted_hosts`` skip this check: auth is already enforced there
  (ADR-006 §3) and clients may legitimately use arbitrary names.
* **Origin validation** — on ``/broker`` and ``/a2a``: a request carrying
  an ``Origin`` whose host is not allowlisted is a cross-origin browser
  request from a foreign page → 403. Non-browser clients (curl, httpx,
  the dashboard) never send ``Origin`` and are unaffected. The proxy
  surface (``/api/*``) is exempt so browser-based Ollama frontends keep
  working; it grants no admin capability.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from bastion.auth import is_public_bind
from bastion.models import ServerConfig

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

# Starlette's TestClient pseudo-host: a bare, undotted label that cannot be
# a public FQDN; allowing it keeps in-process test transports working.
_TEST_HOSTS = {"testserver"}

ORIGIN_GUARDED_PREFIXES = ("/broker", "/a2a")


def _hostname(value: str) -> str | None:
    """Extract the bare lowercase hostname from a Host header or Origin URL."""
    if not value:
        return None
    if "://" in value:
        value = urlsplit(value).netloc
        if not value:
            return None
    if value.startswith("["):  # bracketed IPv6, optionally with port
        return value[1:].partition("]")[0].lower() or None
    if value.count(":") > 1:  # bare IPv6 literal (unbracketed → no port)
        return value.lower()
    host = value.rsplit(":", 1)[0] if ":" in value else value
    return host.lower() or None


class RebindGuardMiddleware(BaseHTTPMiddleware):
    """Reject rebound-hostname and foreign-Origin requests before routing."""

    def __init__(self, app, config: ServerConfig) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        allowed = set(LOOPBACK_HOSTS) | _TEST_HOSTS
        allowed.update(h.lower() for h in config.trusted_hosts)
        if config.host:
            allowed.add(config.host.lower())
        if config.public_url:
            public_host = _hostname(config.public_url)
            if public_host:
                allowed.add(public_host)
        self._allowed = allowed
        self._enforce_host = (
            not is_public_bind(config.host) or bool(config.trusted_hosts)
        )

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        if self._enforce_host:
            host = _hostname(request.headers.get("host", ""))
            if host is None or host not in self._allowed:
                return JSONResponse(
                    {
                        "error": (
                            f"Host {host!r} is not an allowed hostname for this "
                            "broker (DNS-rebinding guard). If this client is "
                            "legitimate, add the name to server.trusted_hosts."
                        )
                    },
                    status_code=400,
                )
        origin = request.headers.get("origin")
        if origin and request.url.path.startswith(ORIGIN_GUARDED_PREFIXES):
            origin_host = _hostname(origin)
            if origin_host is None or origin_host not in self._allowed:
                return JSONResponse(
                    {
                        "error": (
                            f"Cross-origin request from {origin!r} rejected "
                            "(DNS-rebinding/CSRF guard on admin surfaces)."
                        )
                    },
                    status_code=403,
                )
        return await call_next(request)
