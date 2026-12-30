"""The error that carries the broker's own reason."""
from __future__ import annotations

from typing import Any

import httpx


class BastionError(httpx.HTTPStatusError):
    """BASTION, or Ollama behind it, refused a request; ``str()`` gives its reason.

    A subclass of ``httpx.HTTPStatusError``, so code that catches that also catches this.

    Attributes:
        status_code: The HTTP status, such as 503.
        reason_code: The broker's short name for the reason, such as
            ``vram_budget_exceeded``, or None when it gave none.
        retry_after: Seconds the broker asks to wait before the next try, or None when it
            named no time.
    """

    def __init__(self, response: httpx.Response) -> None:
        try:
            body: Any = response.json()
        except ValueError:
            body = None
        fields: dict[str, Any] = body if isinstance(body, dict) else {}
        reason = fields.get("error") or fields.get("detail") or response.reason_phrase
        super().__init__(
            f"{response.status_code}: {reason}", request=response.request, response=response,
        )
        self.status_code: int = response.status_code
        self.reason_code: str | None = fields.get("reason_code")
        seconds = response.headers.get("Retry-After", "")
        self.retry_after: int | None = int(seconds) if seconds.isdecimal() else None
