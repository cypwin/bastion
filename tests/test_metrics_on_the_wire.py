"""What ``/broker/metrics`` says after real requests over a real socket.

A client can make up a path, a model name, a task id and an agent id. None of them
may become a label value, because each new value is a series that stays in memory
and in every scrape until the broker restarts. And a streamed answer lasts until
its last byte, not until its first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import bastion.metrics as metrics
import bastion.server as server
from bastion.a2a import A2AHandler
from bastion.middleware import MetricsMiddleware
from bastion.models import (
    A2AConfig,
    AuthConfig,
    BrokerConfig,
    ComplexityRoutingConfig,
    ModelInfo,
    ThrashingDetectionConfig,
)
from bastion.thrashing import ThrashingDetector
from tests.real_sockets import Answer, Request, broker, call, stand_in

pytest.importorskip("prometheus_client")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(metrics, "_model_labels", {}, raising=False)
    monkeypatch.setattr(metrics, "_agent_labels", set(), raising=False)
    for metric in (
        metrics.REQUESTS_TOTAL, metrics.REQUEST_DURATION, metrics.LLM_TIME_TO_FIRST_TOKEN,
        metrics.THRASHING_DETECTOR_HALT_TOTAL, metrics.A2A_TASKS_TOTAL,
    ):
        metric.clear()
    yield


def _config(**settings: object) -> BrokerConfig:
    return BrokerConfig(models={"Declared:1b": ModelInfo(vram_gb=1.0)}, **settings)


async def _series(port: int, name: str) -> list[dict[str, str]]:
    """The labels of every line of one metric, plus its ``value``."""
    text = (await call(port, "GET", "/broker/metrics")).body.decode()
    return [
        {**dict(re.findall(r'(\w+)="([^"]*)"', m[1])), "value": m[2]}
        for m in re.finditer(rf"^{name}{{(.*)}} (\S+)$", text, re.M)
    ]


def _ollama(request: Request) -> Answer:
    if request.target == "/api/tags":
        return Answer(body=b'{"models":[{"name":"installed:7b","size":1000}]}')
    model = json.loads(request.body or b"{}").get("model", "")
    if model.lower() not in ("installed:7b", "declared:1b"):
        return Answer(404, b'{"error":"model not found"}')
    return Answer(body=b'{"done":true}')


# ── Label values come from a fixed set ──────────────────────────────────


@pytest.mark.parametrize("auth", [False, True])
async def test_made_up_paths_share_one_series(auth: bool) -> None:
    config = _config(auth=AuthConfig(
        enabled=auth, api_keys=["k"] if auth else [], require_auth_loopback=auth,
    ))
    async with stand_in(_ollama) as ollama, broker(ollama.port, config) as port:
        for n in range(20):
            for path in (f"/made-up/{n}", f"/api/made-up-{n}", f"/v1/made-up-{n}"):
                await call(port, "GET", path)
            await call(port, "GET", f"/api/blobs/sha256:{n:064d}")
        seen = {
            line["endpoint"] for line in await _series_of(port, auth)
        }
    assert seen <= {"other", "/api/blobs", "/broker/metrics"}
    assert {"other", "/api/blobs"} <= seen


async def _series_of(port: int, auth: bool) -> list[dict[str, str]]:
    if not auth:
        return await _series(port, "bastion_requests_total")
    text = metrics.get_metrics_text().decode()
    return [
        dict(re.findall(r'(\w+)="([^"]*)"', line))
        for line in text.splitlines() if line.startswith("bastion_requests_total{")
    ]


async def test_known_paths_keep_a_label_of_their_own() -> None:
    known = ["/api/tags", "/api/ps", "/api/version", "/api/show", "/v1/models", "/"]
    async with stand_in(_ollama) as ollama, broker(ollama.port, _config()) as port:
        for path in [*known, "/broker/recent", "/broker/intent/abc123"]:
            await call(port, "DELETE" if "abc123" in path else "GET", path)
        seen = {line["endpoint"] for line in await _series(port, "bastion_requests_total")}
    assert {*known, "/broker/recent", "/broker/intent/{intent_id}"} <= seen


async def test_an_endpoint_the_config_lists_keeps_its_name() -> None:
    config = _config()
    config.proxy.passthrough_endpoints.add("/api/house")
    async with stand_in(_ollama) as ollama, broker(ollama.port, config) as port:
        await call(port, "GET", "/api/house")
        seen = {line["endpoint"] for line in await _series(port, "bastion_requests_total")}
    assert "/api/house" in seen


async def test_task_ids_share_the_series_of_their_route(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(a2a=A2AConfig(enabled=True))
    handler = A2AHandler(config, AsyncMock(), MagicMock(), MagicMock())
    monkeypatch.setattr(server, "_a2a_handler", handler)
    async with stand_in(_ollama) as ollama, broker(ollama.port, config) as port:
        for n in range(20):
            await call(port, "GET", f"/a2a/tasks/{n:012d}")
        for n in range(5):
            body = json.dumps({"skill_id": f"made-up-{n}"}).encode()
            assert (await call(port, "POST", "/a2a/tasks", body)).status == 201
        seen = {line["endpoint"] for line in await _series(port, "bastion_requests_total")}
        skills = {line["skill"] for line in await _series(port, "bastion_a2a_tasks_total")}
    assert {e for e in seen if e.startswith("/a2a")} == {"/a2a/tasks/{task_id}", "/a2a/tasks"}
    assert skills == {"unknown"}


@pytest.mark.parametrize("path", ["/api/show", "/api/generate"])
async def test_only_declared_and_installed_models_are_named(path: str) -> None:
    async with stand_in(_ollama) as ollama, broker(ollama.port, _config()) as port:
        await call(port, "GET", "/api/tags")
        names = [f"made-up-{n}" for n in range(20)]
        # Ollama does not mind capitals, so every spelling of a model gets an answer.
        for name in [*names, "installed:7b", "INSTALLED:7b", "declared:1b", "DECLARED:1B"]:
            await call(port, "POST", path, json.dumps({"model": name}).encode())
        for metric in ("bastion_request_duration_seconds_count",
                       "bastion_llm_time_to_first_token_seconds_count"):
            seen = {line["model"] for line in await _series(port, metric)}
            if path == "/api/generate" or "duration" in metric:
                assert seen == {"other", "installed:7b", "Declared:1b"}, metric


async def test_made_up_agent_ids_do_not_grow_the_metrics_for_ever() -> None:
    settings = ThrashingDetectionConfig(min_requests_before_eval=2, warn_swap_ratio=0.1)
    async with stand_in(_ollama) as ollama, broker(ollama.port, _config()) as port:
        assert server._proxy is not None
        server._proxy._thrashing_detector = ThrashingDetector(settings)
        for n in range(70):  # the guide says 50 of them get a name
            for model in (b"installed:7b", b"declared:1b"):
                await call(
                    port, "POST", "/api/generate", b'{"model":"%s"}' % model,
                    [(b"X-Agent-Id", b"agent-%d" % n)],
                )
        seen = {
            line["agent_id"]
            for line in await _series(port, "bastion_thrashing_detector_halt_total")
        }
    assert len(seen) == 51
    assert {"agent-0", "other"} <= seen


async def test_a_long_agent_id_is_cut_wherever_it_goes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A limit on how many ids there are says nothing about how long each one is."""
    detector = ThrashingDetector(
        ThrashingDetectionConfig(min_requests_before_eval=2, warn_swap_ratio=0.1),
    )
    monkeypatch.setattr(server, "_thrashing_detector", detector)
    audited: list[Any] = []
    monkeypatch.setattr("bastion.audit.emit", lambda *event: audited.append(event))
    recorded: list[Any] = []
    config = _config(complexity_routing=ComplexityRoutingConfig(
        routes={"simple": "declared:1b"},
    ))
    caplog.set_level(logging.INFO, logger="bastion")
    async with stand_in(_ollama) as ollama, broker(ollama.port, config) as port:
        assert server._proxy is not None
        server._proxy._thrashing_detector = detector
        server._proxy._record_fn = lambda **record: recorded.append(record)
        for body, marked in [
            (b"{}", b"simple"),  # a route is picked
            (b'{"model":"installed:7b"}', b"simple"),  # and one is passed over
            (b'{"model":"declared:1b"}', b"z" * 5000),
        ]:
            reply = await call(
                port, "POST", "/api/generate", body,
                [(b"X-Agent-Id", b"a" * 5000), (b"X-Task-Complexity", marked)],
            )
            assert reply.status == 200, reply.body
        places = {
            "metrics": (await call(port, "GET", "/broker/metrics")).body.decode(),
            "table": (await call(port, "GET", "/broker/thrashing")).body.decode(),
            "log": caplog.text, "audit": repr(audited), "recent": repr(recorded),
        }
    for place, text in places.items():
        assert "a" * 128 in text, place
        assert "a" * 129 not in text, place
        assert "z" * 129 not in text, place


