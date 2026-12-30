"""``--validate`` names installed models the broker cannot size or bound.

An installed model missing from ``models[]`` is booked by estimate. Its
``num_ctx`` on ``/api/*`` falls back to ``request_overrides.default_num_ctx``;
when that is null too, a long context baked into its Modelfile (a ``-128k``
tag) applies in full while no VRAM booking counts the KV cache it needs. Four
such tags sat installed and unregistered on the reference machine, and nothing
said so.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from bastion.models import BrokerConfig, ModelInfo, RequestOverrides
from bastion.validate import (
    CheckResult,
    CheckStatus,
    assess_context_size,
    assess_model_registry,
    check_model_registry,
    run_all_checks,
)


def _config(models: dict[str, ModelInfo] | None = None, **kw: Any) -> BrokerConfig:
    return BrokerConfig(models=models or {}, **kw)


# The shipped default (4096) bounds every model on /api/*; null it to model a
# config in which the Modelfile's own context applies.
_NO_GLOBAL_CTX = RequestOverrides(default_num_ctx=None)


_GRANITE = {"granite4.2:8b": ModelInfo(vram_gb=5.5, default_num_ctx=4096)}


class TestAssessRegistry:
    def test_all_installed_models_registered_passes(self) -> None:
        registry, _context = assess_model_registry({"granite4.2:8b": None}, _config(_GRANITE))

        assert registry.status == CheckStatus.PASS

    def test_an_unregistered_model_is_named(self) -> None:
        registry, _context = assess_model_registry(
            {"granite4.2:8b": None, "granite4.2:8b-128k": 131072}, _config(_GRANITE),
        )

        assert registry.status == CheckStatus.WARN
        assert "granite4.2:8b-128k" in registry.message
        assert "1 installed model" in registry.message

    def test_a_latest_tag_matches_an_untagged_registry_key(self) -> None:
        config = _config({"nomic-embed-text": ModelInfo(vram_gb=0.4)})

        registry, _context = assess_model_registry({"nomic-embed-text:latest": None}, config)

        assert registry.status == CheckStatus.PASS


class TestRegistryWording:
    def test_the_warning_names_the_context_unregistered_models_run_at(self) -> None:
        """Under the shipped default the proxy injects 4096; the text must say so."""
        registry, _context = assess_model_registry({"x:8b": None}, _config())

        assert "4096" in registry.message
        assert "no num_ctx injected" not in registry.message

    def test_with_no_global_default_the_warning_says_none_is_injected(self) -> None:
        registry, _context = assess_model_registry(
            {"x:8b": None}, _config(request_overrides=_NO_GLOBAL_CTX),
        )

        assert "no num_ctx injected" in registry.message


class TestAssessBuiltinContext:
    def test_a_long_builtin_context_the_broker_does_not_override_is_flagged(self) -> None:
        _registry, context = assess_model_registry(
            {"granite4.2:8b-128k": 131072},
            _config(_GRANITE, request_overrides=_NO_GLOBAL_CTX),
        )

        assert context.status == CheckStatus.WARN
        assert "granite4.2:8b-128k" in context.message
        assert "131072" in context.message

    def test_a_registered_default_num_ctx_of_zero_falls_through_and_is_flagged(
        self,
    ) -> None:
        """The proxy only injects a truthy per-model default; 0 means unset."""
        config = _config(
            {"long:8b": ModelInfo(vram_gb=16.0, default_num_ctx=0)},
            request_overrides=_NO_GLOBAL_CTX,
        )

        _registry, context = assess_model_registry({"long:8b": 131072}, config)

        assert context.status == CheckStatus.WARN

    def test_a_registered_default_num_ctx_overrides_the_builtin(self) -> None:
        config = _config(
            {"long:8b": ModelInfo(vram_gb=16.0, default_num_ctx=131072)},
            request_overrides=_NO_GLOBAL_CTX,
        )

        _registry, context = assess_model_registry({"long:8b": 131072}, config)

        assert context.status == CheckStatus.PASS

    def test_the_shipped_global_default_bounds_every_builtin(self) -> None:
        config = _config()  # request_overrides.default_num_ctx = 4096

        _registry, context = assess_model_registry({"long:8b": 131072}, config)

        assert context.status == CheckStatus.PASS

    def test_an_ordinary_builtin_context_is_not_flagged(self) -> None:
        _registry, context = assess_model_registry({"plain:8b": 8192}, _config())

        assert context.status == CheckStatus.PASS


class TestContextSize:
    """A model whose own context is larger than the one sent forgets without a word."""

    def test_a_model_that_gets_less_than_its_own_context_is_named(self) -> None:
        result = assess_context_size({"long:8b": 32768, "plain:8b": None}, _config())

        assert result.status == CheckStatus.WARN
        assert "long:8b (its own is 32768, it gets 4096)" in result.message
        assert "plain:8b" not in result.message
        assert "without an error" in result.message

    def test_the_models_own_entry_decides_over_the_general_setting(self) -> None:
        """An entry with nothing but a size stands for 4096."""
        config = _config(
            {
                "long:8b": ModelInfo(vram_gb=9.0, default_num_ctx=32768),
                "short:8b": ModelInfo(vram_gb=5.0),
            },
            request_overrides=RequestOverrides(default_num_ctx=65536),
        )

        result = assess_context_size({"long:8b": 32768, "short:8b": 32768}, config)

        assert result.status == CheckStatus.WARN
        assert "short:8b (its own is 32768, it gets 4096)" in result.message
        assert "long:8b" not in result.message

    def test_the_size_is_said_even_when_no_model_gets_less(self) -> None:
        result = assess_context_size({"plain:8b": None, "small:1b": 2048}, _config())

        assert result.status == CheckStatus.PASS
        assert "4096 tokens" in result.message

    def test_with_no_general_setting_ollama_decides(self) -> None:
        config = _config(request_overrides=_NO_GLOBAL_CTX)

        result = assess_context_size({"long:8b": 32768}, config)

        assert result.status == CheckStatus.PASS
        assert "Ollama decides" in result.message


def _response(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=payload, request=httpx.Request("GET", "http://mock"))


class TestCheckModelRegistry:
    @pytest.mark.asyncio
    async def test_reads_installed_models_and_their_builtin_context_from_ollama(self) -> None:
        shown: list[str] = []

        async def fake_get(self: object, url: str, **_kw: Any) -> httpx.Response:
            assert url.endswith("/api/tags")
            return _response({"models": [
                {"name": "granite4.2:8b"}, {"name": "granite4.2:8b-128k"},
            ]})

        async def fake_post(self: object, url: str, **kw: Any) -> httpx.Response:
            assert url.endswith("/api/show")
            name = kw["json"]["model"]
            shown.append(name)
            params = "num_ctx                        131072\ntemperature 1" if "128k" in name \
                else "temperature 1"
            return _response({"parameters": params})

        with patch("httpx.AsyncClient.get", fake_get), \
             patch("httpx.AsyncClient.post", fake_post):
            registry, context, _size = await check_model_registry(
                _config(_GRANITE, request_overrides=_NO_GLOBAL_CTX),
                port=11435, host="127.0.0.1",
            )

        assert registry.status == CheckStatus.WARN
        assert context.status == CheckStatus.WARN
        assert "131072" in context.message
        assert sorted(shown) == ["granite4.2:8b", "granite4.2:8b-128k"]

    @pytest.mark.asyncio
    async def test_unreachable_ollama_warns_rather_than_passing(self) -> None:
        async def fake_get(self: object, url: str, **_kw: Any) -> httpx.Response:
            raise httpx.ConnectError("unreachable")

        with patch("httpx.AsyncClient.get", fake_get):
            results = await check_model_registry(_config(), port=11435, host="127.0.0.1")

        assert [r.status for r in results] == [CheckStatus.WARN, CheckStatus.WARN]
        assert all("could not query" in r.message for r in results)

    @pytest.mark.asyncio
    async def test_run_all_checks_includes_both_registry_checks(self) -> None:
        canned = [
            CheckResult("Model registry", CheckStatus.PASS, "ok"),
            CheckResult("Built-in context", CheckStatus.PASS, "ok"),
        ]
        with patch("bastion.validate.check_model_registry", AsyncMock(return_value=canned)):
            results = await run_all_checks(ollama_port=11435, bastion_port=11434)

        names = [r.name for r in results]
        assert "Model registry" in names
        assert "Built-in context" in names


def _two_models_get(names: list[str]):
    async def fake_get(self: object, url: str, **_kw: Any) -> httpx.Response:
        return _response({"models": [{"name": n} for n in names]})
    return fake_get


class TestPerModelReads:
    @pytest.mark.asyncio
    async def test_one_unreadable_model_is_named_without_discarding_the_rest(self) -> None:
        async def fake_post(self: object, url: str, **kw: Any) -> httpx.Response:
            if kw["json"]["model"] == "bad:8b":
                raise httpx.ReadTimeout("slow")
            return _response({"parameters": "num_ctx 131072"})

        with patch("httpx.AsyncClient.get", _two_models_get(["bad:8b", "long:8b-128k"])), \
             patch("httpx.AsyncClient.post", fake_post):
            registry, context, _size = await check_model_registry(
                _config(request_overrides=_NO_GLOBAL_CTX), port=11435, host="127.0.0.1",
            )

        assert "could not query" not in registry.message
        assert "bad:8b" in registry.message and "long:8b-128k" in registry.message
        assert context.status == CheckStatus.WARN
        assert "long:8b-128k (131072)" in context.message
        assert "bad:8b" in context.message

    @pytest.mark.asyncio
    async def test_a_non_200_show_is_reported_not_passed(self) -> None:
        async def fake_post(self: object, url: str, **kw: Any) -> httpx.Response:
            return httpx.Response(404, json={}, request=httpx.Request("POST", "http://mock"))

        with patch("httpx.AsyncClient.get", _two_models_get(["gone:8b"])), \
             patch("httpx.AsyncClient.post", fake_post):
            _registry, context, _size = await check_model_registry(
                _config(), port=11435, host="127.0.0.1",
            )

        assert context.status == CheckStatus.WARN
        assert "gone:8b" in context.message


class TestConfigPath:
    @pytest.mark.asyncio
    async def test_run_all_checks_judges_the_registry_against_the_given_config(
        self, tmp_path: Path,
    ) -> None:
        """--validate --config must check the file the service runs, not a search result."""
        cfg_file = tmp_path / "broker.yaml"
        cfg_file.write_text('models:\n  "only:8b":\n    vram_gb: 5.0\n')
        seen: dict[str, set[str]] = {}

        async def fake_check(config: BrokerConfig, **_kw: Any) -> tuple[CheckResult, ...]:
            seen["models"] = set(config.models)
            return (
                CheckResult("Model registry", CheckStatus.PASS, "ok"),
                CheckResult("Built-in context", CheckStatus.PASS, "ok"),
            )

        with patch("bastion.validate.check_model_registry", fake_check):
            await run_all_checks(ollama_port=11435, bastion_port=11434, config_path=cfg_file)

        assert seen["models"] == {"only:8b"}
