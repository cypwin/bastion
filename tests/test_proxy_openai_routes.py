"""The OpenAI routes are scheduled through their native twins.

``/v1/chat/completions``, ``/v1/completions`` and ``/v1/embeddings`` used to be
passthrough: no queue, no VRAM booking, no swap brake, no ``use_mmap`` or
``num_ctx``. These tests pin that each is now enqueued under its native path,
forwarded to Ollama with the same injected options as ``/api``, and answered
in the OpenAI shape — and that every other ``/v1`` inference call is counted.
"""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.responses import StreamingResponse

from bastion.models import BrokerConfig, ModelInfo, ProxyConfig, QueuedRequest
from bastion.proxy import OllamaProxy


def _request(path: str, body: dict | bytes | None = None, method: str = "POST") -> MagicMock:
    raw = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
    req = MagicMock()
    req.url.path = path
    req.method = method
    req.body = AsyncMock(return_value=raw)
    req.headers = {"user-agent": "OpenAI/Python 1.50.0"}
    req.headers = {**req.headers, "content-length": str(len(raw))}
    req.scope = {}
    return req


def _config(**proxy: object) -> BrokerConfig:
    return BrokerConfig(
        models={"qwen3:14b": ModelInfo(vram_gb=9.8, default_num_ctx=8192)},
        proxy=ProxyConfig(**proxy),
    )


class _Grants:
    """Records enqueued requests and grants each one at once."""

    def __init__(self) -> None:
        self.queued: list[QueuedRequest] = []
        self.done_calls = 0

    async def __call__(self, queued: QueuedRequest):
        self.queued.append(queued)
        event = asyncio.Event()
        event.set()

        def done() -> None:
            self.done_calls += 1

        return event, done, lambda: None


class _FakeStream:
    """Async context manager mimicking ``httpx.AsyncClient.stream()``."""

    def __init__(self, status_code: int = 200, chunks: list[bytes] | None = None) -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self._chunks = chunks or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aread(self) -> bytes:
        return b"".join(self._chunks)


def _native_ok(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload, request=httpx.Request("POST", "http://mock"))


