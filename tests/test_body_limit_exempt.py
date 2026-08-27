"""ESTATE finding 1: local model-import uploads must pass through the broker.

Importing a multi-GB GGUF runs ``ollama create``, which PUTs the blob to
``/api/blobs/sha256:…``. BASTION's request-body cap used to reject that upload
with 413, forcing operators to stop the broker for every import. These paths
are now exempt from the cap, and PUT uploads are *streamed* straight through
instead of buffered — so the broker never spikes RSS by gigabytes (an OOM on
the very process meant to keep the host alive).
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from bastion.models import BrokerConfig, ProxyConfig
from bastion.proxy import OllamaProxy


def _make_request(
    path: str, method: str, body: bytes = b"", *, headers: dict | None = None,
) -> MagicMock:
    req = MagicMock()
    req.url.path = path
    req.method = method
    req.body = AsyncMock(return_value=body)
    req.headers = headers or {"user-agent": "test-client/1.0"}

    async def _stream():
        if body:
            yield body

    # side_effect=callable → each call returns a fresh async generator
    req.stream = MagicMock(side_effect=_stream)
    return req


async def _collect(resp) -> bytes:
    chunks: list[bytes] = []
    async for c in resp.body_iterator:
        chunks.append(c if isinstance(c, bytes) else c.encode())
    return b"".join(chunks)


class TestBodyLimitExemptConfig:
    def test_default_exempt_paths(self) -> None:
        cfg = ProxyConfig()
        assert cfg.body_limit_exempt_paths == {"/api/blobs", "/api/create"}

    def test_is_body_exempt_prefix_match(self) -> None:
        proxy = OllamaProxy(BrokerConfig())
        assert proxy._is_body_exempt("/api/blobs/sha256:abc123") is True
        assert proxy._is_body_exempt("/api/create") is True
        assert proxy._is_body_exempt("/api/generate") is False


class TestLargeBlobUploadStreams:
    @pytest.mark.asyncio
    async def test_large_blob_put_streams_not_413(self) -> None:
        """A blob PUT larger than the cap routes to the streaming-upload path,
        not the 413 branch, and never buffers the body."""
        cfg = BrokerConfig()
        cfg.proxy.max_request_body_bytes = 8  # tiny cap → any real blob exceeds it
        proxy = OllamaProxy(cfg)

        sentinel = object()
        proxy._stream_upload_passthrough = AsyncMock(return_value=sentinel)

        req = _make_request("/api/blobs/sha256:deadbeef", "PUT", b"x" * 1024)
        result = await proxy.handle_request(req)

        assert result is sentinel
        proxy._stream_upload_passthrough.assert_awaited_once()
        req.body.assert_not_awaited()  # body must NOT be read into memory

    @pytest.mark.asyncio
    async def test_stream_upload_forwards_request_stream(self) -> None:
        """_stream_upload_passthrough forwards request.stream() to the backend
        (chunked, not a buffered bytes body) and streams the response back."""
        proxy = OllamaProxy(BrokerConfig())

        class _FakeStream:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def aiter_bytes(self):
                yield b'{"status":"ok"}\n'

        captured: dict = {}

        def _stream(method, url, content, headers):
            captured.update(method=method, url=url, content=content)
            return _FakeStream()

        proxy._http = MagicMock()
        proxy._http.stream = MagicMock(side_effect=_stream)

        req = _make_request("/api/blobs/sha256:abc", "PUT", b"BLOBDATA")
        result = await proxy._stream_upload_passthrough(req, "/api/blobs/sha256:abc")
        out = await _collect(result)

        assert out == b'{"status":"ok"}\n'
        assert captured["method"] == "PUT"
        assert captured["url"].endswith("/api/blobs/sha256:abc")
        # forwarded body is the async stream, not the buffered bytes
        assert hasattr(captured["content"], "__aiter__")

    @pytest.mark.asyncio
    async def test_stream_upload_rejected_during_drain(self) -> None:
        """Blob sub-paths are not in the management set, so imports are refused
        mid-drain (matching _handle_passthrough)."""
        proxy = OllamaProxy(BrokerConfig())
        proxy._is_draining_fn = lambda: True

        req = _make_request("/api/blobs/sha256:abc", "PUT", b"BLOBDATA")
        result = await proxy._stream_upload_passthrough(req, "/api/blobs/sha256:abc")

        assert result.status_code == 503


class TestNonExemptStillCapped:
    @pytest.mark.asyncio
    async def test_large_generate_body_still_413(self) -> None:
        cfg = BrokerConfig()
        cfg.proxy.max_request_body_bytes = 8
        proxy = OllamaProxy(cfg)

        big = json.dumps({"model": "x", "prompt": "y" * 100}).encode()
        req = _make_request("/api/generate", "POST", big)
        result = await proxy.handle_request(req)

        assert result.status_code == 413

    @pytest.mark.asyncio
    async def test_create_body_exempt_from_cap(self) -> None:
        """POST /api/create with an over-cap body is exempt (not 413); it stays
        on the normal passthrough path."""
        cfg = BrokerConfig()
        cfg.proxy.max_request_body_bytes = 8
        proxy = OllamaProxy(cfg)
        proxy._handle_passthrough = AsyncMock(return_value=object())

        req = _make_request("/api/create", "POST", b"y" * 1024)
        result = await proxy.handle_request(req)

        assert getattr(result, "status_code", None) != 413
        proxy._handle_passthrough.assert_awaited_once()
