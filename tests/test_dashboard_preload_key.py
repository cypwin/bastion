"""The preload key, end to end: the real key, the real modal, the real broker route.

[p] read a field ``/broker/status`` never sends, so it always said there was
nothing to preload.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from textual.widgets import Button

import bastion.server as server
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.modals import ModelSelectModal
from bastion.models import BrokerConfig, LoadedModel, ModelInfo
from bastion.vram import VRAMTracker


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A broker whose Ollama has 40 models, one of them loaded, with one registered."""
    config = BrokerConfig(models={"m00:1b": ModelInfo(vram_gb=1.0)})
    tracker = VRAMTracker(config)
    tracker.get_loaded_models = AsyncMock(return_value=[  # type: ignore[method-assign]
        LoadedModel(name="m07:1b", size_bytes=1, vram_gb=1.0, details={}),
    ])
    tags = {"models": [{"name": f"m{i:02}:1b", "size": 10**9} for i in range(40)]}
    tracker._http = AsyncMock(get=AsyncMock(return_value=MagicMock(json=lambda: tags)))
    monkeypatch.setattr(server, "_vram_tracker", tracker)
    monkeypatch.setattr(server, "_scheduler", None)
    asked: list[str] = []

    async def funnel(request: Any, _config: Any) -> dict[str, str]:
        body = await request.json()
        asked.append(body["model"])
        return {"status": "loaded", "model": body["model"]}

    monkeypatch.setattr(server, "_funnel_preload", funnel)
    return config, asked


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
async def test_p_lists_what_ollama_has_and_loads_the_pick(factory: Any, broker: Any) -> None:
    config, asked = broker
    app = BastionDashboard(url="http://127.0.0.1:11434", interval=3600.0, auto_fan=False)
    await app._client._client.aclose()
    app._client._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=factory(config)))
    app.refresh_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    async with app.run_test(size=(100, 30)) as pilot:
        app._last_data = {"state": "running"}
        await pilot.press("p")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, ModelSelectModal)
        names = [str(b.label) for b in app.screen.query(Button) if b.id != "cancel"]
        assert names == [f"m{i:02}:1b" for i in range(40) if i != 7]

        # The last of 39 models is reachable on a 30-line terminal.
        last = app.screen.query_one(f"#model-{len(names) - 1}", Button)
        last.scroll_visible(animate=False)
        await pilot.pause()
        assert last.region.height > 0 and app.screen.region.contains_region(last.region)
        last.press()
        await pilot.pause()
        await app.workers.wait_for_complete()
    assert asked == ["m39:1b"]


@pytest.mark.asyncio
async def test_a_slow_load_is_not_reported_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model takes longer to load than the five seconds the client allows a poll."""
    from bastion.dashboard.client import BastionClient

    client = BastionClient("http://127.0.0.1:11434")
    post = AsyncMock(return_value=httpx.Response(
        200, json={"status": "loaded"}, request=httpx.Request("POST", "http://x"),
    ))
    monkeypatch.setattr(client._client, "post", post)
    await client.post_preload("m:1b")
    await client.post_unload("m:1b")
    assert all(call.kwargs["timeout"] >= 60 for call in post.await_args_list)