def _answers(proxy: OllamaProxy, payload: dict) -> list[httpx.Request]:
    """Put a stand-in for Ollama behind ``proxy``; it lists the requests it gets."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    proxy._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return seen


async def _drain(resp: StreamingResponse) -> bytes:
    out = b""
    async for part in resp.body_iterator:
        out += part if isinstance(part, bytes) else part.encode()
    return out


def _events(raw: bytes) -> list[str]:
    return [b[len("data: "):] for b in raw.decode().split("\n\n") if b]


_CHAT = {"model": "qwen3:14b", "messages": [{"role": "user", "content": "hi"}]}


class TestChatCompletions:
    @pytest.mark.asyncio
    async def test_enqueued_under_the_native_path_with_injected_options(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        post = AsyncMock(return_value=_native_ok({
            "model": "qwen3:14b", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": "hello"},
            "prompt_eval_count": 3, "eval_count": 2,
        }))
        with patch.object(proxy._http, "post", post):
            resp = await proxy.handle_request(_request("/v1/chat/completions", _CHAT))

        (queued,) = grants.queued
        assert queued.model == "qwen3:14b"
        assert queued.endpoint == "/api/chat"
        url = post.call_args.args[0]
        assert url.endswith("/api/chat")
        sent = json.loads(post.call_args.kwargs["content"])
        assert sent["options"]["use_mmap"] is False
        assert sent["options"]["num_ctx"] == 8192  # the registry default, as on /api
        assert sent["stream"] is False

        assert resp.status_code == 200
        answer = json.loads(resp.body)
        assert answer["object"] == "chat.completion"
        assert answer["choices"][0]["message"]["content"] == "hello"
        assert answer["usage"]["total_tokens"] == 5
        assert grants.done_calls == 1

    @pytest.mark.asyncio
    async def test_client_options_extension_beats_the_injected_num_ctx(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        post = AsyncMock(return_value=_native_ok({"done": True, "message": {"content": ""}}))
        with patch.object(proxy._http, "post", post):
            await proxy.handle_request(_request(
                "/v1/chat/completions", {**_CHAT, "options": {"num_ctx": 32768}},
            ))
        sent = json.loads(post.call_args.kwargs["content"])
        assert sent["options"]["num_ctx"] == 32768
        assert sent["options"]["use_mmap"] is False

    @pytest.mark.asyncio
    async def test_streaming_answer_is_server_sent_events(self):
        grants = _Grants()
        records: list[dict] = []
        proxy = OllamaProxy(
            _config(), enqueue_fn=grants, record_fn=lambda **kw: records.append(kw),
        )
        chunks = [
            b'{"model":"qwen3:14b","message":{"content":"Hel"},"done":false}\n{"mod',
            b'el":"qwen3:14b","message":{"content":"lo"},"done":false}\n',
            b'{"model":"qwen3:14b","message":{"content":""},"done":true,'
            b'"done_reason":"stop","prompt_eval_count":4,"eval_count":2,'
            b'"eval_duration":1000000000}\n',
        ]
        proxy._http.stream = MagicMock(return_value=_FakeStream(200, chunks))
        resp = await proxy.handle_request(
            _request("/v1/chat/completions", {**_CHAT, "stream": True}),
        )
        assert isinstance(resp, StreamingResponse)
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert grants.done_calls == 0  # the slot is held until the last byte
        raw = await _drain(resp)

        events = _events(raw)
        assert events[-1] == "[DONE]"
        deltas = [json.loads(e)["choices"][0]["delta"] for e in events[:-1]]
        assert "".join(d.get("content", "") for d in deltas) == "Hello"
        assert grants.done_calls == 1

        sent = json.loads(proxy._http.stream.call_args.kwargs["content"])
        assert sent["stream"] is True
        assert sent["options"]["use_mmap"] is False
        # The tap read native token counts; /broker/recent shows the client path.
        (record,) = records
        assert record["endpoint"] == "/v1/chat/completions"
        assert record["eval_count"] == 2
        assert record["streaming"] is True

    @pytest.mark.asyncio
    async def test_upstream_error_on_a_stream_is_a_json_error_not_sse(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        proxy._http.stream = MagicMock(return_value=_FakeStream(
            404, [b'{"error":"model \\"nope\\" not found, try pulling it first"}'],
        ))
        resp = await proxy.handle_request(_request(
            "/v1/chat/completions", {**_CHAT, "model": "nope", "stream": True},
        ))
        assert resp.status_code == 404
        body = json.loads(resp.body)
        assert "not found" in body["error"]["message"]
        assert body["error"]["type"] == "invalid_request_error"
        assert grants.done_calls == 1

    @pytest.mark.asyncio
    async def test_upstream_error_without_stream_keeps_status_in_envelope(self):
        proxy = OllamaProxy(_config(), enqueue_fn=_Grants())
        err = httpx.Response(500, json={"error": "llama runner process has terminated"},
                             request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", AsyncMock(return_value=err)):
            resp = await proxy.handle_request(_request("/v1/chat/completions", _CHAT))
        assert resp.status_code == 500
        assert json.loads(resp.body)["error"]["message"] == "llama runner process has terminated"


class TestRefusalsSpeakOpenAI:
    @pytest.mark.asyncio
    async def test_untranslatable_request_is_a_400_before_enqueue(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        resp = await proxy.handle_request(_request("/v1/chat/completions", {**_CHAT, "n": 3}))
        assert resp.status_code == 400
        assert json.loads(resp.body)["error"]["param"] == "n"
        assert grants.queued == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw",
        [
            b'{"model": "\xc3"}',  # invalid UTF-8: json.loads raises UnicodeDecodeError
            json.dumps({**_CHAT, "stop": 5}).encode(),
            json.dumps({**_CHAT, "messages": [
                {"role": "user", "content": [{"type": "text", "text": 5}]},
            ]}).encode(),
        ],
    )
    async def test_malformed_body_is_a_400_never_a_500(self, raw):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        resp = await proxy.handle_request(_request("/v1/chat/completions", raw))
        assert resp.status_code == 400
        assert json.loads(resp.body)["error"]["type"] == "invalid_request_error"
        assert grants.queued == []

    @pytest.mark.asyncio
    async def test_upstream_non_object_json_is_a_502_envelope(self):
        proxy = OllamaProxy(_config(), enqueue_fn=_Grants())
        odd = httpx.Response(200, json=["not", "an", "object"],
                             request=httpx.Request("POST", "http://mock"))
        with patch.object(proxy._http, "post", AsyncMock(return_value=odd)):
            resp = await proxy.handle_request(_request("/v1/chat/completions", _CHAT))
        assert resp.status_code == 502
        assert json.loads(resp.body)["error"]["type"] == "api_error"

    @pytest.mark.asyncio
    async def test_invalid_json_is_a_400_envelope(self):
        proxy = OllamaProxy(_config(), enqueue_fn=_Grants())
        resp = await proxy.handle_request(_request("/v1/chat/completions", b"{nope"))
        assert resp.status_code == 400
        assert json.loads(resp.body)["error"]["type"] == "invalid_request_error"

    @pytest.mark.asyncio
    async def test_latch_shed_keeps_retry_after_and_names_the_reason(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        proxy._latch_retry_after_fn = lambda model: 4.0
        resp = await proxy.handle_request(_request("/v1/chat/completions", _CHAT))
        assert resp.status_code == 503
        assert int(resp.headers["Retry-After"]) >= 1
        error = json.loads(resp.body)["error"]
        assert error["code"] == "swap_brake_shed"
        assert "VRAM" in error["message"]
        assert grants.queued == []

    @pytest.mark.asyncio
    async def test_drain_is_a_503_envelope(self):
        async def draining(queued):
            raise RuntimeError("Draining — not accepting requests")

        proxy = OllamaProxy(_config(), enqueue_fn=draining)
        resp = await proxy.handle_request(_request("/v1/chat/completions", _CHAT))
        assert resp.status_code == 503
        assert json.loads(resp.body)["error"]["code"] == "draining"


class TestCompletionsAndEmbeddings:
    @pytest.mark.asyncio
    async def test_completions_go_through_api_generate(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        post = AsyncMock(return_value=_native_ok({
            "model": "qwen3:14b", "response": "!", "done": True, "done_reason": "stop",
        }))
        with patch.object(proxy._http, "post", post):
            resp = await proxy.handle_request(_request(
                "/v1/completions", {"model": "qwen3:14b", "prompt": "Hi"},
            ))
        assert grants.queued[0].endpoint == "/api/generate"
        assert post.call_args.args[0].endswith("/api/generate")
        assert json.loads(resp.body)["choices"][0]["text"] == "!"

    @pytest.mark.asyncio
    async def test_embeddings_go_through_api_embed_without_streaming(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        post = AsyncMock(return_value=_native_ok({
            "model": "qwen3:14b", "embeddings": [[0.1, 0.2]], "prompt_eval_count": 2,
        }))
        with patch.object(proxy._http, "post", post):
            resp = await proxy.handle_request(_request(
                "/v1/embeddings", {"model": "qwen3:14b", "input": "hello"},
            ))
        assert grants.queued[0].endpoint == "/api/embed"
        sent = json.loads(post.call_args.kwargs["content"])
        assert sent["options"]["use_mmap"] is False
        assert sent["options"]["num_ctx"] == 8192
        answer = json.loads(resp.body)
        assert answer["object"] == "list"
        assert answer["data"][0]["embedding"] == [0.1, 0.2]


class TestUnscheduledRoutes:
    @pytest.mark.asyncio
    async def test_model_listing_stays_passthrough_and_is_not_counted(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        seen = _answers(proxy, {"object": "list", "data": []})
        resp = await proxy.handle_request(_request("/v1/models", method="GET"))
        assert resp.status_code == 200
        assert (seen[0].method, seen[0].url.path) == ("GET", "/v1/models")
        assert grants.queued == []
        assert proxy.openai_routes_status()["unscheduled_requests"] == 0

    @pytest.mark.asyncio
    async def test_other_inference_paths_pass_through_counted_and_warned_once(self, caplog):
        grants = _Grants()
        proxy = OllamaProxy(_config(), enqueue_fn=grants)
        _answers(proxy, {"id": "msg_1"})
        with caplog.at_level(logging.WARNING, logger="bastion.proxy"):
            for _ in range(2):
                resp = await proxy.handle_request(_request("/v1/messages", {"model": "qwen3:14b"}))
        assert resp.status_code == 200
        assert grants.queued == []
        status = proxy.openai_routes_status()
        assert status["unscheduled_requests"] == 2
        assert status["unscheduled_by_path"] == {"/v1/messages": 2}
        assert "/v1/messages" in status["warning"]
        warned = [r for r in caplog.records if "/v1/messages" in r.getMessage()]
        assert len(warned) == 1

    @pytest.mark.asyncio
    async def test_refuse_policy_answers_503_without_forwarding(self):
        proxy = OllamaProxy(_config(openai_unscheduled="refuse"), enqueue_fn=_Grants())
        seen = _answers(proxy, {})
        resp = await proxy.handle_request(_request("/v1/responses", {"model": "qwen3:14b"}))
        # A permanent policy refusal: 403, which the OpenAI and Anthropic SDKs
        # do not retry (they retry every 503).
        assert resp.status_code == 403
        error = json.loads(resp.body)["error"]
        assert error["code"] == "unscheduled_route"
        assert "/v1/chat/completions" in error["message"]
        assert seen == []
        assert proxy.openai_routes_status()["refused_by_path"] == {"/v1/responses": 1}

    @pytest.mark.asyncio
    async def test_translation_off_restores_passthrough_and_counts_it(self):
        grants = _Grants()
        proxy = OllamaProxy(_config(openai_translation=False), enqueue_fn=grants)
        seen = _answers(proxy, {"id": "x"})
        await proxy.handle_request(_request("/v1/chat/completions", _CHAT))
        assert grants.queued == []
        assert seen[0].url.path == "/v1/chat/completions"
        status = proxy.openai_routes_status()
        assert status["translation"] is False
        assert status["unscheduled_by_path"] == {"/v1/chat/completions": 1}
        assert "translation is off" in status["warning"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("begun", [True, False], ids=["mid-answer", "before it"])
    async def test_an_answer_that_never_comes_has_a_reason(self, begun):
        """httpx's timeouts have no text, and the message ended after the colon."""
        async def pieces():
            yield b'data: {"type": "message_start"}\n\n'
            raise httpx.ReadTimeout("")

        def handler(request: httpx.Request) -> httpx.Response:
            if not begun:
                raise httpx.ReadTimeout("", request=request)
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=pieces(),
            )

        proxy = OllamaProxy(_config())
        proxy._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        resp = await proxy.handle_request(_request("/v1/messages", {"stream": True}))
        raw = await _drain(resp) if begun else bytes(resp.body)
        assert resp.status_code == (200 if begun else 504)
        error = json.loads(raw.decode().rpartition("data: ")[2])["error"]
        assert "proxy.inference_timeout_seconds" in error["message"]

    def test_quiet_status_has_no_warning(self):
        status = OllamaProxy(_config()).openai_routes_status()
        assert status["translation"] is True
        assert status["unscheduled_requests"] == 0
        assert status["warning"] is None

    @pytest.mark.asyncio
    async def test_distinct_unscheduled_paths_are_capped(self):
        proxy = OllamaProxy(_config(), enqueue_fn=_Grants())
        _answers(proxy, {})
        for i in range(100):
            await proxy.handle_request(_request(f"/v1/junk{i}", {}))
        status = proxy.openai_routes_status()
        assert status["unscheduled_requests"] == 100
        assert len(status["unscheduled_by_path"]) <= 33  # 32 named + "other"

    @pytest.mark.asyncio
    async def test_warn_once_still_holds_past_the_path_cap(self, caplog):
        proxy = OllamaProxy(_config(), enqueue_fn=_Grants())
        _answers(proxy, {})
        for i in range(32):
            await proxy.handle_request(_request(f"/v1/junk{i}", {}))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="bastion.proxy"):
            for _ in range(50):
                await proxy.handle_request(_request("/v1/messages", {}))
        warned = [r for r in caplog.records if "Unscheduled" in r.getMessage()]
        assert len(warned) == 1

    @pytest.mark.asyncio
    async def test_refusal_with_translation_off_does_not_point_back_at_itself(self):
        proxy = OllamaProxy(
            _config(openai_translation=False, openai_unscheduled="refuse"),
            enqueue_fn=_Grants(),
        )
        resp = await proxy.handle_request(_request("/v1/chat/completions", _CHAT))
        assert resp.status_code == 403
        message = json.loads(resp.body)["error"]["message"]
        assert "use /v1/chat/completions" not in message
        assert "openai_translation" in message
        warning = proxy.openai_routes_status()["warning"]
        assert "refused" in warning
        assert "bypasses" not in warning

    def test_model_listing_stays_open_during_a_drain(self):
        assert "/v1/models" in ProxyConfig().passthrough_endpoints


