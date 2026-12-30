"""The safety controls need the management token, loopback included.

Admin auth trusts loopback callers, and loopback is where a coding agent or any
other local process sits. So one unauthenticated local request could restart the
broker, release the swap brake, drain it, or lift a watchdog drain. The operator
chose on 2026-12-19 to put those controls behind the management token.
Preload, unload and every read-only route stay as they were.

These tests drive both app factories with an ASGI scope built the way uvicorn
builds one, so the check is proved where the route runs, not in a helper.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote

import pytest

import bastion.server as server
from bastion.management_gate import ENV_VAR, HEADER, ManagementGate
from bastion.models import AuthConfig, BrokerConfig, GPUStatus, RateLimitConfig
from tests.routes import routes_of

TOKEN = "bst_right-token-for-tests"
SHA = hashlib.sha256(TOKEN.encode()).hexdigest()

FACTORIES = [server.create_app, server.create_admin_app]

CONTROLS = [
    ("/broker/control/restart", b""),
    ("/broker/swap-brake", b'{"release": true, "ttl_s": 5}'),
    ("/broker/swap-brake", b'{"release": false, "ttl_s": 5}'),
    ("/broker/drain", b""),
    ("/broker/resume", b""),
]


@pytest.fixture
def acted(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record every control that really ran, with fakes behind the routes."""
    monkeypatch.delenv(ENV_VAR, raising=False)
    calls: list[str] = []
    scheduler = MagicMock()
    scheduler.drain = AsyncMock(side_effect=lambda *a, **k: calls.append("drain"))
    scheduler.resume = AsyncMock(side_effect=lambda *a, **k: calls.append("resume"))
    scheduler.swap_brake.force = MagicMock(side_effect=lambda **k: calls.append("brake"))
    scheduler.swap_brake.snapshot = MagicMock(return_value={})
    monkeypatch.setattr(server, "_scheduler", scheduler)
    monkeypatch.setattr(server, "_process_monitor", None)
    monkeypatch.setattr(server, "_proxy", None)
    monkeypatch.setattr(server, "_queue", None)
    server.set_restart_handler(lambda: calls.append("restart"))
    yield calls
    server.set_restart_handler(None)


def _config(**auth: Any) -> BrokerConfig:
    return BrokerConfig(auth=AuthConfig(**auth))


async def _call(
    app: Any, method: str, wire_path: str, body: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None, client: str = "127.0.0.1",
) -> tuple[int, Any]:
    """Send one request the way uvicorn hands it over; return status and JSON body."""
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http",
        "path": unquote(wire_path), "raw_path": wire_path.encode("ascii"),
        "query_string": b"", "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:11434"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            *(headers or []),
        ],
        "client": (client, 50000), "server": ("127.0.0.1", 11434),
    }
    sent = False
    status: list[int] = []
    chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status.append(message["status"])
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    raw = b"".join(chunks)
    try:
        return status[0], json.loads(raw)
    except ValueError:
        return status[0], raw


def _header(token: str | bytes = TOKEN) -> list[tuple[bytes, bytes]]:
    raw = token if isinstance(token, bytes) else token.encode("utf-8")
    return [(HEADER.lower().encode(), raw)]


# ── The gate closes the four controls ───────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize(("path", "body"), CONTROLS)
async def test_control_without_token_is_401_and_does_not_run(
    factory: Callable[..., Any], path: str, body: bytes, acted: list[str],
) -> None:
    app = factory(_config(management_token_sha256=SHA))
    status, answer = await _call(app, "POST", path, body)
    assert status == 401, answer
    assert acted == []
    assert HEADER in json.dumps(answer), "the refusal must say what to send"


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize(("path", "body"), CONTROLS)
async def test_control_with_wrong_token_is_403_and_does_not_run(
    factory: Callable[..., Any], path: str, body: bytes, acted: list[str],
) -> None:
    app = factory(_config(management_token_sha256=SHA))
    status, _ = await _call(app, "POST", path, body, _header("bst_wrong"))
    assert status == 403
    assert acted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize(("path", "body"), CONTROLS)
