"""bastion-client against a running broker, over real sockets.

The client's own tests answer it with made-up replies, so they can't notice when the
broker says something the client does not understand. These can.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.live_broker import (
    REPO,
    LiveBroker,
    StandInOllama,
    free_port,
    made_up_card,
    running,
    stand_in_ollama,
)

CLIENT = REPO / "clients" / "bastion-client"
EXAMPLE = REPO / "examples" / "python-client" / "example.py"
KEY = "a-key-for-this-test"
MODEL = "llama3.1:8b"  # the one the example asks for

LOCKED = f"""
auth:
  enabled: true
  require_auth_loopback: true
  api_keys: ["{KEY}"]
"""

# Without this the broker waits eight seconds before it looks at the first new model.
NO_PAUSE = "scheduler: {swap_brake: {min_spacing_seconds: 0.1}}"


@pytest.fixture
def client_package(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The package from this checkout, without installing it."""
    monkeypatch.syspath_prepend(str(CLIENT))
    import bastion_client

    assert Path(bastion_client.__file__).is_relative_to(CLIENT)
    return bastion_client


@pytest.fixture
def ollama() -> Any:
    with stand_in_ollama({MODEL: 1.0, "huge:400b": 200.0}) as server:
        server.loaded.add(MODEL)
        yield server


def _broker(
    tmp_path: Path, ollama: StandInOllama, *, config: str = "", admin_port: int | None = None,
    readable: bool = True,
) -> Any:
    home = tmp_path / "home"
    home.mkdir()
    written = tmp_path / "broker.yaml"
    written.write_text(config or "{}")
    port = free_port()
    command = [sys.executable, "-m", "bastion", "--config", str(written),
               "--port", str(port), "--ollama-port", str(ollama.port)]
    if admin_port is not None:
        command += ["--admin-port", str(admin_port)]
    return running(command, port=port, home=home, admin_port=admin_port,
                   card=made_up_card(tmp_path / "card", readable=readable))


def test_a_broker_that_wants_a_key_gets_one(
    tmp_path: Path, ollama: StandInOllama, client_package: Any,
) -> None:
    with _broker(tmp_path, ollama, config=LOCKED) as live:
        with client_package.SyncBastionClient(base_url=live.url, api_key=KEY) as client:
            assert client.infer(MODEL, "Hello")["response"] == "a stand-in answer"
            assert client.check_vram().loaded_models == [MODEL]
        with (
            client_package.SyncBastionClient(base_url=live.url) as stranger,
            pytest.raises(client_package.BastionError) as refused,
        ):
            stranger.infer(MODEL, "Hello")
        assert refused.value.status_code == 401
        assert "Authorization" in str(refused.value), "it says what is missing"


def test_a_broker_with_two_ports_is_reached_on_both(
    tmp_path: Path, ollama: StandInOllama, client_package: Any,
) -> None:
    with (
        _broker(tmp_path, ollama, admin_port=free_port()) as live,
        client_package.SyncBastionClient(
            base_url=live.url, admin_url=live.admin_url,
        ) as client,
    ):
        assert live.admin_url != live.url
        assert client.infer(MODEL, "Hello")["done"] is True
        assert client.check_vram().gpu_state == "ok"
        assert client.declare_intent(model_sequence=[MODEL]).status == "registered"


def test_a_card_that_cant_be_read_is_not_an_empty_card(
    tmp_path: Path, ollama: StandInOllama, client_package: Any,
) -> None:
    """A caller who sees 0 GB in use starts the next batch on a card nobody can see."""
    with (
        _broker(tmp_path, ollama, readable=False) as live,
        client_package.SyncBastionClient(base_url=live.url) as client,
    ):
        vram = client.check_vram()
        assert vram.gpu_state == "unknown"
        assert (vram.total_vram_gb, vram.used_vram_gb, vram.free_vram_gb) == (None, None, None)
        assert vram.utilization_pct is None
        assert vram.loaded_models == [MODEL], "Ollama still answers"


async def test_a_model_larger_than_the_card_is_refused_at_once_with_the_reason(
    tmp_path: Path, ollama: StandInOllama, client_package: Any,
) -> None:
    """Also the second time, and without a wait that would not help."""
    with _broker(tmp_path, ollama, config=NO_PAUSE) as live:
        async with client_package.BastionClient(base_url=live.url) as client:
            for tries in (1, 2):
                with pytest.raises(client_package.BastionError) as refused:
                    async with asyncio.timeout(20):
                        await client.infer("huge:400b", "Hello")
                assert refused.value.reason_code == "vram_budget_exceeded"
                assert "huge:400b" in str(refused.value)
                assert _asked_for(live, "huge:400b") == tries, "each was sent only once"
                assert refused.value.retry_after is None


def _asked_for(live: LiveBroker, model: str) -> int:
    """How often the broker took a request for *model*, by its own log."""
    return live.log.read_text().count(f"→ /api/generate model={model} ")


def test_the_example_talks_to_the_broker_it_is_pointed_at(
    tmp_path: Path, ollama: StandInOllama,
) -> None:
    with _broker(tmp_path, ollama) as live:
        done = subprocess.run(
            [sys.executable, str(EXAMPLE)], capture_output=True, text=True, timeout=60,
            env={"PYTHONPATH": str(CLIENT), "BASTION_URL": live.url, "NO_PROXY": "*"},
        )
    assert done.returncode == 0, done.stderr
    assert "a stand-in answer" in done.stdout
