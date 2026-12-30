"""``/broker/status`` and ``--validate`` say when /v1 traffic is unscheduled.

The proxy counts every /v1 inference call it forwards without scheduling;
both status routes (single-port and the two-port admin app) expose the count
as ``openai_routes``, and ``--validate`` warns when the config turns the
translation off altogether.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from bastion.models import BrokerConfig, GPUStatus, ProxyConfig
from bastion.proxy import OllamaProxy
from bastion.server import create_admin_app, create_app
from bastion.validate import CheckStatus, check_openai_routes, run_all_checks


def _status(app) -> dict:
    with tempfile.TemporaryDirectory() as tmpdir:
        audit_path = os.path.join(tmpdir, "bastion-audit.jsonl")
        with (
            patch("bastion.paths.audit_log_path", return_value=audit_path),
            # No nvidia-smi subprocess: it outlives the test client's event loop.
            patch("bastion.server.query_gpu_status", AsyncMock(return_value=GPUStatus())),
            TestClient(app) as client,
        ):
            resp = client.get("/broker/status")
    assert resp.status_code == 200
    return resp.json()


class TestStatus:
    def test_single_port_status_carries_the_openai_block(self):
        block = _status(create_app(BrokerConfig()))["openai_routes"]
        assert block["translation"] is True
        assert block["translated_routes"] == [
            "/v1/chat/completions", "/v1/completions", "/v1/embeddings",
        ]
        assert block["unscheduled_requests"] == 0
        assert block["warning"] is None

    def test_two_port_admin_status_reports_the_shared_proxy(self):
        config = BrokerConfig(proxy=ProxyConfig(openai_translation=False))
        with patch("bastion.server._proxy", OllamaProxy(config)):
            block = _status(create_admin_app(config))["openai_routes"]
        assert block["translation"] is False
        assert "translation is off" in block["warning"]


class TestValidate:
    def test_default_passes_and_points_at_status_for_the_rest(self):
        result = check_openai_routes(BrokerConfig())
        assert result.name == "OpenAI routes"
        assert result.status == CheckStatus.PASS
        assert "/v1/chat/completions" in result.message
        assert "/broker/status" in result.message

    def test_translation_off_warns(self):
        result = check_openai_routes(
            BrokerConfig(proxy=ProxyConfig(openai_translation=False)),
        )
        assert result.status == CheckStatus.WARN
        assert "unscheduled" in result.message
        assert "openai_translation" in result.message

    def test_translation_off_with_refuse_says_refused_not_unscheduled(self):
        result = check_openai_routes(BrokerConfig(proxy=ProxyConfig(
            openai_translation=False, openai_unscheduled="refuse",
        )))
        assert result.status == CheckStatus.WARN
        assert "refused" in result.message
        assert "unscheduled" not in result.message

    def test_refuse_policy_says_the_rest_are_refused(self):
        result = check_openai_routes(
            BrokerConfig(proxy=ProxyConfig(openai_unscheduled="refuse")),
        )
        assert result.status == CheckStatus.PASS
        assert "refused" in result.message

    @pytest.mark.asyncio
    async def test_run_all_checks_reads_the_service_config(self, tmp_path: Path):
        cfg = tmp_path / "broker.yaml"
        cfg.write_text("proxy:\n  openai_translation: false\n")
        results = await run_all_checks(
            ollama_port=1, bastion_port=2, config_path=cfg,
        )
        (openai,) = [r for r in results if r.name == "OpenAI routes"]
        assert openai.status == CheckStatus.WARN
