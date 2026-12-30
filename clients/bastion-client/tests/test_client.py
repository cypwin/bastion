"""Tests for bastion-client package."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from bastion_client import (
    BastionClient,
    BastionError,
    IntentRequest,
    IntentResponse,
    SyncBastionClient,
    VRAMInfo,
)
from bastion_client.client import TIER_MAP

# ---------------------------------------------------------------------------
# TIER_MAP resolution
# ---------------------------------------------------------------------------


class TestTierMap:
    def test_the_names_are_those_of_the_broker(self) -> None:
        """Every name here is part of the package's interface, so there are no private ones."""
        assert set(TIER_MAP) == {"interactive", "agent", "pipeline", "background"}

    def test_agent_maps_to_agent(self) -> None:
        assert BastionClient._resolve_tier("agent") == "agent"

    def test_unknown_stage_defaults_to_agent(self) -> None:
        assert BastionClient._resolve_tier("unknown_thing") == "agent"

    def test_case_insensitive(self) -> None:
        assert BastionClient._resolve_tier("INTERACTIVE") == "interactive"
        assert BastionClient._resolve_tier("Pipeline") == "pipeline"

    def test_all_tier_map_entries_resolve(self) -> None:
        for stage, expected_tier in TIER_MAP.items():
            assert BastionClient._resolve_tier(stage) == expected_tier


# ---------------------------------------------------------------------------
# IntentRequest model
# ---------------------------------------------------------------------------


class TestIntentRequest:
    def test_profile_only(self) -> None:
        req = IntentRequest(profile="council_pipeline", client_id="test")
        assert req.profile == "council_pipeline"
        assert req.model_sequence is None

    def test_model_sequence_only(self) -> None:
        req = IntentRequest(model_sequence=["model_a", "model_b"])
        assert req.model_sequence == ["model_a", "model_b"]
        assert req.profile is None

    def test_defaults(self) -> None:
        req = IntentRequest()
        assert req.estimated_requests == 10
        assert req.client_id == "anonymous"

    def test_exclude_none(self) -> None:
        req = IntentRequest(profile="test")
        dumped = req.model_dump(exclude_none=True)
        assert "model_sequence" not in dumped
        assert dumped["profile"] == "test"


# ---------------------------------------------------------------------------
# BastionClient construction
# ---------------------------------------------------------------------------


class TestBastionClientInit:
    def test_default_url(self) -> None:
        client = BastionClient()
        assert client.base_url == "http://localhost:11434"
        assert client.default_tier == "agent"

    def test_custom_url_and_tier(self) -> None:
        client = BastionClient(
            base_url="http://gpu-box:11434/",
            default_tier="interactive",
        )
        assert client.base_url == "http://gpu-box:11434"
        assert client.default_tier == "interactive"

    def test_default_tier_is_resolved_like_any_other(self) -> None:
        client = BastionClient(default_tier="Interactive")
        assert client.default_tier == "interactive"


# ---------------------------------------------------------------------------
# Priority header injection
# ---------------------------------------------------------------------------