class TestDroppedFieldsAreNamed:
    @pytest.mark.asyncio
    async def test_each_dropped_field_is_named_once(self, caplog):
        proxy = OllamaProxy(_config())
        proxy._handle_scheduled = AsyncMock(return_value=MagicMock())
        body = {"model": "qwen3:14b", "messages": [], "logit_bias": {"1": 1}}
        with caplog.at_level("WARNING", logger="bastion.proxy"):
            for _ in range(3):
                await proxy.handle_request(_request("/v1/chat/completions", body))
            await proxy.handle_request(
                _request("/v1/chat/completions", {**body, "grammar": "x"}),
            )
        named = [r.getMessage() for r in caplog.records if "not passed on" in r.getMessage()]
        assert len(named) == 2
        assert "logit_bias" in named[0] and "grammar" not in named[0]
        assert "grammar" in named[1] and "logit_bias" not in named[1]

    @pytest.mark.asyncio
    async def test_a_client_cannot_fill_the_log_or_the_memory(self, caplog):
        proxy = OllamaProxy(_config())
        proxy._handle_scheduled = AsyncMock(return_value=MagicMock())
        with caplog.at_level("WARNING", logger="bastion.proxy"):
            for n in range(500):
                await proxy.handle_request(_request("/v1/chat/completions", {
                    "model": "qwen3:14b", "messages": [], f"made_up_{n}": 1,
                }))
        assert len(caplog.records) <= 60

    @pytest.mark.asyncio
    async def test_a_long_name_is_cut_in_the_log_and_in_memory(self, caplog):
        proxy = OllamaProxy(_config())
        proxy._handle_scheduled = AsyncMock(return_value=MagicMock())
        with caplog.at_level("WARNING", logger="bastion.proxy"):
            for n in range(5):
                await proxy.handle_request(_request("/v1/chat/completions", {
                    "model": "qwen3:14b", "messages": [], f"{n}" + "x" * 100_000: 1,
                }))
        assert sum(len(field) for _path, field in proxy._dropped_named) <= 5 * 64
        assert max(len(r.getMessage()) for r in caplog.records) < 250


