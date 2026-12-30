"""Model-management paths need a token, even from loopback.

Ollama has no authentication, and every local process can reach the proxy.
Without a gate, any process on the host (a coding agent included) can delete,
pull, copy or replace a model with one call. The admin auth trusts loopback,
which is exactly where such a process sits, so this gate checks every caller.

The broker holds only the SHA-256 of the token: from the environment variable
``BASTION_MANAGEMENT_TOKEN_SHA256`` (which wins) or ``auth.management_token_sha256``.
The client sends the token itself in ``X-Bastion-Management-Token``.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from bastion.management_gate import (
    ENV_VAR,
    HEADER,
    ManagementGate,
    is_management_path,
)
from bastion.models import AuthConfig, BrokerConfig, GPUStatus
from bastion.proxy import OllamaProxy
from bastion.server import create_app
from bastion.validate import CheckStatus, check_management_gate

TOKEN = "bst_right-token-for-tests"
OTHER = "bst_some-other-token"


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _no_env_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's shell must not leak a real hash into these tests."""
    monkeypatch.delenv(ENV_VAR, raising=False)


def _config(sha: str | None = None) -> BrokerConfig:
    # None leaves the key out: a key set to blank fails closed (wire tests).
    if sha is None:
        return BrokerConfig()
    return BrokerConfig(auth=AuthConfig(management_token_sha256=sha))


def _request(path: str, method: str = "POST", *, token: str | None = None) -> MagicMock:
    req = MagicMock()
    req.url.path = path
    req.method = method
    headers = {"user-agent": "test-client/1.0"}
    if token is not None:
        headers[HEADER] = token
    req.headers = headers
    req.body = AsyncMock(return_value=b"{}")
    req.headers = {**req.headers, "content-length": str(len(b"{}"))}
    req.client.host = "127.0.0.1"

    async def _stream():
        yield b"BLOB"

    req.stream = MagicMock(side_effect=_stream)
    return req


def _proxy(sha: str | None = None) -> tuple[OllamaProxy, MagicMock]:
    proxy = OllamaProxy(_config(sha))
    backend = MagicMock()
    backend.request = AsyncMock(
        return_value=httpx.Response(200, json={"status": "ok"}),
    )
    backend.stream = MagicMock(side_effect=AssertionError("must not stream"))
    proxy._http = backend
    return proxy, backend


def _error(resp) -> str:
    import json

    return json.loads(resp.body)["error"]


# ── The known-bad input: a delete without the token is refused ──────────


class TestRefusedWithoutToken:
    @pytest.mark.asyncio
    async def test_delete_without_token_is_refused_and_never_reaches_ollama(self):
        proxy, backend = _proxy(_sha(TOKEN))
        resp = await proxy.handle_request(_request("/api/delete", "DELETE"))
        assert resp.status_code == 401
        assert HEADER.lower() in _error(resp).lower()
        backend.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_wrong_token_is_refused(self):
        proxy, backend = _proxy(_sha(TOKEN))
        resp = await proxy.handle_request(_request("/api/delete", "DELETE", token=OTHER))
        assert resp.status_code == 403
        backend.request.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        [
            "/api/pull", "/api/push", "/api/copy", "/api/create",
            "/api/blobs/sha256:abc",
        ],
    )
    async def test_every_management_path_is_gated(self, path):
        proxy, backend = _proxy(_sha(TOKEN))
        resp = await proxy.handle_request(_request(path, "POST"))
        assert resp.status_code == 401
        backend.request.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        [
            "/api/./delete",         # dot segment
            "/api/x/../delete",      # parent segment
            "/API/Delete",           # case
            "/api/%64elete",         # one encoding left after the server decoded once
            "/api/%2564elete",       # double encoding
            "/api/blobs",            # the bare blob prefix
        ],
    )
    async def test_other_spellings_of_a_management_path_are_gated(self, path):
        proxy, backend = _proxy(_sha(TOKEN))
        resp = await proxy.handle_request(_request(path, "DELETE"))
        # 400 for a non-canonical spelling (refused before the gate), else 401.
        assert resp.status_code in (400, 401), path
        backend.request.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/api/delete/", "/api//delete"])
    async def test_an_extra_slash_only_leads_to_the_gated_path(self, path):
        """Ollama's router redirects these. So does the broker, to where the gate is."""
        proxy, backend = _proxy(_sha(TOKEN))
        req = _request(path, "DELETE")
        req.url.query = ""
        resp = await proxy.handle_request(req)
        assert (resp.status_code, resp.headers["location"]) == (307, "/api/delete")
        backend.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_blob_upload_without_token_is_neither_streamed_nor_read(self):
        proxy, backend = _proxy(_sha(TOKEN))
        req = _request("/api/blobs/sha256:abc", "PUT")
        resp = await proxy.handle_request(req)
        assert resp.status_code == 401
        backend.stream.assert_not_called()
        req.stream.assert_not_called()
        req.body.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["HEAD", "GET"])
    async def test_blob_existence_check_is_gated_too(self, method):
        proxy, backend = _proxy(_sha(TOKEN))
        resp = await proxy.handle_request(_request("/api/blobs/sha256:abc", method))
        assert resp.status_code == 401
        backend.request.assert_not_called()


# ── The known-good inputs: the right token, and everything else stays open ──