async def test_the_table_of_agents_shrinks_again(monkeypatch: pytest.MonkeyPatch) -> None:
    detector = ThrashingDetector(ThrashingDetectionConfig())
    monkeypatch.setattr(server, "_thrashing_detector", detector)
    async with stand_in(_ollama) as ollama, broker(ollama.port, _config()) as port:
        assert server._proxy is not None
        server._proxy._thrashing_detector = detector

        async def agents_after(*ids: str) -> list[str]:
            for name in ids:
                await call(
                    port, "POST", "/api/generate", b'{"model":"installed:7b"}',
                    [(b"X-Agent-Id", name.encode())],
                )
            answer = json.loads((await call(port, "GET", "/broker/thrashing")).body)
            return [agent["agent_id"] for agent in answer["agents"]]

        monkeypatch.setattr("bastion.thrashing._MAX_AGENTS", 3, raising=False)
        assert await agents_after("a", "b", "c", "a", "d") == ["c", "a", "d"]
        monkeypatch.setattr("bastion.thrashing._FORGET_AGENT_SECONDS", 0.0, raising=False)
        assert await agents_after("e") == []


# ── The duration and the tier are the real ones ─────────────────────────


async def test_a_streamed_answer_lasts_until_its_last_byte() -> None:
    lines: list[bytes | float] = [b'{"response":"a"}\n', 0.6, b'{"done":true}\n']
    async with stand_in(lambda _: Answer(200, lines, "application/x-ndjson")) as ollama, \
            broker(ollama.port, _config()) as port:
        await call(
            port, "POST", "/api/generate", b'{"model":"declared:1b"}',
            [(b"User-Agent", b"ollama/0.33.3")],
        )
        [line] = await _series(port, "bastion_request_duration_seconds_sum")
    assert float(line["value"]) >= 0.6
    assert line["tier"] == "interactive"