async def test_control_with_the_token_runs_once(
    factory: Callable[..., Any], path: str, body: bytes, acted: list[str],
) -> None:
    app = factory(_config(management_token_sha256=SHA))
    status, answer = await _call(app, "POST", path, body, _header())
    assert status in (200, 202), answer
    assert len(acted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
async def test_misconfigured_hash_refuses_the_controls(
    factory: Callable[..., Any], acted: list[str],
) -> None:
    """A hash that is set but unusable fails closed, as it does for model management."""
    app = factory(_config(management_token_sha256="nope"))
    status, _ = await _call(app, "POST", "/broker/resume", b"", _header())
    assert status == 503
    assert acted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
async def test_the_hash_from_the_environment_closes_them_too(
    factory: Callable[..., Any], acted: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_VAR, SHA)
    app = factory(_config())
    assert (await _call(app, "POST", "/broker/drain"))[0] == 401
    assert acted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("wire_path", ["/broker/%64rain", "/broker/%72esume"])
async def test_an_encoded_spelling_meets_the_same_check(
    wire_path: str, acted: list[str],
) -> None:
    app = server.create_app(_config(management_token_sha256=SHA))
    status, _ = await _call(app, "POST", wire_path)
    assert status == 401
    assert acted == []


@pytest.mark.asyncio
async def test_the_token_does_not_replace_admin_auth(acted: list[str]) -> None:
    """A remote caller still needs the admin credential on top."""
    app = server.create_app(
        _config(management_token_sha256=SHA, enabled=True, api_keys=["admin-key"])
    )
    status, _ = await _call(app, "POST", "/broker/drain", b"", _header(), client="203.0.113.7")
    assert status == 401
    assert acted == []


# ── Controls: what must not change ──────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize(("path", "body"), CONTROLS)
async def test_gate_off_keeps_todays_behaviour(
    factory: Callable[..., Any], path: str, body: bytes, acted: list[str],
) -> None:
    app = factory(_config())
    status, answer = await _call(app, "POST", path, body)
    assert status in (200, 202), answer
    assert len(acted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/broker/status"), ("GET", "/broker/health"), ("GET", "/broker/queue"),
        ("GET", "/broker/livez"), ("GET", "/broker/readyz"), ("GET", "/broker/recent"),
        ("POST", "/broker/preload"), ("POST", "/broker/unload"),
    ],
)
async def test_open_routes_never_ask_for_the_token(
    factory: Callable[..., Any], method: str, path: str, acted: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_scheduler", None)
    monkeypatch.setattr(server, "_vram_tracker", None)
    monkeypatch.setattr(server, "_vram_manager", None)
    app = factory(_config(management_token_sha256=SHA))
    with patch("bastion.server.query_gpu_status", AsyncMock(return_value=GPUStatus())):
        status, answer = await _call(app, method, path, b'{"model": "x"}')
    assert status not in (401, 403), answer


# ── What the operator can see ───────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
async def test_status_names_the_controls_and_counts_refusals(
    factory: Callable[..., Any], acted: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_scheduler", None)
    monkeypatch.setattr(server, "_vram_tracker", None)
    monkeypatch.setattr(server, "_vram_manager", None)
    app = factory(_config(management_token_sha256=SHA))
    await _call(app, "POST", "/broker/drain")
    with patch("bastion.server.query_gpu_status", AsyncMock(return_value=GPUStatus())):
        _, body = await _call(app, "GET", "/broker/status")
    gate = body["management_gate"]
    assert gate["state"] == "on"
    assert gate["control_paths"] == [
        "/broker/control/restart", "/broker/drain", "/broker/resume", "/broker/swap-brake",
    ]
    assert gate["refused"] == 1
    assert TOKEN not in json.dumps(body)
    assert SHA not in json.dumps(body)


def test_every_named_control_is_a_real_route() -> None:
    """The list the dashboard reads must not drift from the routes that exist."""
    for factory in FACTORIES:
        app = factory(_config())
        posts = {path for path, methods in routes_of(app).items() if "POST" in methods}
        missing = set(ManagementGate(None, None).status()["control_paths"]) - posts
        assert not missing, f"{factory.__name__} has no POST route for {sorted(missing)}"


# ── A non-ASCII token, however the client encodes it ────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
async def test_non_ascii_token_works_in_either_header_encoding(
    encoding: str, acted: list[str],
) -> None:
    token = "bst_café-größe"
    sha = hashlib.sha256(token.encode("utf-8")).hexdigest()
    app = server.create_app(_config(management_token_sha256=sha))
    status, answer = await _call(
        app, "POST", "/broker/drain", b"", _header(token.encode(encoding)),
    )
    assert status == 200, answer
    assert acted == ["drain"]


@pytest.mark.asyncio
async def test_a_different_non_ascii_token_is_still_refused(acted: list[str]) -> None:
    sha = hashlib.sha256("bst_café".encode()).hexdigest()
    app = server.create_app(_config(management_token_sha256=sha))
    status, _ = await _call(app, "POST", "/broker/drain", b"", _header("bst_cafe\u0301"))
    assert status == 403
    assert acted == []


# ── What a review found around the gate (2026-12-22) ────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", FACTORIES)
@pytest.mark.parametrize("headers", [None, _header(b"")], ids=["no header", "empty header"])
async def test_the_hash_of_an_empty_token_opens_nothing(
    factory: Callable[..., Any], headers: Any, acted: list[str],
) -> None:
    """`printf %s "$TOKEN" | sha256sum` with TOKEN unset gives a well-formed hash."""
    app = factory(_config(management_token_sha256=hashlib.sha256(b"").hexdigest()))
    status, body = await _call(app, "POST", "/broker/resume", headers=headers)
    assert status == 503
    assert "misconfigured" in body["detail"]
    assert acted == []


@pytest.mark.asyncio
async def test_refused_calls_do_not_use_up_the_operators_turn(acted: list[str]) -> None:
    """The rate limiter counts by address, and every local process shares one."""
    config = _config(management_token_sha256=SHA)
    config.rate_limit = RateLimitConfig(enabled=True, requests_per_minute=60, burst=2)
    app = server.create_app(config)
    refused = [(await _call(app, "POST", "/broker/drain"))[0] for _ in range(5)]
    assert refused == [401, 401, 429, 429, 429]
    guesses = [
        (await _call(app, "POST", "/broker/drain", headers=_header(f"guess {n}")))[0]
        for n in range(5)
    ]
    assert guesses == [429] * 5, "guessing a token must not be free"
    assert (await _call(app, "POST", "/broker/resume", headers=_header()))[0] == 200
    assert acted == ["resume"]

    limited = [(await _call(app, "GET", "/broker/livez"))[0] for _ in range(5)]
    assert 429 in limited, "everything else still counts"


@pytest.mark.asyncio
async def test_without_a_token_the_controls_count_like_any_call(acted: list[str]) -> None:
    config = _config()
    config.rate_limit = RateLimitConfig(enabled=True, requests_per_minute=60, burst=2)
    app = server.create_app(config)
    answers = [(await _call(app, "POST", "/broker/resume"))[0] for _ in range(5)]
    assert answers == [200, 200, 429, 429, 429]


@pytest.mark.asyncio
async def test_status_counts_what_either_gate_refused(
    acted: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused drain and a refused model delete are two refusals."""
    from bastion.proxy import OllamaProxy

    config = _config(management_token_sha256=SHA)
    monkeypatch.setattr(server, "_proxy", OllamaProxy(config))
    app = server.create_app(config)
    assert (await _call(app, "POST", "/broker/drain"))[0] == 401
    assert (await _call(app, "DELETE", "/api/delete", b'{"model": "x"}'))[0] == 401
    monkeypatch.setattr(server, "_scheduler", None)  # a mock has no status to give
    with patch("bastion.server.query_gpu_status", AsyncMock(return_value=GPUStatus())):
        _status, body = await _call(app, "GET", "/broker/status")
    assert body["management_gate"]["refused"] == 2
