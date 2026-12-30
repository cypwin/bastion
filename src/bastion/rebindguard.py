"""Host/Origin guard against web pages and DNS rebinding (ADR-006 hardening).

DNS rebinding: a malicious page resolves an attacker-controlled name to
127.0.0.1, so the victim's browser fires requests at the loopback-bound
broker with a foreign ``Host`` (and ``Origin``) header — riding ADR-006's
loopback auth exemption. Kernel loopback routing is NOT a security boundary
against in-browser attackers; this middleware is. CVE-2024-28224 shipped
this exact off-by-default gap in Ollama.

The checks:

* **Host form** — a Host header is a name or address and an optional port.
  Starlette puts the header in front of the path to build ``request.url``, so
  one that carries ``/`` or ``#`` moves ``request.url.path`` away from the path
  the route was matched on. Anything but a name and a port → 400, on any bind.
* **Host allowlist** — loopback names + the bind host + the ``public_url``
  host + ``server.trusted_hosts``. Enforced whenever the broker binds
  loopback (the auth-exempt surface), or on any bind once ``trusted_hosts``
  is configured. Mismatch → 400 before routing. Wide-open public binds with
  no ``trusted_hosts`` skip this check, because clients on the network may call
  the broker by any name. A rebound page calls from this machine, though, where
  no key is asked. So there :func:`names_this_machine` decides who gets in
  without one, and any other name needs the key.
* **Origin on the controls** — ``/broker`` and ``/a2a`` answer a page only
  when the host of its ``Origin`` is on that allowlist; any other → 403.
* **Origin on Ollama's routes** — ``/api``, ``/v1`` and ``/`` answer the pages
  Ollama lets in by default, plus ``server.allowed_origins``; any other → 403.
  Ollama would refuse them too, but only after the broker has queued the
  request and unloaded a model for it. The answer carries the CORS headers a
  browser wants, and a preflight is answered here, before the key check: a
  browser sends no key with it.
* **No Origin, but a browser says another page asked** — a picture, a frame or
  a link is a GET without an ``Origin``; ``Sec-Fetch-Site`` gives it away → 403.
  A desktop app that runs a browser with its web security off sends no
  ``Origin`` either. Ollama lets it in, and so does the broker:
  :func:`_from_another_page` tells the two apart.

Programs that are no browser (curl, the ollama command, the Python libraries,
the dashboard) send neither header and are not affected.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from bastion.auth import is_public_bind
from bastion.models import ServerConfig

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

ORIGIN_GUARDED_PREFIXES = ("/broker", "/a2a")

# The pages Ollama lets in when OLLAMA_ORIGINS is not set.
OLLAMA_ORIGINS = (
    *(
        f"{scheme}://{host}{port}"
        for scheme in ("http", "https")
        for host in ("localhost", "127.0.0.1", "0.0.0.0")
        for port in ("", ":*")
    ),
    "app://*", "file://*", "tauri://*", "vscode-webview://*", "vscode-file://*",
)

# How long a browser may remember a preflight answer, as Ollama has it.
_PREFLIGHT_SECONDS = 43200

# Refused pages named in the log, once each. The names come from outside, so there
# is an end to them.
_MAX_NAMED_PAGES = 50

# Characters that end or split a URL's host part. None belongs in a Host header.
_NOT_IN_A_HOST = re.compile(r"[\s\x00-\x1f\x7f/\\?#@]")
_BRACKETED = re.compile(r"\[([^\[\]]+)\](?::[0-9]{0,5})?")
_NAME_AND_PORT = re.compile(r"[^:\[\]]+(?::[0-9]{0,5})?")


def _is_ipv6(text: str) -> bool:
    if "[" in text or "]" in text:  # allowed in a scope name, and it splits a URL
        return False
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def _well_formed_host(value: str) -> bool:
    """True when a Host header is only a name or address and an optional port."""
    if _NOT_IN_A_HOST.search(value):
        return False
    bracketed = _BRACKETED.fullmatch(value)
    if bracketed is not None:
        return _is_ipv6(bracketed[1])
    return _NAME_AND_PORT.fullmatch(value) is not None or _is_ipv6(value)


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


def _broker_names(config: ServerConfig) -> set[str]:
    """The names the config gives this broker, and the loopback ones."""
    names = set(LOOPBACK_HOSTS)
    names.update(h.lower() for h in config.trusted_hosts)
    if config.host:
        names.add(config.host.lower())
    if config.public_url:
        public_host = _hostname(config.public_url)
        if public_host:
            names.add(public_host)
    return names


def names_this_machine(config: ServerConfig) -> Callable[[Request], bool]:
    """Say whether a request calls this machine by a name of its own.

    A rebound page calls from this machine as well, but its Host header is the
    page's name, and a page can't choose that header. An address is always fine:
    it is a name that is made to point elsewhere, not an address.
    """
    names = _broker_names(config) | {socket.gethostname().lower()}

    def check(request: Request) -> bool:
        host = _hostname(request.headers.get("host", ""))
        if host is None or host in names:  # every browser sends a Host
            return True
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return True

    return check


def _origin_rule(patterns: Iterable[str]) -> re.Pattern[str]:
    """One pattern for all; ``*`` stands for any part of an origin, alone for all of it."""
    return re.compile("|".join(
        ".*" if pattern == "*" else re.escape(pattern).replace(r"\*", "[^/]*")
        for pattern in patterns
    ), re.IGNORECASE)


def _from_another_page(request: Request) -> bool:
    """True when a request without an ``Origin`` says that some other page asked for it.

    In cors mode a browser always names the page that asks. Only an app with web
    security off does not, and a page can't choose these headers.
    """
    if request.headers.get("sec-fetch-mode") == "cors":
        return False
    return request.headers.get("sec-fetch-site", "none") not in ("none", "same-origin")


def _is_ollama_path(path: str) -> bool:
    return path == "/" or path.startswith(("/api/", "/v1/"))


def _preflight(request: Request) -> Response:
    """What a browser asks before it sends a page's request."""
    headers = {
        "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,HEAD,OPTIONS",
        "Access-Control-Max-Age": str(_PREFLIGHT_SECONDS),
    }
    # The page is let in, so it may send what it likes: a list would leave out the
    # next header some client library adds.
    wanted = request.headers.get("access-control-request-headers")
    if wanted:
        headers["Access-Control-Allow-Headers"] = wanted
    return Response(status_code=204, headers=headers)


