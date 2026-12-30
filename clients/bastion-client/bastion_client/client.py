"""BASTION client library.

Provides typed methods for interacting with BASTION's broker API:
- declare_intent(): Record which models a run will use (nothing is loaded or reserved)
- infer(): Submit inference requests with automatic priority injection
- chat(): Convenience wrapper for Ollama's /api/chat endpoint
- embed(): Convenience wrapper for Ollama's /api/embed endpoint
- check_vram(): Query GPU/VRAM status
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import httpx

from bastion_client.errors import BastionError
from bastion_client.models import IntentRequest, IntentResponse, VRAMInfo

logger = logging.getLogger(__name__)

# The priority tiers that BASTION knows
TIER_MAP: dict[str, str] = {
    "interactive": "interactive",
    "agent": "agent",
    "pipeline": "pipeline",
    "background": "background",
}

# HTTP status codes that trigger retry. Not 502: Ollama may have worked on that
# request already, and a second one would make the card do the same work again.
_RETRYABLE_STATUS_CODES: set[int] = {503, 504}

# Longer than the broker may take by default: 300 s in its queue, 10 s to reach
# Ollama and 300 s for the answer. A client that gives up sooner leaves work running
# that nobody waits for.
_DEFAULT_TIMEOUT_SECONDS = 660.0


def _model_may_have_run(resp: httpx.Response) -> bool:
    """True for every 504 but the broker's own for a request it gave up in its queue.

    Any other 504 means that the model ran up to the broker's limit, or that a reverse
    proxy stopped waiting while the model may still be at work. Proxies send all kinds of
    bodies, some with an "error" of their own, so only the broker's words count.
    """
    if resp.status_code != 504:
        return False
    try:
        body = resp.json()
    except ValueError:
        return True
    error = body.get("error") if isinstance(body, dict) else None
    return not (isinstance(error, str) and "scheduler queue" in error)

# Refusals to load the model at all. The first holds for good. With the second the broker
# keeps a model out for a while, by default two minutes: it is too large, models that stay
# loaded leave no room for it, or somebody unloaded it by force. A client that slept that
# long without a word would seem to hang, so the caller decides.
_FINAL_REASONS: set[str] = {"vram_budget_exceeded", "swap_brake_shed"}


def _raise_if_refused(resp: httpx.Response) -> None:
    """Raise ``BastionError`` for anything but a success."""
    if not resp.is_success:
        raise BastionError(resp)


class BastionClient:
    """Async client for BASTION GPU/LLM broker.

    Wraps BASTION's HTTP API with typed methods and automatic
    X-Broker-Priority header injection.

    Usage:
        async with BastionClient() as client:
            result = await client.infer("qwen3:8b", "Hello", tier="interactive")
            reply = await client.chat("qwen3:8b", [{"role": "user", "content": "Hi"}])
            vectors = await client.embed("nomic-embed-text", "Hello world")

    Args:
        base_url: Where BASTION listens.
        default_tier: Tier for a request that names none: "interactive", "agent",
            "pipeline" or "background".
        timeout: Seconds to wait for an answer; None sets no limit.
        max_retries: How often a request is sent at most.
        retry_delay: Seconds before the second try; each further wait is twice as long.
        api_key: The broker's key. A broker on another machine always asks for one.
        admin_url: Where /broker/* is, if BASTION runs with an admin port of its own.
    """

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        default_tier: str = "agent",
        timeout: float | None = _DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        api_key: str | None = None,
        admin_url: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.admin_url = (admin_url or "").rstrip("/")
        self.default_tier = self._resolve_tier(default_tier)
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            # The broker is not behind the web proxy the environment may name.
            trust_env=False,
            timeout=httpx.Timeout(timeout, connect=10.0),
            headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
        )

    @staticmethod
    def _resolve_tier(tier: str) -> str:
        """The tier by that name, or ``agent`` when BASTION has none by it."""
        return TIER_MAP.get(tier.lower(), "agent")

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Execute an HTTP request with exponential backoff retry.

        Only a request that no model has worked on is sent again: when the
        broker could not be reached, on HTTP 503, and on the broker's own 504
        for a request that waited too long in its queue. Uses exponential backoff:
        delay * 2^attempt, or the broker's own Retry-After when that is longer.
        A refusal to load the model is raised at once, and so is one whose Retry-After
        is longer than the client's timeout.
        """
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            backoff = self.retry_delay * (2 ** attempt)
            try:
                resp = await self._client.request(
                    method, url, json=json, headers=headers,
                )
                if (
                    resp.status_code not in _RETRYABLE_STATUS_CODES
                    or _model_may_have_run(resp)
                ):
                    return resp
                refusal = BastionError(resp)
                last_exc = refusal
                wait = refusal.retry_after or 0
                too_long = self.timeout is not None and wait > self.timeout
                if refusal.reason_code in _FINAL_REASONS or too_long:
                    break
                backoff = max(backoff, wait)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                last_exc = exc

            if attempt < self.max_retries - 1:
                logger.warning(
                    "Request to %s failed (attempt %d/%d), retrying in %.1fs: %s",
                    url, attempt + 1, self.max_retries, backoff, last_exc,
                )
                await asyncio.sleep(backoff)

        raise last_exc  # type: ignore[misc]

    def _admin(self, path: str) -> str:
        """Where a /broker path is: on the admin port if there is one, else beside /api."""
        return f"{self.admin_url}{path}"

    async def declare_intent(
        self,
        *,
        profile: str | None = None,
        model_sequence: list[str] | None = None,
        estimated_requests: int = 10,
        client_id: str = "bastion_client",
    ) -> IntentResponse:
        """Record which models a run will use, for whoever looks at ``/broker/intents``.

        The broker loads and reserves nothing for it. The requests of this client keep
        the priority of their ``tier``: it is sent with each one, and wins.

        ``model_sequence=["llama3.1:8b"]`` works with every broker. A ``profile`` has to
        stand in the broker's config; without it the broker answers 404.
        """
        req = IntentRequest(
            profile=profile,
            model_sequence=model_sequence,
            estimated_requests=estimated_requests,
            client_id=client_id,
        )
        resp = await self._client.post(
            self._admin("/broker/intent"),
            json=req.model_dump(exclude_none=True),
        )
        _raise_if_refused(resp)
        return IntentResponse(**resp.json())

    async def infer(
        self,
        model: str,
        prompt: str,
        *,
        tier: str | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Submit an inference request with automatic priority injection."""
        if stream:
            raise ValueError(
                "Streaming not supported by BastionClient. "
                "Use stream=False or the raw httpx client."
            )
        resolved_tier = self._resolve_tier(tier) if tier else self.default_tier
        headers = {"X-Broker-Priority": resolved_tier}

        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": stream,
            **kwargs,
        }

        resp = await self._request_with_retry(
            "POST", "/api/generate", json=body, headers=headers,
        )
        _raise_if_refused(resp)
        return resp.json()

    async def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        tier: str | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Send a chat completion request via Ollama's /api/chat endpoint.

        Args:
            model: Model name (e.g. "qwen3:8b").
            messages: List of message dicts with "role" and "content" keys.
            tier: Priority tier override (resolved via TIER_MAP).
            stream: Whether to stream the response (default False).
            **kwargs: Additional Ollama chat parameters.

        Returns:
            Parsed JSON response from Ollama.
        """
        if stream:
            raise ValueError(
                "Streaming not supported by BastionClient. "
                "Use stream=False or the raw httpx client."
            )
        resolved_tier = self._resolve_tier(tier) if tier else self.default_tier
        headers = {"X-Broker-Priority": resolved_tier}

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
            **kwargs,
        }

        resp = await self._request_with_retry(
            "POST", "/api/chat", json=body, headers=headers,
        )
        _raise_if_refused(resp)
        return resp.json()

    async def embed(
        self,
        model: str,
        input: str | list[str],
        *,
        tier: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Generate embeddings via Ollama's /api/embed endpoint.

        Args:
            model: Embedding model name (e.g. "nomic-embed-text").
            input: Text or list of texts to embed.
            tier: Priority tier override (resolved via TIER_MAP).
            **kwargs: Additional Ollama embed parameters.

        Returns:
            Parsed JSON response containing embedding vectors.
        """
        resolved_tier = self._resolve_tier(tier) if tier else self.default_tier
        headers = {"X-Broker-Priority": resolved_tier}

        body: dict[str, Any] = {
            "model": model,
            "input": input,
            **kwargs,
        }

        resp = await self._request_with_retry(
            "POST", "/api/embed", json=body, headers=headers,
        )
        _raise_if_refused(resp)
        return resp.json()

    async def check_vram(self) -> VRAMInfo:
        """Query BASTION for current VRAM status.

        Look at ``gpu_state`` first: ``unknown`` means that the card can't be read. A
        figure that the broker does not have is None.
        """
        resp = await self._client.get(self._admin("/broker/status"))
        _raise_if_refused(resp)
        data = resp.json()

        gpu = data.get("gpu", {})
        loaded = data.get("loaded_models", [])

        def in_gb(field: str) -> float | None:
            megabytes = gpu.get(field)
            return None if megabytes is None else megabytes / 1024

        total, used = in_gb("vram_total_mb"), in_gb("vram_used_mb")
        return VRAMInfo(
            gpu_state=data.get("gpu_state"),
            total_vram_gb=total,
            used_vram_gb=used,
            free_vram_gb=in_gb("vram_free_mb"),
            loaded_models=[m.get("name", "") for m in loaded],
            utilization_pct=used / total * 100 if total and used is not None else None,
        )

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def __aenter__(self) -> BastionClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


class SyncBastionClient:
    """Synchronous wrapper around BastionClient.

    Provides the same API as BastionClient but blocks on each call.
    Uses a dedicated event loop running in a background thread to
    avoid conflicts with any existing event loop in the caller's thread.

    Usage:
        with SyncBastionClient() as client:
            result = client.infer("qwen3:8b", "Hello")
            reply = client.chat("qwen3:8b", [{"role": "user", "content": "Hi"}])
    """

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        default_tier: str = "agent",
        timeout: float | None = _DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        api_key: str | None = None,
        admin_url: str | None = None,
    ) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._closed = False
        self._async_client = BastionClient(
            base_url=base_url,
            default_tier=default_tier,
            timeout=timeout,
            max_retries=max_retries,
            retry_delay=retry_delay,
            api_key=api_key,
            admin_url=admin_url,
        )

    def _run(self, coro: Any) -> Any:
        """Submit a coroutine to the background loop and wait for the result."""
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result()

    def declare_intent(
        self,
        *,
        profile: str | None = None,
        model_sequence: list[str] | None = None,
        estimated_requests: int = 10,
        client_id: str = "bastion_client",
    ) -> IntentResponse:
        """Record which models a run will use; see :meth:`BastionClient.declare_intent`."""
        return self._run(
            self._async_client.declare_intent(
                profile=profile,
                model_sequence=model_sequence,
                estimated_requests=estimated_requests,
                client_id=client_id,
            )
        )

    def infer(
        self,
        model: str,
        prompt: str,
        *,
        tier: str | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Submit an inference request with automatic priority injection."""
        return self._run(
            self._async_client.infer(model, prompt, tier=tier, stream=stream, **kwargs)
        )

    def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        tier: str | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Send a chat completion request via Ollama's /api/chat endpoint."""
        return self._run(
            self._async_client.chat(model, messages, tier=tier, stream=stream, **kwargs)
        )

    def embed(
        self,
        model: str,
        input: str | list[str],
        *,
        tier: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Generate embeddings via Ollama's /api/embed endpoint."""
        return self._run(
            self._async_client.embed(model, input, tier=tier, **kwargs)
        )

    def check_vram(self) -> VRAMInfo:
        """Query BASTION for current VRAM status."""
        return self._run(self._async_client.check_vram())

    def close(self) -> None:
        """Close the underlying async client and shut down the event loop."""
        if self._closed:
            return
        self._closed = True
        self._run(self._async_client.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5.0)
        self._loop.close()

    def __enter__(self) -> SyncBastionClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
