"""Router-level authentication dependencies for BASTION.

Replaces the old BaseHTTPMiddleware approach with FastAPI Security()
dependencies applied per-router. Benefits: contextvars propagate correctly,
streaming responses aren't buffered, no fragile path-exclusion lists.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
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


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback(request: Request) -> bool:
    """True when the request originates from the local host."""
    client = request.client
    return bool(client and client.host in _LOOPBACK_HOSTS)


def _read_token() -> str | None:
    """Return the on-disk auth token (``bastion init``), or None. Side-effect-free."""
    path = token_path()
    try:
        if path.exists():
            return path.read_text(encoding="ascii").strip() or None
    except OSError:
        return None
    return None


def _token_accepted(presented: str, valid_keys: frozenset[str], disk_token: str | None) -> bool:
    """Constant-time check of a presented token against api_keys + the on-disk token."""
    accepted = False
    for candidate in valid_keys:
        if hmac.compare_digest(presented, candidate):
            accepted = True
    if disk_token is not None and hmac.compare_digest(presented, disk_token):
        accepted = True
    return accepted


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


def make_admin_key_dependency(config: AuthConfig):
    """Create a dependency that validates admin API keys.

    Returns a dependency function that checks the Authorization header
    for a valid Bearer token from the configured api_keys list.
    When auth is disabled or no keys configured, passes through.
    """
    valid_keys = frozenset(config.api_keys)

    async def verify_admin_key(
        request: Request,
        api_key: str | None = Depends(_admin_api_key_header),
    ) -> str | None:
        # Auth off entirely → pass through.
        if not config.enabled:
            return None

        # ADR-006: loopback is trusted unless the operator opts into auth on loopback.
        if not config.require_auth_loopback and _is_loopback(request):
            return None

        disk_token = _read_token()

        # Enabled but nothing to check against (no api_keys, no on-disk token) →
        # preserve pass-through; non-loopback startup refusal is the misconfig guard (ADR-006 §3).
        if not valid_keys and disk_token is None:
            return None

        if not api_key:
            raise HTTPException(status_code=401, detail="Missing Authorization header")

        # Parse "Bearer <token>" format
        parts = api_key.split(" ", maxsplit=1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(
                status_code=401,
                detail="Invalid Authorization header format, expected 'Bearer <token>'",
            )

        token = parts[1]
        if not _token_accepted(token, valid_keys, disk_token):
            logger.warning("Rejected invalid admin token for %s", request.url.path)
            raise HTTPException(status_code=401, detail="Invalid API key")

        # Store validated identity for downstream use
        request.state.admin_authenticated = True
        request.state.admin_token = token
        return token

    return verify_admin_key


def make_a2a_token_dependency(config: A2AConfig):
    """Create a dependency that validates A2A bearer tokens.

    Returns a dependency function that checks for a valid bearer token
    from the configured A2A tokens list. When no tokens configured,
    passes through (open access).
    """
    valid_tokens = frozenset(config.tokens)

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
