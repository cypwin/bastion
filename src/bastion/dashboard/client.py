"""Async HTTP client for BASTION's admin API."""
from __future__ import annotations

import logging
from typing import Any

import httpx

from bastion.hostproc import clean_name
from bastion.management_gate import HEADER as MANAGEMENT_HEADER

logger = logging.getLogger(__name__)


# httpx quotes the whole header in this error, and the header is the key.
_KEY_CANNOT_BE_SENT = (
    "the key (--api-key, --api-key-file or BASTION_API_KEY) holds a character that can't be "
    "sent, such as a line end"
)


def plain(answer: Any) -> Any:
    """*answer* with every control character in its texts replaced by U+FFFD.

    An answer quotes names that clients chose, and any web page can be a client. Rich
    passes most control codes on, and a terminal obeys them. This is the one place that
    all of the broker's words come through.
    """
    if isinstance(answer, str):
        return answer if answer.isprintable() else clean_name(answer, len(answer))
    if isinstance(answer, dict):
        return {plain(key): plain(value) for key, value in answer.items()}
    if isinstance(answer, list):
        return [plain(value) for value in answer]
    return answer


def error_text(exc: Exception) -> str:
    """One line on why a call failed, in the broker's own words when it gave any.

    ``str()`` of an ``httpx.HTTPStatusError`` is a generic sentence with a link
    to an HTTP reference; the broker's body holds the actual reason.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        code = f"HTTP {exc.response.status_code}"
        try:
            body = plain(exc.response.json())
        except ValueError:
            return code
        reason = (body.get("detail") or body.get("error")) if isinstance(body, dict) else None
        return f"{reason} ({code})" if isinstance(reason, str) else code
    if isinstance(exc, httpx.LocalProtocolError):
        return _KEY_CANNOT_BE_SENT
    return str(exc) or type(exc).__name__


def describe_failure(exc: Exception) -> tuple[str, str]:
    """Name a failed poll: a short label, and the cause in words that say what to do.

    A broker that answers "no" is up. Calling that "no broker" would send people to
    restart a healthy one over a missing key.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 401:
            return "NO ACCESS", "the broker wants a key: --api-key-file or BASTION_API_KEY"
        if code in (403, 429):
            return "NO ACCESS", error_text(exc)
        if code == 404:
            return "NO BROKER", "something answers there, but it is not a BASTION broker"
        return "BROKER ERROR", error_text(exc)
    if isinstance(exc, httpx.LocalProtocolError):
        return "NO ACCESS", _KEY_CANNOT_BE_SENT
    if isinstance(exc, httpx.TimeoutException):
        return "NO BROKER", "timed out: something listens there but does not answer"
    if isinstance(exc, httpx.ConnectError):
        text = str(exc)
        if "refused" in text:
            return "NO BROKER", "connection refused: no broker is running there"
        if "Name or service" in text or "nodename" in text or "name resolution" in text:
            return "NO BROKER", "that host name is not known"
        return "NO BROKER", f"no broker could be reached: {text or 'no route'}"
    if isinstance(exc, httpx.HTTPError):
        return "NO BROKER", error_text(exc)
    if isinstance(exc, ValueError):  # the answer was not JSON, or had no state
        return "NO BROKER", "something answers there, but it is not a BASTION broker"
    return "NO BROKER", error_text(exc)


# A load or unload answers when it is done, which takes longer than a poll. The
# broker's own limit for a load is proxy.inference_timeout_seconds, 300 unless
# changed, plus the wait for its turn.
_MODEL_MOVE_TIMEOUT_SECONDS = 330.0


