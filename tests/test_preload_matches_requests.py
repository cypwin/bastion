"""A preload loads the model the way the next request will ask for it.

Ollama reloads a loaded model when a request's runner options differ, and the
scheduler does not see that as a swap. So the admin preload must send the same
load options the proxy sends for a request that sets none, on every route.
Adopted from the review of 2026-12-19, which compared the two paths directly.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import bastion.server as srv
from bastion.models import BrokerConfig, ModelInfo, QueuedRequest, RequestOverrides
from bastion.proxy import OllamaProxy
from bastion.server import create_admin_app
from bastion.swapbrake import BrakeDecision

# Ollama's runner options (api.Runner): the ones needsReload() compares.
LOAD_KEYS = ("num_ctx", "num_batch", "num_gpu", "main_gpu", "use_mmap", "num_thread")


class _Brake:
    def acquire(self, model: str) -> BrakeDecision:
        return BrakeDecision(action="proceed", reason="ok", retry_after_s=0.0)

    def note_load_issued(self, model: str) -> None: ...
    def record_load(self, model: str) -> None: ...
    def abort_probe(self) -> None: ...


class _Sched:
    swap_brake = _Brake()

    def __init__(self) -> None:
        self.load_serializer = asyncio.Semaphore(1)

    def lift_hold(self, model: str) -> None: ...


class _Tracker:
    _pinned: set[str] = set()

    async def can_load_model(self, model: str) -> tuple[bool, str]:
        return True, ""

    async def get_loaded_models(self) -> list[Any]:
        return []

    async def fresh_estimate_vram_gb(self, model: str) -> float:
        return 1.0


def _preload_options(
    config: BrokerConfig, model: str, monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    class _Client:
        def __init__(self, *_a: Any, **_k: Any) -> None: ...

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def post(self, url: str, json: dict | None = None, **_k: Any) -> MagicMock:
            seen.append(json or {})
            return MagicMock(status_code=200)

    saved = (srv._scheduler, srv._vram_tracker, srv._vram_manager)
    srv._scheduler, srv._vram_tracker, srv._vram_manager = _Sched(), _Tracker(), None
    try:
        with monkeypatch.context() as m:
            m.setattr(srv.httpx, "AsyncClient", _Client)
            resp = TestClient(create_admin_app(config)).post(
                "/broker/preload", json={"model": model})
    finally:
        srv._scheduler, srv._vram_tracker, srv._vram_manager = saved
    assert resp.status_code == 200, resp.text
    assert len(seen) == 1
    assert "keep_alive" not in seen[0]
    return seen[0].get("options") or {}


async def _proxy_options(config: BrokerConfig, path: str, body: dict) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def enqueue(q: QueuedRequest):
        captured["body"] = json.loads(q.body)
        ev = asyncio.Event()
        ev.set()
        return ev, lambda: None, lambda: None

    proxy = OllamaProxy(config, enqueue_fn=enqueue)
    req = MagicMock()
    req.url.path = path
    req.method = "POST"
    req.body = AsyncMock(return_value=json.dumps(body).encode())
    req.headers = {"user-agent": "test/1.0"}
    req.headers = {**req.headers, "content-length": str(len(json.dumps(body).encode()))}
    req.scope = {}
    native = {"response": "", "message": {"role": "assistant", "content": ""}, "done": True}
    mock = httpx.Response(200, json=native, request=httpx.Request("POST", "http://m"))
    with patch.object(proxy._http, "post", new_callable=AsyncMock, return_value=mock):
        await proxy.handle_request(req)
    return captured["body"].get("options") or {}


def _load(opts: dict[str, Any]) -> dict[str, Any]:
    return {k: opts[k] for k in LOAD_KEYS if k in opts}


REG = {
    "qwen3:14b": ModelInfo(vram_gb=9.0, default_num_ctx=8192),
    "nomic-embed-text": ModelInfo(vram_gb=0.5, default_num_ctx=2048),
}


@pytest.mark.parametrize(
    ("config", "preload_name", "path", "body"),
    [
        (BrokerConfig(models=REG), "qwen3:14b", "/api/generate",
         {"model": "qwen3:14b", "prompt": "hi", "stream": False}),
        (BrokerConfig(models=REG), "qwen3:14b", "/api/chat",
         {"model": "qwen3:14b", "messages": [], "stream": False, "think": False}),
        (BrokerConfig(models=REG), "nomic-embed-text", "/api/embed",
         {"model": "nomic-embed-text:latest", "input": "x", "stream": False}),
        (BrokerConfig(models=REG), "nomic-embed-text:latest", "/api/embed",
         {"model": "nomic-embed-text", "input": "x", "stream": False}),
        (BrokerConfig(models=REG), "qwen3:14b", "/v1/chat/completions",
         {"model": "qwen3:14b", "messages": [{"role": "user", "content": "hi"}],
          "max_tokens": 5, "temperature": 0.1}),
        (BrokerConfig(models=REG, request_overrides=RequestOverrides(use_mmap=True)),
         "qwen3:14b", "/api/generate", {"model": "qwen3:14b", "prompt": "hi", "stream": False}),
        (BrokerConfig(request_overrides=RequestOverrides(default_num_ctx=None)),
         "mistral:7b", "/api/generate", {"model": "mistral:7b", "prompt": "hi", "stream": False}),
    ],
    ids=["generate", "chat", "embed-untagged-preload", "embed-tagged-preload",
         "v1-chat", "mmap-switch-off", "no-default-ctx"],
)
@pytest.mark.asyncio
async def test_preload_then_request_same_load_options(
    config: BrokerConfig, preload_name: str, path: str, body: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pre = _load(_preload_options(config, preload_name, monkeypatch))
    req = _load(await _proxy_options(config, path, body))
    assert pre == req


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preload_name", "asked"),
    [
        ("qwen3:14b", "registry.ollama.ai/library/qwen3:14b"),
        ("registry.ollama.ai/library/qwen3:14b", "qwen3:14b"),
        ("library/qwen3:14b", "Qwen3:14B"),
    ],
)
async def test_two_spellings_of_one_model_load_the_same(
    preload_name: str, asked: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ollama takes both for one model, so different options would reload it."""
    config = BrokerConfig(models=REG)
    pre = _load(_preload_options(config, preload_name, monkeypatch))
    req = _load(await _proxy_options(
        config, "/api/generate", {"model": asked, "prompt": "hi", "stream": False},
    ))
    assert pre == req
    assert pre["num_ctx"] == 8192
