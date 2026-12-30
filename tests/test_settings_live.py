"""Settings that did nothing, or not what the guides say, seen from outside the broker.

Each test starts the program the way a user does (see ``live_cli_b``) and looks at its
answers, its log or the file it wrote.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml

from bastion.discovery import detect_models
from tests.live_cli_b import Broker, StandInCard, StandInOllama, broker, environment, free_port

GB = 1024**3


def _bastion(
    tmp_path: Path, env: dict[str, str], *arguments: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "bastion", *arguments], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=60, umask=0o022,
    )


def _ask_an_agent(running: Broker) -> dict[str, Any]:
    """Have one ``infer`` task done; give back the finished task."""
    task = running.post("/a2a/tasks", {
        "skill_id": "infer", "input_params": {"model": "small:1b", "prompt": "a secret question"},
    })
    name = task.get("task_id") or task["id"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = running.get(f"/a2a/tasks/{name}")
        if "completed" in json.dumps(found):
            return found
        time.sleep(0.1)
    raise AssertionError(f"the task did not finish: {found}\n{running.log()}")


def _audit(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """The last line of each kind in the audit log."""
    log = tmp_path / ".local" / "share" / "bastion" / "bastion-audit.jsonl"
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    return {line["event"]: line for line in lines}


# ── a config the broker's account can't read ────────────────────────────


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_config_it_may_not_read_is_said_in_one_sentence(tmp_path: Path) -> None:
    """--init-config makes a private file, and in a container BASTION is another user."""
    private = tmp_path / "broker.yaml"
    private.write_text("{}\n")
    private.chmod(0)
    done = _bastion(tmp_path, environment(tmp_path), "--config", str(private))
    assert done.returncode == 1
    assert "The config file can't be read" in done.stderr
    assert str(private) in done.stderr
    assert "Traceback" not in done.stderr


# ── the audit log ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("audit", "hashed", "text"),
    [
        ({"tier": 2}, True, False),
        ({"tier": 2, "content_hashing": False}, False, False),
        ({"tier": 3, "content_hashing": False}, False, True),
        ({"tier": 1}, False, False),
    ],
    ids=["tier 2", "tier 2, no hashes", "tier 3, no hashes", "tier 1"],
)
def test_the_audit_log_keeps_what_the_guide_says(
    audit: dict[str, Any], hashed: bool, text: bool, tmp_path: Path,
) -> None:
    card = StandInCard(tmp_path)
    with StandInOllama({"small:1b": GB}) as ollama:
        config = {"audit": audit, "a2a": {"enabled": True}}
        with broker(tmp_path, environment(tmp_path, card, ollama.port), config) as running:
            _ask_an_agent(running)
            running.post("/api/generate", {
                "model": "small:1b", "prompt": "a secret question", "stream": False,
            })
    lines = _audit(tmp_path)
    task = lines["a2a_infer_complete"]
    assert ("prompt_hash" in task, "response_hash" in task) == (hashed, hashed)
    assert (task.get("prompt_text") == "a secret question") is text
    # An ordinary request leaves no trace of its content, whatever the tier.
    request = lines["request_complete"]
    assert set(request) == {"timestamp", "event", "details"}
    assert set(request["details"]) == {
        "model", "endpoint", "tier", "queue_wait_seconds", "dispatch_duration_seconds",
        "streaming", "routing_applied", "status_code",
    }


# ── settings nobody reads ───────────────────────────────────────────────


def test_a_setting_without_effect_is_named_at_start_and_by_validate(tmp_path: Path) -> None:
    card = StandInCard(tmp_path)
    config = {
        "gpu": {"power_headroom_pct": 20},
        "scheduler": {"swap_brake": {"shed_when_infeasible": False}},
    }
    env = environment(tmp_path, card, free_port())
    with broker(tmp_path, env, config) as running:
        log = running.log()
        checked = _bastion(tmp_path, env, "--validate", "--config", "broker.yaml").stdout
    for said in (log, checked):
        assert "gpu.power_headroom_pct" in said
        assert "gpu.max_power_watts" in said, "what to set instead"
        assert "scheduler.swap_brake.shed_when_infeasible" in said


def test_tracing_that_is_switched_on_is_started(tmp_path: Path) -> None:
    """The section was documented and validated, and nothing ever read it."""
    card = StandInCard(tmp_path)
    with StandInOllama({"small:1b": GB}) as ollama:
        config = {
            "telemetry": {"enabled": True, "exporter": "console"}, "a2a": {"enabled": True},
        }
        with broker(tmp_path, environment(tmp_path, card, ollama.port), config) as running:
            _ask_an_agent(running)
            time.sleep(0.2)
            log = running.log()
    if importlib.util.find_spec("opentelemetry") and importlib.util.find_spec("opentelemetry.sdk"):
        assert '"name": "a2a.task.process"' in log
    else:
        assert "opentelemetry packages not installed" in log


# ── values that would leave a broker that answers nothing ───────────────


@pytest.mark.parametrize("key", ["max_concurrent_dispatches", "max_queue_size"])
def test_zero_is_refused_where_nothing_would_be_answered(key: str, tmp_path: Path) -> None:
    (tmp_path / "broker.yaml").write_text(yaml.safe_dump({"scheduler": {key: 0}}))
    env = environment(tmp_path, StandInCard(tmp_path), free_port())
    checked = _bastion(tmp_path, env, "--validate", "--config", "broker.yaml")
    assert checked.returncode == 1
    assert "[FAIL] Config" in checked.stdout
    assert key in checked.stdout


# ── always_allowed ──────────────────────────────────────────────────────


def test_always_allowed_is_no_way_around_the_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """The guide said "never refused". And --detect-models does not suggest the setting."""
    card = StandInCard(tmp_path)
    config = {
        "gpu": {"total_vram_gb": 8, "headroom_gb": 6},
        "models": {"small-embed": {"vram_gb": 3.0, "always_allowed": True}},
        "scheduler": {"swap_brake": {"min_spacing_seconds": 0.0}},
    }
    with StandInOllama({"small-embed": 3 * GB}) as ollama:
        with (
            broker(tmp_path, environment(tmp_path, card, ollama.port), config) as running,
            pytest.raises(urllib.error.HTTPError) as refused,
        ):
            running.post("/api/embed", {"model": "small-embed", "input": "x"})
        detect_models(ollama_port=ollama.port)
    assert refused.value.code == 503
    assert "vram_budget_exceeded" in refused.value.read().decode()
    said = capsys.readouterr().out
    assert "small-embed" in said and "always_allowed" not in said


# ── the listen address ──────────────────────────────────────────────────


@pytest.mark.parametrize("variable", ["BASTION_CONFIG_DIR", "XDG_CONFIG_HOME"])
def test_a_refused_start_names_the_file_the_address_came_from(
    variable: str, tmp_path: Path,
) -> None:
    """0.6.0 wrote a file there and never read it; now it can stop the start."""
    if variable == "XDG_CONFIG_HOME" and Path("/etc/bastion/broker.yaml").exists():
        pytest.skip("this host has a system-wide config, which comes first")
    folder = tmp_path / "conf"
    path = folder / "broker.yaml" if variable == "BASTION_CONFIG_DIR" else (
        folder / "bastion" / "broker.yaml")
    path.parent.mkdir(parents=True)
    path.write_text("server:\n  host: 0.0.0.0\n")
    env = environment(tmp_path, StandInCard(tmp_path), free_port(), **{variable: str(folder)})
    port = str(free_port())
    refused = _bastion(tmp_path, env, "--port", port)
    assert refused.returncode == 1
    assert "Refusing to start" in refused.stderr
    assert f"server.host in {path}" in refused.stderr
    by_flag = _bastion(tmp_path, env, "--port", port, "--host", "0.0.0.0")
    assert "from --host" in by_flag.stderr
    checked = _bastion(tmp_path, env, "--validate", "--port", port)
    assert f"server.host in {path}" in checked.stdout


# ── the file that holds the keys ────────────────────────────────────────


def test_the_generated_config_is_private(tmp_path: Path) -> None:
    env = environment(tmp_path, StandInCard(tmp_path), free_port())
    made = _bastion(tmp_path, env, "--init-config")
    assert made.returncode == 0, made.stderr
    path = tmp_path / ".config" / "bastion" / "broker.yaml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert yaml.safe_load(path.read_text())["server"]["host"] == "127.0.0.1"
