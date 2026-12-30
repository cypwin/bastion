"""Router-level authentication dependencies for BASTION.

Replaces the old BaseHTTPMiddleware approach with FastAPI Security()
dependencies applied per-router. Benefits: contextvars propagate correctly,
streaming responses aren't buffered, no fragile path-exclusion lists.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from bastion.models import A2AConfig, AuthConfig
from bastion.paths import token_path

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "bst_"


def generate_token() -> str:
    """Return a fresh auth token: ``bst_`` + 256-bit URL-safe base64 (no padding)."""
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def issue_token(*, rotate: bool = False) -> tuple[Path, bool]:
    """Write an auth token to :func:`bastion.paths.token_path` at mode 0600.

    Idempotent: if a token already exists it is returned untouched unless
    ``rotate`` is set. Returns ``(path, created)`` — ``created`` is True only
    when a new token was written.
    """
    path = token_path()
    if path.exists() and not rotate:
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)  # token_path() no longer creates the dir
    # Create at 0600 from the start to avoid a world-readable window.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, generate_token().encode("ascii"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)  # enforce even if the file pre-existed with a looser mode
    return path, True


# What proxies add to say on whose behalf they ask, besides ``X-Forwarded-*``.
_FORWARDING_HEADERS = frozenset(
    {"forwarded", "via", "x-real-ip", "x-client-ip", "true-client-ip", "cf-connecting-ip"}
)


def is_local_request(request: Request) -> bool:
    """True when a program on this machine asks for itself.

    A proxy on this machine connects from loopback too, whoever its own caller is. So a
    request with any forwarding header is not local. Such a header can only take trust
    away: what it says is not read, because the caller can write anything into it.
    """
    if any(
        name in _FORWARDING_HEADERS or name.startswith("x-forwarded")
        for name in request.headers
    ):
        return False
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _read_token() -> str | None:
    """Return the on-disk auth token (``bastion init``), or None. Side-effect-free."""
    path = token_path()
    try:
        if path.exists():
            return path.read_text(encoding="ascii").strip() or None
    except (OSError, ValueError):  # ValueError: a byte that is in no token of ours
        return None
    return None


def own_key(config: AuthConfig) -> str | None:
    """A key this broker accepts, for its own calls to itself; None without auth."""
    if not config.enabled:
        return None
    return config.api_keys[0] if config.api_keys else _read_token()


def _why_no_key() -> str:
    """Why nobody from outside can get in, and what to do on the broker's machine."""
    try:
        broken = token_path().exists()
    except OSError:
        broken = True
    if broken:
        return (
            "auth.enabled is on, but the broker can't read its token file: check who owns it, "
            "or run `bastion init --rotate` for a new one"
        )
    return "auth.enabled is on, but no key exists yet: run `bastion init` on the broker's machine"


def _token_accepted(presented: str, valid_keys: frozenset[str], disk_token: str | None) -> bool:
    """Constant-time check of a presented token against api_keys + the on-disk token.

    Bytes are compared, as text with an accent in it can't be. The server decodes a
    header as latin-1, so encoding it that way gives back what the client sent.
    """
    sent = presented.encode("latin-1", "replace")
    accepted = False
    for candidate in valid_keys:
        if hmac.compare_digest(sent, candidate.encode()):
            accepted = True
    if disk_token is not None and hmac.compare_digest(sent, disk_token.encode()):
        accepted = True
    return accepted


def carries_own_key(request: Request, config: AuthConfig) -> bool:
    """True when the Authorization header holds a key that opens this broker."""
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return False
    return _token_accepted(presented, frozenset(config.api_keys), _read_token())


def _monotonic() -> float:
    """Indirection over time.monotonic so tests can control the lockout clock."""
    return time.monotonic()


def is_public_bind(host: str) -> bool:
    """True unless ``host`` is sure to be a loopback address.

    An empty one is not: the system listens on every interface then.
    """
    text = host.strip().removeprefix("[").removesuffix("]")
    if text.lower() == "localhost":
        return False
    try:
        return not ipaddress.ip_address(text).is_loopback
    except ValueError:
        return True


def public_bind_auth_error(auth: AuthConfig, host: str) -> str | None:
    """Return a fatal startup message if a non-loopback bind lacks enforced auth (ADR-006 §3).

    A bind is "enforced" only when ``auth.enabled`` is set AND a credential exists
    (configured ``api_keys`` or an on-disk ``bastion init`` token). Loopback binds
    are always allowed (they get the loopback exemption at request time).
    """
    if not is_public_bind(host):
        return None
    has_credential = bool(auth.api_keys) or token_path().exists()
    if auth.enabled and has_credential:
        return None
    if auth.enabled:
        return (
            f"Refusing to start: other machines can reach '{host}', and no key is set. "
            "Set BASTION_API_KEYS to a key of your own, or run `bastion init` to create a "
            "token, then start again."
        )
    address = f"'{host}'" if host.strip() else "'' (an empty host means every interface)"
    return (
        f"Refusing to start: binding to non-loopback address {address} without enforced "
        "authentication. Set auth.enabled: true in broker.yaml and run `bastion init` to "
        "create the token, then re-launch — or bind to 127.0.0.1 for localhost-only."
    )