class RebindGuardMiddleware(BaseHTTPMiddleware):
    """Reject rebound-hostname and foreign-page requests before routing."""

    def __init__(self, app, config: ServerConfig) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self._allowed = _broker_names(config)
        self._origins = _origin_rule((*OLLAMA_ORIGINS, *config.allowed_origins))
        self._named_pages: set[str] = set()
        self._enforce_host = (
            not is_public_bind(config.host) or bool(config.trusted_hosts)
        )

    def _may_use_ollama(self, origin: str) -> bool:
        return self._origins.fullmatch(origin) is not None or _hostname(origin) in self._allowed

    def _refuse_page(self, origin: str) -> Response:
        if origin == "null":  # no name, so there is nothing to put in the config
            advice = (
                "It was opened from a file, or sits in a sandboxed frame. If it is one of "
                "yours, open it from an http://localhost address instead"
            )
        else:
            advice = "If it is one of yours, add it to server.allowed_origins"
        if origin not in self._named_pages and len(self._named_pages) < _MAX_NAMED_PAGES:
            self._named_pages.add(origin)
            logger.warning(
                "Refused a request from the web page or browser app %r (said once). %s",
                origin, advice,
            )
        return JSONResponse(
            {"error": f"Request from the web page {origin!r} refused. {advice}."},
            status_code=403,
        )

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        host_header = request.headers.get("host", "")
        if host_header and not _well_formed_host(host_header):
            return JSONResponse(
                {
                    "error": (
                        f"Host header {host_header!r} is malformed: it may hold a name "
                        "or address and a port, nothing else."
                    )
                },
                status_code=400,
            )
        if self._enforce_host:
            host = _hostname(host_header)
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
        path = request.url.path
        if not origin and path != "/" and _from_another_page(request):
            return JSONResponse(
                {
                    "error": (
                        "Request from another web page refused. To open this address "
                        "yourself, type it into the address bar."
                    )
                },
                status_code=403,
            )
        if origin and path.startswith(ORIGIN_GUARDED_PREFIXES):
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
        if not origin or not _is_ollama_path(path):
            return await call_next(request)
        if not self._may_use_ollama(origin):
            return self._refuse_page(origin)
        preflight = request.method == "OPTIONS"
        response = _preflight(request) if preflight else await call_next(request)
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers.add_vary_header("Origin")
        return response