class TestPriorityHeaderInjection:
    @pytest.mark.asyncio
    async def test_infer_injects_default_tier(self) -> None:
        """infer() should inject X-Broker-Priority with the resolved default tier."""
        client = BastionClient(default_tier="pipeline")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "model": "test-model",
            "response": "hello",
            "done": True,
        }

        # infer() calls _request_with_retry which uses _client.request(method, url, ...)
        client._client.request = AsyncMock(return_value=mock_response)

        result = await client.infer("test-model", "hello")

        call_kwargs = client._client.request.call_args
        headers = call_kwargs.kwargs.get("headers", {})
        assert headers["X-Broker-Priority"] == "pipeline"
        assert result["response"] == "hello"

    @pytest.mark.asyncio
    async def test_infer_tier_override(self) -> None:
        """Explicit tier param should override default."""
        client = BastionClient(default_tier="agent")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "model": "test-model",
            "response": "hi",
            "done": True,
        }

        client._client.request = AsyncMock(return_value=mock_response)

        await client.infer("test-model", "test", tier="interactive")

        call_kwargs = client._client.request.call_args
        headers = call_kwargs.kwargs.get("headers", {})
        assert headers["X-Broker-Priority"] == "interactive"

    @pytest.mark.asyncio
    async def test_infer_sends_the_tier_in_the_brokers_own_spelling(self) -> None:
        client = BastionClient(default_tier="agent")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"model": "m", "response": "", "done": True}

        client._client.request = AsyncMock(return_value=mock_response)

        await client.infer("m", "test", tier="Interactive")

        call_kwargs = client._client.request.call_args
        headers = call_kwargs.kwargs.get("headers", {})
        assert headers["X-Broker-Priority"] == "interactive"

    @pytest.mark.asyncio
    async def test_infer_passes_model_and_prompt(self) -> None:
        """infer() should include model and prompt in the request body."""
        client = BastionClient()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "model": "qwen3:14b",
            "response": "output",
            "done": True,
        }

        client._client.request = AsyncMock(return_value=mock_response)

        await client.infer("qwen3:14b", "What is 2+2?")

        call_kwargs = client._client.request.call_args
        body = call_kwargs.kwargs.get("json", {})
        assert body["model"] == "qwen3:14b"
        assert body["prompt"] == "What is 2+2?"
        assert body["stream"] is False


# ---------------------------------------------------------------------------
# declare_intent
# ---------------------------------------------------------------------------


class TestDeclareIntent:
    @pytest.mark.asyncio
    async def test_declare_with_profile(self) -> None:
        client = BastionClient()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "intent_id": "abc123",
            "model_sequence": ["model_a", "model_b"],
            "resolved_priority": "interactive",
            "estimated_requests": 10,
            "status": "registered",
        }

        client._client.post = AsyncMock(return_value=mock_response)

        result = await client.declare_intent(profile="council_pipeline")

        assert isinstance(result, IntentResponse)
        assert result.intent_id == "abc123"
        assert result.resolved_priority == "interactive"
        assert result.status == "registered"

        call_kwargs = client._client.post.call_args
        assert call_kwargs.args[0] == "/broker/intent"

    @pytest.mark.asyncio
    async def test_declare_with_ad_hoc_sequence(self) -> None:
        client = BastionClient()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "intent_id": "xyz789",
            "model_sequence": ["model_x"],
            "resolved_priority": "agent",
            "estimated_requests": 5,
            "status": "registered",
        }

        client._client.post = AsyncMock(return_value=mock_response)

        result = await client.declare_intent(
            model_sequence=["model_x"],
            estimated_requests=5,
        )

        assert result.intent_id == "xyz789"
        assert result.estimated_requests == 5


# ---------------------------------------------------------------------------
# check_vram
# ---------------------------------------------------------------------------


class TestCheckVRAM:
    @pytest.mark.asyncio
    async def test_check_vram_parses_status(self) -> None:
        client = BastionClient()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "gpu": {
                "vram_used_mb": 18432,
                "vram_free_mb": 14336,
                "vram_total_mb": 32768,
                "temperature_c": 65,
            },
            "loaded_models": [
                {"name": "qwen3:14b", "vram_gb": 9.3},
                {"name": "nomic-embed-text", "vram_gb": 0.4},
            ],
        }

        client._client.get = AsyncMock(return_value=mock_response)

        vram = await client.check_vram()

        assert isinstance(vram, VRAMInfo)
        assert vram.total_vram_gb == 32768 / 1024
        assert vram.used_vram_gb == 18432 / 1024
        assert vram.free_vram_gb == 14336 / 1024
        assert "qwen3:14b" in vram.loaded_models
        assert "nomic-embed-text" in vram.loaded_models
        assert vram.utilization_pct > 0

    @pytest.mark.asyncio
    async def test_check_vram_without_figures_does_not_report_an_empty_card(self) -> None:
        client = BastionClient()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "gpu": {},
            "loaded_models": [],
        }

        client._client.get = AsyncMock(return_value=mock_response)

        vram = await client.check_vram()

        assert vram.total_vram_gb is None
        assert vram.utilization_pct is None
        assert vram.loaded_models == []