class BastionClient:
    """Async HTTP client for BASTION's admin API."""

    def __init__(
        self, base_url: str, api_key: str | None = None, proxy_url: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.proxy_url = (proxy_url or base_url).rstrip("/")
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.AsyncClient(trust_env=False, timeout=5.0, headers=headers)

    async def poll(self) -> dict[str, Any]:
        """Fetch /broker/status and return parsed JSON.

        Every broker sends its state. An answer without one raises, because nothing may be
        concluded from what it leaves out.
        """
        resp = await self._client.get(f"{self.base_url}/broker/status")
        resp.raise_for_status()
        answer = plain(resp.json())
        if not isinstance(answer, dict) or not isinstance(answer.get("state"), str):
            raise ValueError("no state in the answer")
        return answer

    async def close(self) -> None:
        await self._client.aclose()

    async def _get_safe(
        self,
        path: str,
        default: list | dict,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """GET an admin endpoint, returning ``default`` on any failure.

        The dashboard renders an empty panel either way, so failures are
        logged at DEBUG (endpoint + exception type) — the dashboard log is
        the only place an auth failure, 404, or network partition becomes
        distinguishable from genuinely empty data.
        """
        try:
            resp = await self._client.get(f"{self.base_url}{path}", params=params)
            resp.raise_for_status()
            return plain(resp.json())
        except Exception as e:
            logger.debug("GET %s failed: %s: %s", path, type(e).__name__, error_text(e))
            return default

    async def get_recent(self) -> list[dict]:
        """Fetch /broker/recent and return parsed JSON."""
        return await self._get_safe("/broker/recent", [])

    async def get_queue(self) -> dict:
        """Fetch /broker/queue for stall diagnostics."""
        return await self._get_safe("/broker/queue", {})

    async def get_health(self) -> dict:
        """Fetch /broker/health for circuit breaker state."""
        return await self._get_safe("/broker/health", {})

    async def get_vram_ledger(self) -> dict:
        """Fetch /broker/vram for VRAM ledger status."""
        return await self._get_safe("/broker/vram", {})

    async def get_watchdog(self) -> dict:
        """Fetch /broker/watchdog for process monitor status."""
        return await self._get_safe("/broker/watchdog", {})

    async def get_counters(self) -> dict:
        """Fetch /broker/counters for cumulative counters + reset_epoch."""
        return await self._get_safe("/broker/counters", {})

    async def get_thrashing(self) -> dict:
        """Fetch /broker/thrashing for per-agent verdicts."""
        return await self._get_safe("/broker/thrashing", {})

    async def get_latency(self, window_s: float = 300.0) -> dict:
        """Fetch /broker/latency for per-model latency percentiles.

        Parameters
        ----------
        window_s
            Rolling window in seconds. Server clamps to [10, 3600].
        """
        return await self._get_safe(
            "/broker/latency", {}, params={"window_s": window_s}
        )

    async def get_catalog(self) -> dict:
        """Fetch /broker/catalog for the registered-models + residency view."""
        return await self._get_safe("/broker/catalog", {})

    async def get_version(self) -> dict:
        """Fetch /broker/version: the running version, commit and boot time."""
        return await self._get_safe("/broker/version", {})

    async def fetch_catalog(self) -> dict:
        """Like :meth:`get_catalog`, but a failure raises, so it can be shown."""
        resp = await self._client.get(f"{self.base_url}/broker/catalog")
        resp.raise_for_status()
        return plain(resp.json())

    async def get_snapshot(self) -> dict:
        """Fetch /broker/snapshot for the newest MachineSnapshot (spec 5.6).

        No ``history`` goes out: asked for even one, the broker answers with a list
        inside ``{"snapshots": …}``. Follows the ``_get_safe`` pattern — returns
        ``{}`` on any failure so the dashboard renders an empty panel.
        """
        return await self._get_safe("/broker/snapshot", {})

    async def get_contention(self) -> dict:
        """Fetch /broker/contention for the host-pressure leg (spec 5.6)."""
        return await self._get_safe("/broker/contention", {})

    async def get_processes(self) -> dict:
        """Fetch /broker/processes for the per-process attribution (spec 5.3).

        Returns the ``ProcessSnapshot`` ``model_dump()`` dict (TUI + JSON only —
        never a Prometheus label). Follows the ``_get_safe`` pattern: returns
        ``{}`` on any failure so the dashboard renders an empty panel.
        """
        return await self._get_safe("/broker/processes", {})

    async def show_model(self, model: str) -> dict:
        """Ollama's own description of a model (``/api/show``), or ``{}``.

        Its texts have their line ends, which the model's file is found by. Not for the
        screen without :func:`plain`.
        """
        try:
            resp = await self._client.post(f"{self.proxy_url}/api/show", json={"model": model})
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.debug("POST /api/show failed: %s: %s", type(e).__name__, error_text(e))
            return {}

    async def post_preload(self, model: str) -> dict:
        """Preload a model via /broker/preload."""
        resp = await self._client.post(
            f"{self.base_url}/broker/preload",
            json={"model": model},
            timeout=_MODEL_MOVE_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return plain(resp.json())

    async def post_unload(self, model: str) -> dict:
        """Unload a model via /broker/unload."""
        resp = await self._client.post(
            f"{self.base_url}/broker/unload",
            json={"model": model},
            timeout=_MODEL_MOVE_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return plain(resp.json())

    async def _post_control(self, path: str, management_token: str | None) -> dict:
        """POST a safety control, with the management token when one is given.

        The token goes out as UTF-8 bytes on this one request and is not stored:
        httpx would refuse a non-ASCII ``str`` header value.
        """
        extra: dict[str, Any] = {}
        if management_token is not None:
            extra["headers"] = {MANAGEMENT_HEADER: management_token.encode("utf-8")}
        try:
            resp = await self._client.post(f"{self.base_url}{path}", **extra)
        except httpx.LocalProtocolError:
            # Its text quotes the header value, which is the token or the key.
            raise ValueError(
                "the token or the API key holds a character that can't be sent"
            ) from None
        resp.raise_for_status()
        return plain(resp.json())

    async def post_drain(self, management_token: str | None = None) -> dict:
        """Enter drain mode via /broker/drain."""
        return await self._post_control("/broker/drain", management_token)

    async def post_resume(self, management_token: str | None = None) -> dict:
        """Resume from drain mode via /broker/resume."""
        return await self._post_control("/broker/resume", management_token)

    async def post_restart(self, management_token: str | None = None) -> dict:
        """Gracefully restart the broker via /broker/control/restart (ADR-006)."""
        return await self._post_control("/broker/control/restart", management_token)
