"""What actually reaches Ollama: the gate checked on the wire, not on a mock.

A review on 2026-12-19 found a bypass that the unit tests could not see,
because they replaced the HTTP client and never looked at the forwarded URL.
The gate decoded a path fully before resolving dot segments, while httpx
resolves dot segments with the escapes still in place: ``/api/delete/%2e%2e/..``
looked like ``/`` to the gate and went out as ``/api/delete``.

The fix refuses any request path that is not in canonical form (a percent
sign left after the server's own decode, a ``.`` or ``..`` segment, a
backslash or a control character) and redirects one with an extra slash, so
the path the gate checks is the path httpx sends. That also stops other
spellings of an inference path from going around the scheduler.

These tests drive the real ``create_app()`` with an ASGI scope built the way
uvicorn builds one (``path`` is ``raw_path`` decoded once) and a real
``httpx.AsyncClient`` whose mock transport records the wire path. No network.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import httpx
import pytest
import yaml
from starlette.requests import Request

import bastion.server as server
from bastion.management_gate import ENV_VAR, HEADER, ManagementGate
from bastion.models import AuthConfig, BrokerConfig
from bastion.proxy import OllamaProxy

TOKEN = "bst_right-token-for-tests"
SHA = hashlib.sha256(TOKEN.encode()).hexdigest()
DIGEST = "sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(ENV_VAR, raising=False)
    saved = server._proxy
    yield
    server._proxy = saved


def _app(config: BrokerConfig | None = None) -> tuple[Any, OllamaProxy, list[httpx.Request]]:
    config = config or BrokerConfig(auth=AuthConfig(management_token_sha256=SHA))
    app = server.create_app(config)
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"status": "success"})

    proxy = OllamaProxy(config)
    proxy._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    server._proxy = proxy
    return app, proxy, seen


async def _call(
    app: Any, method: str, wire_path: str, body: bytes = b'{"model":"x"}',
    headers: list[tuple[bytes, bytes]] | None = None,
) -> int:
    """Send one request the way uvicorn hands it to the app; return the status."""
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
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 11434),
    }
    sent = False
    status: list[int] = []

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

    await app(scope, receive, send)
    return status[0]


def _token_header(token: str = TOKEN) -> list[tuple[bytes, bytes]]:
    return [(HEADER.lower().encode(), token.encode("utf-8"))]


# ── The bypass: dot segments hidden behind an encoding ──────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "wire_path"),
    [
        ("POST", "/api/pull/%252e%252e/.."),
        ("DELETE", "/api/delete/%252e%252e/.."),
        ("POST", "/api/copy/%252e/.."),
        ("POST", "/api/create/.%252e/.."),
        ("POST", "/api/push/%252e%252e/.."),
        ("HEAD", f"/api/blobs/{DIGEST}/%252e%252e/.."),
        ("DELETE", "/api/delete/%2e%2e/x/.."),
        ("DELETE", "/api/x/../delete"),
        ("DELETE", "/api/%2564elete"),
    ],
)
async def test_encoded_dot_segments_never_reach_ollama(method, wire_path):
    app, _, seen = _app()
    status = await _call(app, method, wire_path)
    assert status == 400, status
    assert seen == []


@pytest.mark.asyncio
async def test_control_plain_delete_without_token_is_401_and_not_sent():
    app, _, seen = _app()
    assert await _call(app, "DELETE", "/api/delete") == 401
    assert seen == []


@pytest.mark.asyncio
async def test_control_with_token_ollama_gets_exactly_the_checked_path():
    app, _, seen = _app()
    assert await _call(app, "DELETE", "/api/delete", headers=_token_header()) == 200
    assert len(seen) == 1
    assert seen[0].url.raw_path == b"/api/delete"
    assert HEADER.lower() not in {k.lower() for k in seen[0].headers}


@pytest.mark.asyncio
async def test_control_blob_upload_path_with_colon_is_canonical():
    app, _, seen = _app()
    assert await _call(app, "HEAD", f"/api/blobs/{DIGEST}") == 401
    assert await _call(
        app, "HEAD", f"/api/blobs/{DIGEST}", headers=_token_header(),
    ) == 200
    assert seen[0].url.raw_path == f"/api/blobs/{DIGEST}".encode()


# ── The same rule keeps inference on the scheduler ──────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wire_path",
    ["/api/%2567enerate", "/api/./chat", "/api/%2e/chat", "/v1/./chat/completions"],
)
async def test_other_spellings_of_inference_are_refused_not_unscheduled(wire_path):
    app, proxy, seen = _app()
    with patch.object(proxy, "_handle_scheduled", AsyncMock()) as scheduled:
        status = await _call(app, "POST", wire_path, b'{"model":"m","prompt":"hi"}')
    assert status == 400, status
    assert seen == []
    scheduled.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("wire_path", ["/api//generate", "/api/embed/"])
async def test_an_extra_slash_is_redirected_not_unscheduled(wire_path):
    app, proxy, seen = _app()
    with patch.object(proxy, "_handle_scheduled", AsyncMock()) as scheduled:
        status = await _call(app, "POST", wire_path, b'{"model":"m","prompt":"hi"}')
    assert status == 307, status
    assert seen == []
    scheduled.assert_not_awaited()


@pytest.mark.asyncio
async def test_control_plain_generate_is_scheduled():
    from fastapi.responses import JSONResponse

    app, proxy, seen = _app()
    done = AsyncMock(return_value=JSONResponse({"ok": True}))
    with patch.object(proxy, "_handle_scheduled", done):
        status = await _call(app, "POST", "/api/generate", b'{"model":"m","prompt":"hi"}')
    assert status == 200
    done.assert_awaited_once()
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("wire_path", ["/api/tags", "/api/ps", "/api/version", "/v1/models"])
async def test_control_read_only_paths_pass_unchanged(wire_path):
    app, _, seen = _app()
    assert await _call(app, "GET", wire_path, b"") == 200
    assert seen[0].url.raw_path == wire_path.encode()


# ── Ollama's account routes are management too ─────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "wire_path"),
    [("POST", "/api/signout"), ("POST", "/api/me"),
     ("DELETE", "/api/user/keys/c3NoLWVkMjU1MTk")],
)
async def test_account_routes_need_the_token(method, wire_path):
    app, _, seen = _app()
    assert await _call(app, method, wire_path) == 401
    assert seen == []


# ── A blank config value fails closed, like a blank environment variable ──


@pytest.mark.parametrize("yaml_line", ["management_token_sha256:", "management_token_sha256: ~"])
def test_blank_yaml_value_fails_closed(yaml_line):
    raw = yaml.safe_load(f"auth:\n  {yaml_line}\n")
    gate = ManagementGate.from_config(BrokerConfig(**raw).auth, environ={})
    assert gate.state == "misconfigured"


def test_control_absent_key_leaves_the_gate_off():
    raw = yaml.safe_load("auth:\n  enabled: false\n")
    gate = ManagementGate.from_config(BrokerConfig(**raw).auth, environ={})
    assert gate.state == "off"


# ── A non-ASCII token matches when hashed over its UTF-8 bytes ──────────


def test_non_ascii_token_matches_its_own_hash():
    token = "bst_zażółć"
    gate = ManagementGate(hashlib.sha256(token.encode("utf-8")).hexdigest(), "config")
    scope = {
        "type": "http", "method": "DELETE", "path": "/api/delete",
        "raw_path": b"/api/delete", "query_string": b"", "root_path": "",
        "headers": [(HEADER.lower().encode(), token.encode("utf-8"))],
        "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 11434), "scheme": "http",
    }
    assert gate.check(Request(scope)) is None