# Security scheme definitions with unique scheme_names for OpenAPI
_admin_api_key_header = APIKeyHeader(
    name="Authorization",
    scheme_name="AdminAPIKey",
    auto_error=False,
)

_a2a_bearer = HTTPBearer(
    scheme_name="A2ABearerToken",
    auto_error=False,
)


def make_admin_key_dependency(
    config: AuthConfig, names_this_machine: Callable[[Request], bool] | None = None,
):
    """Create a dependency that validates admin API keys.

    Returns a dependency function that checks the Authorization header
    for a valid Bearer token from the configured api_keys list.
    When auth is disabled, passes through. When it is on and no key exists,
    only programs on this machine pass.

    ``names_this_machine`` says whether a request calls the broker by a name of
    its own. A browser on this machine connects from loopback too, on behalf of
    a page whose name was made to point here; the page's name is in the Host
    header, so such a request is not taken for a program on this machine.
    """
    valid_keys = frozenset(config.api_keys)
    if config.enabled and not valid_keys and _read_token() is None:
        logger.warning("%s. Until then only programs on that machine get in.", _why_no_key())
    lockout = config.lockout
    fail_state: dict[str, list[float]] = {}  # ip -> [consecutive_failures, locked_until]

    async def verify_admin_key(
        request: Request,
        api_key: str | None = Depends(_admin_api_key_header),
    ) -> str | None:
        # Auth off entirely → pass through.
        if not config.enabled:
            return None

        # ADR-006: loopback is trusted unless the operator opts into auth on loopback.
        named = names_this_machine is None or names_this_machine(request)
        local = named and is_local_request(request)
        if not config.require_auth_loopback and local:
            return None

        disk_token = _read_token()

        # Enabled but nothing to check against (no api_keys, no on-disk token). The
        # start-up refusal (ADR-006 §3) looks at the bind, and behind a proxy that is
        # loopback. So a caller from elsewhere is refused here, not let through.
        if not valid_keys and disk_token is None:
            if local:
                return None
            raise HTTPException(status_code=401, detail=_why_no_key())

        # The caller's own address behind a proxy in rate_limit.trusted_proxies, else the
        # address the connection comes from. The server settles it before we see it.
        ip = request.client.host if request.client else "unknown"

        # Lockout gate (ADR-006 §6): a locked-out IP is refused before any token check.
        if lockout.enabled:
            rec = fail_state.get(ip)
            if rec is not None and rec[1] > _monotonic():
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed authentication attempts; try again later.",
                )

        if not api_key:
            detail = "Missing Authorization header"
            if not named and is_local_request(request):
                detail += (
                    f". Programs on this machine need no key when they call the broker "
                    f"localhost or 127.0.0.1, not {request.headers.get('host')!r}"
                )
            raise HTTPException(status_code=401, detail=detail)

        # Parse "Bearer <token>" format
        parts = api_key.split(" ", maxsplit=1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(
                status_code=401,
                detail="Invalid Authorization header format, expected 'Bearer <token>'",
            )

        token = parts[1]
        if not _token_accepted(token, valid_keys, disk_token):
            if lockout.enabled:
                rec = fail_state.get(ip) or [0.0, 0.0]
                rec[0] += 1
                if rec[0] >= lockout.threshold:
                    rec[1] = _monotonic() + lockout.window_seconds
                    rec[0] = 0.0  # reset count; the lock now holds for the window
                fail_state[ip] = rec
            logger.warning("Rejected invalid admin token for %s", request.url.path)
            raise HTTPException(status_code=401, detail="Invalid API key")

        # Success: clear any failure record for this IP.
        fail_state.pop(ip, None)
        # Store validated identity for downstream use
        request.state.admin_authenticated = True
        request.state.admin_token = token
        return token

    return verify_admin_key


def make_a2a_token_dependency(
    config: A2AConfig, without_tokens: Callable[..., Awaitable[str | None]] | None = None,
):
    """Create a dependency that validates A2A bearer tokens.

    Returns a dependency function that checks for a valid bearer token
    from the configured A2A tokens list. With no tokens configured it is
    ``without_tokens``, the broker's own key rule: a task runs a model, so
    whoever needs the key for ``/api`` needs it here. Without that rule either,
    it passes everyone through (open access).
    """
    valid_tokens = frozenset(config.tokens)
    if not valid_tokens and without_tokens is not None:
        return without_tokens

    async def verify_a2a_token(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_a2a_bearer),  # noqa: B008
    ) -> str | None:
        # No tokens configured = open access
        if not valid_tokens:
            return None

        if credentials is None:
            raise HTTPException(
                status_code=401,
                detail="Missing or invalid Authorization header",
            )

        if credentials.credentials not in valid_tokens:
            raise HTTPException(status_code=401, detail="Invalid A2A token")

        # Store validated identity
        request.state.a2a_authenticated = True
        request.state.a2a_token = credentials.credentials
        return credentials.credentials

    return verify_a2a_token