# ---------------------------------------------------------------------------
# Context manager
# ---------------------------------------------------------------------------


class TestContextManager:
    @pytest.mark.asyncio
    async def test_context_manager_closes_client(self) -> None:
        async with BastionClient() as client:
            assert client._client is not None
        # After exiting, the client should be closed
        assert client._client.is_closed


# ---------------------------------------------------------------------------
# Refusals, answered by a real server on a real port
# ---------------------------------------------------------------------------

Answer = tuple[int, dict[str, object], dict[str, str]]

FINE: Answer = (200, {"model": "m", "response": "hello", "done": True}, {})


@contextmanager
def _broker_that_answers(*script: Answer) -> Iterator[tuple[str, list[float]]]:
    """Give the answers of *script* one after the other; also when each was asked for."""
    left = list(script)
    asked: list[float] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 — the base class names it
            asked.append(time.monotonic())
            self.rfile.read(int(self.headers["Content-Length"]))
            status, body, headers = left.pop(0)
            payload = json.dumps(body).encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", asked
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _too_hot(retry_after: str) -> Answer:
    body: dict[str, object] = {"error": "GPU at 91 C, limit 83 C", "reason_code": "gpu_unsafe"}
    return 503, body, {"Retry-After": retry_after}


class TestRefusals:
    def test_it_waits_as_long_as_the_broker_asks(self) -> None:
        with (
            _broker_that_answers(_too_hot("1"), FINE) as (url, asked),
            SyncBastionClient(base_url=url, retry_delay=0) as client,
        ):
            assert client.infer("m", "hi")["response"] == "hello"
        assert asked[1] - asked[0] >= 1.0

    def test_the_error_says_what_the_broker_said(self) -> None:
        with (
            _broker_that_answers(_too_hot("0"), _too_hot("0")) as (url, asked),
            SyncBastionClient(base_url=url, max_retries=2, retry_delay=0) as client,
            pytest.raises(BastionError, match="GPU at 91 C, limit 83 C") as refused,
        ):
            client.infer("m", "hi")
        assert (refused.value.status_code, refused.value.reason_code) == (503, "gpu_unsafe")
        assert len(asked) == 2

    def test_a_wait_longer_than_the_timeout_is_left_to_the_caller(self) -> None:
        with (
            _broker_that_answers(_too_hot("900")) as (url, asked),
            SyncBastionClient(base_url=url, timeout=30) as client,
            pytest.raises(BastionError) as refused,
        ):
            client.infer("m", "hi")
        assert refused.value.retry_after == 900
        assert len(asked) == 1

    @pytest.mark.parametrize("reason", ["vram_budget_exceeded", "swap_brake_shed"])
    def test_a_model_the_broker_wont_load_is_not_asked_for_again(self, reason: str) -> None:
        no_room: Answer = (503, {"error": "no room", "reason_code": reason}, {"Retry-After": "1"})
        with (
            _broker_that_answers(no_room, FINE) as (url, asked),
            SyncBastionClient(base_url=url, retry_delay=0) as client,
            pytest.raises(BastionError, match="no room") as refused,
        ):
            client.infer("m", "hi")
        assert refused.value.retry_after == 1
        assert len(asked) == 1

    def test_without_a_time_limit_it_waits_too(self) -> None:
        with (
            _broker_that_answers(_too_hot("1"), FINE) as (url, asked),
            SyncBastionClient(base_url=url, timeout=None, retry_delay=0) as client,
        ):
            assert client.infer("m", "hi")["response"] == "hello"
        assert asked[1] - asked[0] >= 1.0

    def test_code_that_catches_the_httpx_error_still_does(self) -> None:
        missing: Answer = (404, {"error": "model 'm' not found"}, {})
        with (
            _broker_that_answers(missing) as (url, _),
            SyncBastionClient(base_url=url) as client,
            pytest.raises(httpx.HTTPStatusError, match="model 'm' not found") as refused,
        ):
            client.infer("m", "hi")
        assert refused.value.response.status_code == 404

    def test_an_answer_that_is_not_json_still_gives_an_error(self) -> None:
        """A web server in front of the broker answers with a page of its own."""
        response = httpx.Response(
            502, text="<html>oops</html>", request=httpx.Request("POST", "http://x/api/chat"),
        )
        error = BastionError(response)
        assert str(error) == "502: Bad Gateway"
        assert (error.reason_code, error.retry_after) == (None, None)


