"""Pydantic models for BASTION client requests and responses."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class IntentRequest(BaseModel):
    """Which models a run will use, by a list or by the name of a profile."""

    profile: str | None = None
    model_sequence: list[str] | None = None
    estimated_requests: int = 10
    client_id: str = "anonymous"


class IntentResponse(BaseModel):
    """Response from declaring an intent."""

    intent_id: str
    resolved_priority: str
    model_sequence: list[str]
    estimated_requests: int
    status: str


class VRAMInfo(BaseModel):
    """GPU/VRAM status information from BASTION's /broker/status endpoint.

    A figure that the broker does not have is None, never 0: a card that can't be read
    is not an empty card. ``gpu_state`` is the broker's own word for it: ``ok``,
    ``unknown`` (the card can't be read) or ``unmonitored`` (no NVIDIA tool there). It
    is None for a broker that does not send it, such as 0.6.
    """

    gpu_state: str | None = None
    total_vram_gb: float | None = None
    used_vram_gb: float | None = None
    free_vram_gb: float | None = None
    loaded_models: list[str] = []
    utilization_pct: float | None = None


class InferenceResult(BaseModel):
    """Parsed result from a non-streaming inference request."""

    model: str
    response: str
    done: bool = False
    total_duration: int | None = None
    eval_count: int | None = None
    raw: dict[str, Any] = {}