async def test_refused_requests_are_still_counted() -> None:
    config = _config()
    config.proxy.max_request_body_bytes = 10
    async with stand_in(_ollama) as ollama, broker(ollama.port, config) as port:
        assert (await call(port, "POST", "/api/generate", b"x" * 50)).status == 413
        seen = {
            (line["endpoint"], line["status_code"], line["value"])
            for line in await _series(port, "bastion_requests_total")
        }
    assert ("/api/generate", "413", "1.0") in seen


@pytest.mark.parametrize("path", ["/api/generate", "/broker/intent"])
async def test_a_client_that_leaves_while_it_sends_is_no_fault_of_the_broker(
    path: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = asyncio.Event()
    counted = MetricsMiddleware.__call__

    async def watched(self: MetricsMiddleware, *asgi: Any) -> None:
        try:
            await counted(self, *asgi)
        finally:
            done.set()

    async with stand_in(_ollama) as ollama, broker(ollama.port, _config()) as port:
        monkeypatch.setattr(MetricsMiddleware, "__call__", watched)
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 5000\r\n\r\nx".encode()
        )
        await writer.drain()
        writer.close()
        await asyncio.wait_for(done.wait(), 10)
        assert await _series(port, "bastion_requests_total") == []


async def test_a_request_the_broker_breaks_on_counts_as_a_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(_request: object) -> None:
        raise RuntimeError("broken")

    async with stand_in(_ollama) as ollama, broker(ollama.port, _config()) as port:
        assert server._proxy is not None
        monkeypatch.setattr(server._proxy, "handle_request", broken)
        assert (await call(port, "GET", "/api/tags")).status == 500
        seen = {
            (line["endpoint"], line["status_code"])
            for line in await _series(port, "bastion_requests_total")
        }
    assert ("/api/tags", "500") in seen