# ---------------------------------------------------------------------------
# What is sent again, and what is not: a real server on a real port
# ---------------------------------------------------------------------------


@contextmanager
def _broker(
    *answers: tuple[int, str], takes: float = 0.0,
) -> Iterator[tuple[str, list[str]]]:
    """Give *answers*, one after the other; also gives the paths asked for."""
    asked: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - the base class names it
            self.rfile.read(int(self.headers["Content-Length"]))
            asked.append(self.path)
            time.sleep(takes)
            status, body = answers[min(len(asked), len(answers)) - 1]
            with suppress(OSError):  # nobody may have waited
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", asked
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class TestWhatIsSentAgain:
    def test_not_a_request_whose_answer_took_too_long(self) -> None:
        """The broker is still at work on it, and would do the same work again."""
        with (
            _broker((200, "{}"), takes=0.6) as (url, asked),
            SyncBastionClient(base_url=url, timeout=0.2, retry_delay=0) as client,
            pytest.raises(httpx.ReadTimeout),
        ):
            client.infer("m", "hi")
        assert asked == ["/api/generate"]

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (502, '{"error": "Ollama backend unavailable: "}'),
            (504, '{"error": "Ollama sent nothing", "reason_code": "inference_timeout"}'),
            # A proxy in front of the broker that tired of waiting. The model runs on.
            (504, "<html><head><title>504 Gateway Time-out</title></head></html>"),
            (504, '{"message": "The upstream server is timing out"}'),
            (504, '{"statusCode": 504, "error": "Gateway Timeout"}'),
            (504, '{"error": {"message": "timeout", "code": 504}}'),
            (504, '"Gateway Timeout"'),
            (504, ""),
        ],
    )
    def test_not_a_request_the_model_may_have_worked_on(self, status: int, body: str) -> None:
        with (
            _broker((status, body)) as (url, asked),
            SyncBastionClient(base_url=url, retry_delay=0) as client,
            pytest.raises(httpx.HTTPStatusError) as failed,
        ):
            client.infer("m", "hi")
        assert failed.value.response.status_code == status
        assert asked == ["/api/generate"]

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (503, '{"error": "Broker queue full"}'),
            (503, "<html><head><title>503 Service Unavailable</title></head></html>"),
            (504, '{"error": "Request timed out waiting in scheduler queue. No room on the card"}'),
            (504, '{"error": "Request swept from scheduler queue after staleness TTL"}'),
        ],
    )
    def test_a_request_that_never_got_past_the_queue(self, status: int, body: str) -> None:
        with (
            _broker((status, body), (200, '{"response": "hello"}')) as (url, asked),
            SyncBastionClient(base_url=url, retry_delay=0) as client,
        ):
            assert client.infer("m", "hi")["response"] == "hello"
        assert len(asked) == 2

    def test_a_request_that_found_nobody_listening(self) -> None:
        """A broker that restarts is away for a moment."""
        with _broker((200, "{}")) as (url, _):
            pass  # the port was free a moment ago, and nothing listens there now
        with (
            SyncBastionClient(base_url=url, max_retries=2, retry_delay=0.3) as client,
            pytest.raises(httpx.ConnectError),
        ):
            started = time.monotonic()
            client.infer("m", "hi")
        assert time.monotonic() - started >= 0.3, "it waited and tried a second time"