class TestModelManagementOverV1:
    """Ollama and llama-server only list models under these paths.

    A model server that loaded or deleted them here would let a client go around the
    management token, the queue and the memory budget.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/models/load"), ("POST", "/v1/models/unload"),
            ("POST", "/v1/models"), ("DELETE", "/v1/models"),
            ("DELETE", "/v1/models/qwen3:14b"), ("PUT", "/v1/models/qwen3:14b"),
        ],
    )
    @pytest.mark.parametrize("translation", [True, False])
    async def test_nothing_but_the_listing_gets_through(self, method, path, translation):
        proxy = OllamaProxy(_config(openai_translation=translation))
        seen = _answers(proxy, {})
        result = await proxy.handle_request(_request(path, {"model": "x"}, method=method))
        assert result.status_code == 403
        error = json.loads(result.body)["error"]
        assert error["code"] == "model_management"
        assert "/broker/preload" in error["message"]
        assert seen == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/v1/models", "/v1/models/qwen3:14b"])
    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    async def test_control_the_listing_still_does(self, path, method):
        proxy = OllamaProxy(_config())
        proxy._handle_passthrough = AsyncMock(return_value="passed on")
        assert await proxy.handle_request(_request(path, method=method)) == "passed on"


class TestBodiesThatAreNoObject:
    """A 500 looks like a broken broker, and the OpenAI SDK sends it again."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw", [b"[1, 2]", b'"text"', b"5", b"null", b"[" * 100_000, b"\xff\xfe"],
        ids=["list", "text", "number", "null", "deep", "not utf-8"],
    )
    @pytest.mark.parametrize("path", ["/api/chat", "/v1/chat/completions"])
    async def test_they_are_the_clients_mistake(self, path, raw):
        proxy = OllamaProxy(_config())
        proxy._http = MagicMock()
        result = await proxy.handle_request(_request(path, raw))
        assert result.status_code == 400
