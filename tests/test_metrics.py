"""Tests for Prometheus metrics collection and exposition.

Validates:
  - Metric increment behavior (counters, histograms, gauges)
  - No-op fallback when prometheus-client is unavailable
  - Helper functions (record_request, record_model_swap, etc.)
  - Middleware extraction of model and tier from requests
  - /broker/metrics endpoint returns valid Prometheus format
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request, Response


class TestMetricsNoOpFallback:
    """Test that metrics gracefully degrade when prometheus-client is missing."""

    def test_import_failure_creates_noop_stubs(self):
        """When prometheus-client import fails, all metrics become no-ops."""
        # Simulate import failure by patching the module before import
        import importlib
        import sys

        from prometheus_client import REGISTRY

        import bastion

        # The rest of the broker holds references into this module, so the very
        # same object must come back, or a later test counts on another counter.
        original = importlib.import_module("bastion.metrics")

        # Unregister bastion metrics from the global registry so reload won't collide
        collectors_to_restore = []
        for name in list(REGISTRY._names_to_collectors):
            if name.startswith("bastion_"):
                collector = REGISTRY._names_to_collectors[name]
                if collector not in collectors_to_restore:
                    collectors_to_restore.append(collector)
        for collector in collectors_to_restore:
            with contextlib.suppress(Exception):
                REGISTRY.unregister(collector)

        # Remove metrics from cache if already loaded
        if "bastion.metrics" in sys.modules:
            del sys.modules["bastion.metrics"]

        try:
            # Mock the prometheus_client import to raise ImportError
            with patch.dict("sys.modules", {"prometheus_client": None}):
                # Force reload to trigger the ImportError path
                import bastion.metrics as metrics_module
                importlib.reload(metrics_module)

                # Should not raise, even though prometheus_client is unavailable
                assert metrics_module.PROMETHEUS_AVAILABLE is False

                # All operations should be no-ops (no exceptions)
                metrics_module.REQUESTS_TOTAL.labels(
                    endpoint="/api/generate",
                    status_code="200",
                    tier="agent",
                ).inc()

                metrics_module.REQUEST_DURATION.labels(
                    endpoint="/api/generate",
                    model="qwen3:14b",
                    tier="agent",
                ).observe(1.23)

                metrics_module.QUEUE_DEPTH.labels(model="qwen3:14b").set(5)

                # generate_latest should return empty bytes
                assert metrics_module.get_metrics_text() == b""
        finally:
            sys.modules["bastion.metrics"] = original
            bastion.metrics = original
            for collector in collectors_to_restore:
                REGISTRY.register(collector)


def _value(name: str, **labels: str) -> float:
    """What /broker/metrics shows for one series. 0 before its first use."""
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value(name, labels) or 0.0


class TestMetricsIncrement:
    """Test that metrics correctly increment and observe values."""

    @pytest.fixture(autouse=True)
    def _models_the_broker_knows(self) -> None:
        """Any other name is counted as ``other``."""
        from bastion.metrics import know_models

        know_models(["qwen3:14b", "mistral-nemo:12b", "llama3.1:8b"])

    def test_record_request_increments_counter(self):
        """record_request should increment REQUESTS_TOTAL."""
        from bastion.metrics import record_request

        labels = {"endpoint": "/api/generate", "status_code": "200", "tier": "interactive"}
        before = _value("bastion_requests_total", **labels)
        record_request(
            endpoint="/api/generate",
            status_code=200,
            duration=1.5,
            model="qwen3:14b",
            tier="interactive",
        )
        assert _value("bastion_requests_total", **labels) == before + 1

    def test_record_request_without_model(self):
        """record_request counts an admin request, and gives it no duration series."""
        from prometheus_client import REGISTRY

        from bastion.metrics import record_request

        labels = {"endpoint": "/broker/status", "status_code": "200", "tier": "agent"}
        before = _value("bastion_requests_total", **labels)
        record_request(
            endpoint="/broker/status",
            status_code=200,
            duration=0.05,
            model=None,
            tier="agent",
        )
        assert _value("bastion_requests_total", **labels) == before + 1
        for model in ("", "None"):
            assert REGISTRY.get_sample_value(
                "bastion_request_duration_seconds_count",
                {"endpoint": "/broker/status", "model": model, "tier": "agent"},
            ) is None

    def test_histogram_observes_duration(self):
        """record_request should record durations under the model and the tier."""
        from bastion.metrics import record_request

        labels = {"endpoint": "/api/generate", "model": "mistral-nemo:12b", "tier": "pipeline"}
        count = _value("bastion_request_duration_seconds_count", **labels)
        total = _value("bastion_request_duration_seconds_sum", **labels)
        for duration in (0.5, 2.0, 10.5):
            record_request("/api/generate", 200, duration, "mistral-nemo:12b", "pipeline")
        assert _value("bastion_request_duration_seconds_count", **labels) == count + 3
        assert _value("bastion_request_duration_seconds_sum", **labels) == pytest.approx(
            total + 13.0)

    def test_queue_depth_gauge_updates(self):
        """QUEUE_DEPTH gauge should show the latest queue size."""
        from bastion.metrics import update_queue_depth

        for depth in (3, 7, 0):
            update_queue_depth("qwen3:14b", depth)
            assert _value("bastion_queue_depth", model="qwen3:14b") == depth

    def test_model_swap_counter_with_none_source(self):
        """MODEL_SWAP_TOTAL should write "_none" when nothing was loaded."""
        from bastion.metrics import record_model_swap

        labels = {"from_model": "_none", "to_model": "qwen3:14b", "reason": "scheduler_pick"}
        before = _value("bastion_model_swap_total", **labels)
        record_model_swap(from_model=None, to_model="qwen3:14b")
        assert _value("bastion_model_swap_total", **labels) == before + 1

    def test_model_swap_counter_with_swap(self):
        """MODEL_SWAP_TOTAL should track model transitions and reason."""
        from bastion.metrics import record_model_swap

        for labels in (
            {"from_model": "llama3.1:8b", "to_model": "qwen3:14b", "reason": "scheduler_pick"},
            {"from_model": "qwen3:14b", "to_model": "mistral-nemo:12b", "reason": "eviction"},
        ):
            before = _value("bastion_model_swap_total", **labels)
            record_model_swap(**labels)
            assert _value("bastion_model_swap_total", **labels) == before + 1

    def test_cooldown_wait_counter(self):
        """COOLDOWN_WAITS_TOTAL should increment on each cooldown."""
        from bastion.metrics import record_cooldown_wait

        before = _value("bastion_cooldown_waits_total")
        for _ in range(3):
            record_cooldown_wait()
        assert _value("bastion_cooldown_waits_total") == before + 3

    def test_vram_usage_gauge(self):
        """VRAM_USED_BYTES should show the latest VRAM consumption."""
        from bastion.metrics import update_vram_usage

        for used in (8_000_000_000, 16_000_000_000, 0):
            update_vram_usage(used)
            assert _value("bastion_vram_used_bytes") == used

    def test_gpu_temperature_gauge(self):
        """GPU_TEMPERATURE should show the latest reading in Celsius."""
        from bastion.metrics import update_gpu_temperature

        for celsius in (55.0, 72.5, 45.0):
            update_gpu_temperature(celsius)
            assert _value("bastion_gpu_temperature_celsius") == celsius

    def test_queue_wait_time_histogram(self):
        """REQUEST_QUEUE_WAIT (Vision C schema-frozen name) should observe wait durations.

        record_queue_wait now takes ``priority`` (was ``tier``) to match the
        v0.4 metric schema.
        """
        from bastion.metrics import record_queue_wait

        for model, priority, waited in (
            ("qwen3:14b", "interactive", 0.05),
            ("qwen3:14b", "agent", 1.2),
            ("mistral-nemo:12b", "pipeline", 5.0),
        ):
            labels = {"priority": priority, "model": model}
            count = _value("bastion_request_queue_wait_seconds_count", **labels)
            total = _value("bastion_request_queue_wait_seconds_sum", **labels)
            record_queue_wait(model=model, priority=priority, wait_seconds=waited)
            assert _value("bastion_request_queue_wait_seconds_count", **labels) == count + 1
            assert _value("bastion_request_queue_wait_seconds_sum", **labels) == pytest.approx(
                total + waited)

    def test_vram_used_mb_gauge(self):
        """VRAM_USED_MB gauge should keep one value per card."""
        from bastion.metrics import update_vram_used_mb

        update_vram_used_mb(gpu_index="0", mb=8192.0)
        update_vram_used_mb(gpu_index="0", mb=16384.0)
        update_vram_used_mb(gpu_index="1", mb=512.0)
        assert _value("bastion_vram_used_mb", gpu_index="0") == 16384.0
        assert _value("bastion_vram_used_mb", gpu_index="1") == 512.0

    def test_thrashing_halt_counter(self):
        """THRASHING_DETECTOR_HALT_TOTAL should count HALTED and WARNED verdicts apart.

        Vision C contract: agent_id is a stable identifier (registered name or
        /24 IP prefix), NEVER a task UUID. It comes from a client's header, so
        only the first ones get a series of their own.
        """
        from bastion.metrics import record_thrashing_verdict

        for labels in (
            {"agent_id": "agent-1", "verdict": "HALTED"},
            {"agent_id": "agent-1", "verdict": "WARNED"},
            {"agent_id": "10.0.0.0/24", "verdict": "HALTED"},
        ):
            before = _value("bastion_thrashing_detector_halt_total", **labels)
            record_thrashing_verdict(**labels)
            assert _value("bastion_thrashing_detector_halt_total", **labels) == before + 1

    def test_concurrent_requests_active_gauge(self):
        """CONCURRENT_REQUESTS_ACTIVE should show the latest inflight count."""
        from bastion.metrics import set_concurrent_requests_active

        for count in (0, 3, 1):
            set_concurrent_requests_active(count)
            assert _value("bastion_concurrent_requests_active") == count


class TestPrometheusExposition:
    """Test that metrics are exposed in valid Prometheus format."""

    def test_get_metrics_text_returns_bytes(self):
        """get_metrics_text() should return bytes in Prometheus format."""
        from bastion.metrics import get_metrics_text, update_queue_depth

        update_queue_depth("qwen3:14b", 4)
        result = get_metrics_text()
        assert isinstance(result, bytes)
        lines = result.decode("utf-8").splitlines()
        assert "# TYPE bastion_queue_depth gauge" in lines
        assert 'bastion_queue_depth{model="qwen3:14b"} 4.0' in lines

    def test_content_type_constant(self):
        """CONTENT_TYPE_LATEST should be valid Prometheus content type."""
        from bastion.metrics import CONTENT_TYPE_LATEST

        assert "text/plain" in CONTENT_TYPE_LATEST or "version=0.0.4" in CONTENT_TYPE_LATEST


class TestMiddlewareExtraction:
    """Test that MetricsMiddleware extracts the tier correctly.

    The model comes from the proxy; ``test_upload_memory.py`` covers it.
    """

    def test_extract_tier_from_header(self):
        """Middleware should extract tier from X-Broker-Priority header."""
        from bastion.middleware import MetricsMiddleware

        app = FastAPI()
        middleware = MetricsMiddleware(app)

        request = MagicMock(spec=Request)
        request.headers = {"X-Broker-Priority": "interactive"}

        tier = middleware._extract_tier(request)
        assert tier == "interactive"

    def test_extract_tier_defaults_to_agent(self):
        """Middleware should default to 'agent' tier when header missing."""
        from bastion.middleware import MetricsMiddleware

        app = FastAPI()
        middleware = MetricsMiddleware(app)

        request = MagicMock(spec=Request)
        request.headers = {}

        tier = middleware._extract_tier(request)
        assert tier == "agent"

    def test_extract_tier_validates_known_tiers(self):
        """Middleware should reject invalid tier values."""
        from bastion.middleware import MetricsMiddleware

        app = FastAPI()
        middleware = MetricsMiddleware(app)

        request = MagicMock(spec=Request)
        request.headers = {"X-Broker-Priority": "invalid_tier"}

        tier = middleware._extract_tier(request)
        assert tier == "agent"  # Falls back to default

    def test_extract_tier_case_insensitive(self):
        """Middleware should handle case-insensitive tier names."""
        from bastion.middleware import MetricsMiddleware

        app = FastAPI()
        middleware = MetricsMiddleware(app)

        request = MagicMock(spec=Request)
        request.headers = {"X-Broker-Priority": "PIPELINE"}

        tier = middleware._extract_tier(request)
        assert tier == "pipeline"


def _request(method: str, path: str, headers: dict[str, str] | None = None) -> Request:
    return Request({
        "type": "http", "method": method, "path": path, "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    })


class TestMiddlewareIntegration:
    """Test that MetricsMiddleware records metrics on requests."""

    @pytest.mark.asyncio
    async def test_middleware_records_request(self):
        """Middleware should call record_request with extracted data."""
        from bastion.middleware import MetricsMiddleware, note_model

        # The proxy notes the model once it has read the body
        async def app(scope, receive, send):
            note_model(Request(scope), "qwen3:14b")
            await Response(content="ok", status_code=200)(scope, receive, send)

        request = _request("POST", "/api/generate", {"x-broker-priority": "interactive"})

        # Patch record_request in the middleware module where it's imported
        with patch("bastion.middleware.record_request") as mock_record:
            await MetricsMiddleware(app)(request.scope, AsyncMock(), AsyncMock())

            # Verify record_request was called
            mock_record.assert_called_once()
            call_args = mock_record.call_args

            assert call_args.kwargs["endpoint"] == "/api/generate"
            assert call_args.kwargs["status_code"] == 200
            assert call_args.kwargs["model"] == "qwen3:14b"
            assert call_args.kwargs["tier"] == "interactive"
            assert call_args.kwargs["duration"] > 0

    @pytest.mark.asyncio
    async def test_middleware_measures_duration(self):
        """Middleware should accurately measure request duration."""
        import asyncio

        from bastion.middleware import MetricsMiddleware

        # An app with a delay
        async def app(scope, receive, send):
            await asyncio.sleep(0.05)  # 50ms delay
            await Response(content="ok", status_code=200)(scope, receive, send)

        request = _request("GET", "/broker/status")

        with patch("bastion.middleware.record_request") as mock_record:
            await MetricsMiddleware(app)(request.scope, AsyncMock(), AsyncMock())

            # Duration should be at least 50ms
            call_args = mock_record.call_args
            assert call_args.kwargs["duration"] >= 0.05
