"""Token gate on Ollama's model-management paths and on BASTION's safety controls.

Ollama has no authentication, and every process on the host can reach the
proxy. Without this gate, any local process (a coding agent included) can
delete, pull, push, copy or replace a model with one call. The admin auth
trusts loopback callers, and loopback is exactly where such a process sits,
so this gate checks every caller, loopback included.

The broker never holds the token. It holds the token's SHA-256, read from
the ``BASTION_MANAGEMENT_TOKEN_SHA256`` environment variable when that is set
(it wins), else from ``auth.management_token_sha256``. Set the variable where
the processes you want to keep out cannot write it, such as a root-owned
systemd drop-in, and keep the plain token where they cannot read it. A client
sends the plain token in the ``X-Bastion-Management-Token`` header.

The same token guards the four safety controls in :data:`CONTROL_PATHS`:
restart, swap-brake override, drain and resume. Each one can switch off a
protection (release the brake, lift a watchdog drain) or stop the broker, so
they get the same treatment as deleting a model. Preload, unload and every
read-only route stay open.

The gate has three states:

* ``off``: no hash is configured. Management and the safety controls are open.
* ``on``: a well-formed hash. Both need the matching token.
* ``misconfigured``: a hash is set but is not 64 hex characters (an empty
  environment variable counts), or it is the hash of an empty token. Both are
  refused with a 503 until it is fixed; everything else keeps working.

The management paths are a fixed set, not config, so a config edit cannot
quietly empty it.

Path spellings: the proxy refuses any request path that is not canonical
(see :func:`noncanonical_reason`) before this gate runs. That keeps the path
the gate checks identical to the path httpx sends to Ollama. Without it,
``/api/delete/%2e%2e/..`` looked like ``/`` here (decoded, then resolved) but
went out as ``/api/delete`` (httpx resolves ``..`` before decoding).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import posixpath
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NamedTuple, Protocol
from urllib.parse import quote, unquote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from bastion.models import AuthConfig

logger = logging.getLogger(__name__)

ENV_VAR = "BASTION_MANAGEMENT_TOKEN_SHA256"
HEADER = "X-Bastion-Management-Token"

# Ollama routes that change which models exist on disk (or send one away),
# plus its ollama.com account routes. /api/blobs covers the upload and the
# existence check of a model import.
MANAGEMENT_PATHS: frozenset[str] = frozenset({
    "/api/pull",
    "/api/push",
    "/api/delete",
    "/api/copy",
    "/api/create",
    "/api/blobs",
    "/api/me",
    "/api/signin",
    "/api/signout",
    "/api/user",
    "/api/usage",
    "/api/balance",
    "/api/experimental/web_search",
    "/api/experimental/web_fetch",
})

# BASTION's own routes that stop the broker or switch off a protection. Each is
# an exact FastAPI route with make_control_dependency() on it, so there is no
# spelling to match here: the list is what /broker/status reports, and the
# dashboard reads it to know which keys must ask for the token.
CONTROL_PATHS: frozenset[str] = frozenset({
    "/broker/control/restart",
    "/broker/swap-brake",
    "/broker/drain",
    "/broker/resume",
})

_HEX64 = re.compile(r"[0-9a-f]{64}")
_MAX_DECODE_ROUNDS = 5
# What hashing an unset variable or an empty file gives. It looks like any other
# hash, and an empty header would then match it.
_EMPTY_TOKEN_SHA256 = hashlib.sha256(b"").hexdigest()


class _RequestLike(Protocol):
    """The parts of a request the gate reads (a Starlette Request fits)."""

    @property
    def url(self) -> Any: ...

    @property
    def method(self) -> str: ...

    @property
    def headers(self) -> Any: ...

    @property
    def client(self) -> Any: ...


def noncanonical_reason(path: str) -> str | None:
    """Say why a request path is not canonical, or None when it is.

    ``path`` is the path as the server hands it over, decoded once. Canonical
    means: it starts with ``/``; no percent sign is left (one would mean the
    client encoded twice); no backslash or control character; no empty, ``.``
    or ``..`` segment, which also rules out a doubled or trailing slash.
    httpx rewrites some of these on the way out, so a gate or a route that
    reads the path could otherwise see a different path from the one Ollama
    gets. Only the extra slashes come from ordinary clients; for those see
    :func:`without_extra_slashes`.
    """
    if not path.startswith("/"):
        return "it does not start with /"
    if "%" in path:
        return "it is percent-encoded twice"
    if "\\" in path or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return "it holds a backslash or a control character"
    for segment in path[1:].split("/"):
        if segment in ("", ".", ".."):
            return "it has an empty, '.' or '..' segment"
    return None


def without_extra_slashes(path: str, query: str = "") -> str | None:
    """Where to redirect a path whose only fault is a doubled or trailing slash.

    An app that puts ``/api/chat`` behind a base address ending in a slash asks for
    ``//api/chat``, and Ollama redirects it. The client then sends a new request, and
    that one goes through every check. ``None`` when the path has another fault, or
    is not one of Ollama's.
    """
    clean = re.sub(r"/{2,}", "/", path).rstrip("/")
    if clean == path or not clean.startswith(("/api/", "/v1/")):
        return None
    if noncanonical_reason(clean) is not None:
        return None
    return quote(clean, safe="/:@") + (f"?{query}" if query else "")


def normalize_path(path: str) -> str:
    """Reduce a request path to the form Ollama's router would act on.

    Percent-decodes until the path stops changing (the server decoded once
    already, and Ollama decodes again on its side), resolves dot segments and
    doubled slashes, drops a trailing slash and lower-cases. Lower-casing
    over-matches (Ollama's routes are case-sensitive), which is the safe side
    for a gate.
    """
    current = path
    for _ in range(_MAX_DECODE_ROUNDS):
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    normalized = posixpath.normpath("/" + current.lstrip("/"))
    # posixpath keeps a leading "//"; collapse it like any other doubled slash.
    normalized = re.sub(r"/{2,}", "/", normalized)
    return normalized.rstrip("/").lower() or "/"


def is_management_path(path: str) -> bool:
    """True when ``path`` is, or sits under, one of :data:`MANAGEMENT_PATHS`."""
    normalized = normalize_path(path)
    return any(
        normalized == prefix or normalized.startswith(prefix + "/")
        for prefix in MANAGEMENT_PATHS
    )


def token_sha256(token: str | bytes) -> str:
    """The hex SHA-256 of a token, the form the broker is configured with.

    A ``str`` is hashed as UTF-8; pass ``bytes`` to hash them as they are.
    """
    raw = token if isinstance(token, bytes) else token.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class _Refusal(NamedTuple):
    """Why a request was refused, and with which status."""

    status: int
    message: str


class ManagementGate:
    """Refuses model-management and safety-control requests that lack the right token."""

    def __init__(self, configured: str | None, source: str | None) -> None:
        self._source = source
        self._refused = 0
        self._expected: str | None = None
        if configured is None:
            self._state = "off"
        else:
            candidate = configured.strip().lower()
            if _HEX64.fullmatch(candidate) and candidate != _EMPTY_TOKEN_SHA256:
                self._expected = candidate
                self._state = "on"
            else:
                self._state = "misconfigured"

    @classmethod
    def from_config(
        cls, auth: AuthConfig, environ: Mapping[str, str] | None = None,
        *, announce: bool = True,
    ) -> ManagementGate:
        """Build the gate; the environment variable wins over the config field.

        A config key that is present but blank (``management_token_sha256:``)
        fails closed, like an empty environment variable; only an absent key
        leaves the gate off. ``announce=False`` keeps a second gate built from
        the same settings from logging the state again.
        """
        env = os.environ if environ is None else environ
        if ENV_VAR in env:
            gate = cls(env[ENV_VAR], "env")
        elif auth.management_token_sha256 is not None:
            gate = cls(auth.management_token_sha256, "config")
        elif "management_token_sha256" in auth.model_fields_set:
            gate = cls("", "config")
        else:
            gate = cls(None, None)
        if announce:
            gate._log_state()
        return gate

    @property
    def state(self) -> str:
        """``off``, ``on`` or ``misconfigured``."""
        return self._state

    def _log_state(self) -> None:
        if self._state == "on":
            logger.info(
                "Model-management gate on (hash from %s); it also covers restart, "
                "swap-brake, drain and resume", self._source,
            )
        elif self._state == "misconfigured":
            logger.error(
                "Model-management gate misconfigured: the hash from %s is not 64 "
                "hex characters, or is the hash of an empty token. Pull, push, "
                "delete, copy, create and blob uploads, and restart, swap-brake, "
                "drain and resume, are refused until it is fixed.", self._source,
            )
        else:
            logger.warning(
                "Model-management gate off: every local process can pull, delete "
                "or replace models through this broker, restart or drain it, and "
                "release its swap brake. Set %s to the SHA-256 of a token to close "
                "it.", ENV_VAR,
            )

    def check(self, request: _RequestLike) -> JSONResponse | None:
        """Return a refusal for a gated model-management request, or None to let it through."""
        if self._state == "off" or not is_management_path(request.url.path):
            return None
        refusal = self._token_refusal(
            request, "model management (pull, push, delete, copy, create, blob upload)",
        )
        if refusal is None:
            return None
        # Ollama's own error shape, so `ollama` and its SDKs print the message.
        return JSONResponse({"error": refusal.message}, status_code=refusal.status)

    def check_control(self, request: _RequestLike) -> _Refusal | None:
        """Return why a safety-control request is refused, or None to let it through."""
        if self._state == "off":
            return None
        return self._token_refusal(request, "this control (restart, swap brake, drain, resume)")

    def opens_a_control(self, request: _RequestLike) -> bool:
        """True for a call to a safety control that carries the right token.

        The rate limiter asks before the route is reached, so nothing is logged
        or counted here. False when no token is set: then anyone can call.
        """
        if self._state != "on" or request.url.path not in CONTROL_PATHS:
            return False
        presented = _header(request, HEADER)
        return presented is not None and self._matches(presented)

    def _token_refusal(self, request: _RequestLike, what: str) -> _Refusal | None:
        """Check the token header; log and count a refusal. The gate is not off here."""
        refusal: _Refusal | None = None
        presented = _header(request, HEADER)
        if self._state == "misconfigured":
            refusal = _Refusal(
                503,
                f"the management token hash is misconfigured (expected 64 hex characters, "
                f"made from a token that is not empty, in {ENV_VAR} or "
                f"auth.management_token_sha256); {what} is refused until the operator "
                "fixes it",
            )
        elif presented is None:
            refusal = _Refusal(401, f"{what} needs the management token in the {HEADER} header")
        elif not self._matches(presented):
            refusal = _Refusal(403, "wrong management token")
        if refusal is not None:
            self._refused += 1
            client = getattr(request.client, "host", None) or "unknown"
            logger.warning(
                "Refused %s %s from %s: %s",
                request.method, request.url.path, client, refusal.message,
            )
        return refusal

    def _matches(self, presented: str) -> bool:
        """Compare a presented token with the configured hash, in constant time.

        The server decodes header bytes as latin-1. A client that sent the token
        as UTF-8 matches on the bytes it sent; one that sent it as latin-1 matches
        on the decoded text. The hash is over the token's UTF-8 bytes either way,
        and for an ASCII token the two candidates are the same.
        """
        as_text = presented.encode("utf-8")
        try:
            as_sent = presented.encode("latin-1")
        except UnicodeEncodeError:
            as_sent = as_text
        # self._expected is set whenever the state is "on".
        expected = self._expected or ""
        sent_ok = hmac.compare_digest(token_sha256(as_sent), expected)
        text_ok = hmac.compare_digest(token_sha256(as_text), expected)
        return sent_ok or text_ok

    def status(self) -> dict[str, Any]:
        """The ``management_gate`` block of ``/broker/status``. Never the hash."""
        return {
            "state": self._state,
            "source": self._source,
            "header": HEADER,
            "paths": sorted(MANAGEMENT_PATHS),
            "control_paths": sorted(CONTROL_PATHS),
            "refused": self._refused,
        }


def make_control_dependency(gate: ManagementGate) -> Callable[[Request], Awaitable[None]]:
    """A FastAPI dependency that asks for the management token on a safety control.

    It runs after the router's admin-key check and does not replace it.
    """

    async def verify_control_token(request: Request) -> None:
        refusal = gate.check_control(request)
        if refusal is not None:
            raise HTTPException(status_code=refusal.status, detail=refusal.message)

    return verify_control_token


def _header(request: _RequestLike, name: str) -> str | None:
    """Case-insensitive header lookup that also works on a plain dict."""
    headers = request.headers
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        for key, candidate in headers.items():
            if key.lower() == lowered:
                return candidate
    return value