class TestAllowed:
    @pytest.mark.asyncio
    async def test_right_token_forwards_and_the_token_never_reaches_ollama(self):
        proxy, backend = _proxy(_sha(TOKEN))
        resp = await proxy.handle_request(_request("/api/delete", "DELETE", token=TOKEN))
        assert resp.status_code == 200
        backend.request.assert_called_once()
        forwarded = httpx.Headers(backend.request.call_args.kwargs["headers"])
        assert "user-agent" in forwarded
        assert HEADER not in forwarded

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("path", "method"),
        [("/api/tags", "GET"), ("/api/ps", "GET"), ("/api/show", "POST"),
         ("/api/version", "GET")],
    )
    async def test_read_only_paths_stay_open_without_a_token(self, path, method):
        proxy, backend = _proxy(_sha(TOKEN))
        resp = await proxy.handle_request(_request(path, method))
        assert resp.status_code == 200
        backend.request.assert_called_once()

    @pytest.mark.asyncio
    async def test_inference_stays_open_without_a_token(self):
        proxy, _ = _proxy(_sha(TOKEN))
        sentinel = MagicMock(status_code=200)
        with patch.object(proxy, "_handle_scheduled", AsyncMock(return_value=sentinel)) as h:
            resp = await proxy.handle_request(_request("/api/chat", "POST"))
        assert resp is sentinel
        h.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_gate_off_keeps_todays_behaviour(self):
        proxy, backend = _proxy(None)
        resp = await proxy.handle_request(_request("/api/delete", "DELETE"))
        assert resp.status_code == 200
        backend.request.assert_called_once()


# ── Where the hash comes from, and a broken one fails closed ────────────


class TestHashSource:
    @pytest.mark.asyncio
    async def test_environment_wins_over_config(self, monkeypatch):
        monkeypatch.setenv(ENV_VAR, _sha(TOKEN))
        proxy, backend = _proxy(_sha(OTHER))
        refused = await proxy.handle_request(_request("/api/delete", "DELETE", token=OTHER))
        assert refused.status_code == 403
        allowed = await proxy.handle_request(_request("/api/delete", "DELETE", token=TOKEN))
        assert allowed.status_code == 200

    @pytest.mark.asyncio
    async def test_uppercase_hash_is_accepted(self):
        proxy, _ = _proxy(_sha(TOKEN).upper())
        resp = await proxy.handle_request(_request("/api/delete", "DELETE", token=TOKEN))
        assert resp.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["not-a-hash", "abc123", " "])
    async def test_malformed_hash_refuses_management_but_not_reads(self, bad):
        proxy, backend = _proxy(bad)
        resp = await proxy.handle_request(_request("/api/delete", "DELETE", token=TOKEN))
        assert resp.status_code == 503
        assert "misconfigured" in _error(resp)
        backend.request.assert_not_called()
        ok = await proxy.handle_request(_request("/api/tags", "GET"))
        assert ok.status_code == 200

    @pytest.mark.asyncio
    async def test_empty_environment_variable_fails_closed(self, monkeypatch):
        monkeypatch.setenv(ENV_VAR, "")
        proxy, backend = _proxy(None)
        resp = await proxy.handle_request(_request("/api/delete", "DELETE", token=TOKEN))
        assert resp.status_code == 503
        backend.request.assert_not_called()


# ── Path matching on its own ─────────────────────────────────────────────


class TestPathMatching:
    @pytest.mark.parametrize(
        "path", ["/api/delete", "/api/pull/", "/api/blobs/sha256:x", "/api/%2563opy"],
    )
    def test_management(self, path):
        assert is_management_path(path)

    @pytest.mark.parametrize(
        "path", ["/api/tags", "/api/show", "/api/chat", "/api/pulls", "/v1/models", "/"],
    )
    def test_not_management(self, path):
        assert not is_management_path(path)


# ── What the operator can see ────────────────────────────────────────────


class TestStatusAndValidate:
    def test_status_counts_refusals(self):
        gate = ManagementGate.from_config(_config(_sha(TOKEN)).auth)
        assert gate.status()["state"] == "on"
        assert gate.status()["source"] == "config"
        gate.check(_request("/api/delete", "DELETE"))
        gate.check(_request("/api/delete", "DELETE", token=OTHER))
        assert gate.status()["refused"] == 2

    def test_broker_status_carries_the_gate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audit_path = os.path.join(tmpdir, "bastion-audit.jsonl")
            with (
                patch("bastion.paths.audit_log_path", return_value=audit_path),
                patch("bastion.server.query_gpu_status", AsyncMock(return_value=GPUStatus())),
                TestClient(create_app(_config(_sha(TOKEN)))) as client,
            ):
                body = client.get("/broker/status").json()
        assert body["management_gate"]["state"] == "on"
        assert TOKEN not in str(body)

    def test_validate_warns_when_off(self):
        result = check_management_gate(_config(None))
        assert result.status == CheckStatus.WARN
        assert "every local process" in result.message

    def test_validate_fails_when_misconfigured(self):
        assert check_management_gate(_config("nope")).status == CheckStatus.FAIL

    def test_validate_passes_when_on(self, monkeypatch):
        monkeypatch.setenv(ENV_VAR, _sha(TOKEN))
        result = check_management_gate(_config(None))
        assert result.status == CheckStatus.PASS
        assert ENV_VAR in result.message
