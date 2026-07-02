"""E2E test for ADR-006 call-7: live broker restart via the control endpoint.

Spawns a real broker subprocess on a scratch port, POSTs
``/broker/control/restart``, and verifies the graceful in-place re-exec:
same PID (``execv`` preserves it), uptime reset, serving again afterwards.
Also exercises the DNS-rebinding guard on the live HTTP surface.

Gated behind ``BASTION_E2E=1`` like the stress suite — it binds a TCP port
and runs a full broker (Ollama absent is fine; the broker degrades
gracefully). The unit-level contract lives in ``test_control_restart.py``;
this test exists because the process-level behaviour (uvicorn re-raising
the captured SIGTERM after graceful shutdown — absorbed by
``_absorb_sigterm`` so ``_maybe_reexec`` is reached) is invisible to
in-process tests.

Run:
    BASTION_E2E=1 python -m pytest tests/test_e2e_restart.py -v -s
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("BASTION_E2E") != "1",
    reason="e2e restart suite is opt-in: set BASTION_E2E=1 to run",
)

PORT = 18435
BASE = f"http://127.0.0.1:{PORT}"
REPO_ROOT = Path(__file__).resolve().parent.parent


def _req(
    path: str,
    method: str = "GET",
    headers: dict | None = None,
    timeout: float = 3.0,
) -> tuple[int, str]:
    request = urllib.request.Request(
        f"{BASE}{path}", method=method, headers=headers or {}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def _wait_up(deadline_s: float = 30.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            status, _ = _req("/broker/livez", timeout=1.0)
            if status == 200:
                return True
        except Exception:
            time.sleep(0.5)
    return False


@pytest.fixture
def live_broker(tmp_path: Path) -> Iterator[subprocess.Popen]:
    log = (tmp_path / "broker.log").open("w")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "bastion",
            "--config", str(REPO_ROOT / "config" / "broker.yaml"),
            "--port", str(PORT), "--log-level", "WARNING",
        ],
        stdout=log, stderr=log, env=env, cwd=REPO_ROOT,
    )
    try:
        assert _wait_up(), "broker did not come up on the scratch port"
        yield proc
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        log.close()


def test_control_restart_reexecs_in_place(live_broker: subprocess.Popen) -> None:
    pid_before = live_broker.pid
    time.sleep(3)  # accrue uptime so the post-restart reset is measurable
    _, body = _req("/broker/status")
    uptime_before = json.loads(body)["uptime_seconds"]

    status, body = _req("/broker/control/restart", method="POST")
    assert status == 202
    assert json.loads(body)["status"] == "restarting"

    time.sleep(2)  # SIGTERM -> graceful shutdown -> execv
    assert _wait_up(), "re-exec'd broker never came back up"
    assert live_broker.poll() is None, "process exited instead of re-exec'ing"
    assert live_broker.pid == pid_before  # execv preserves the PID

    _, body = _req("/broker/status")
    assert json.loads(body)["uptime_seconds"] < uptime_before


def test_rebind_guard_live(live_broker: subprocess.Popen) -> None:
    status, _ = _req("/broker/livez", headers={"Host": "evil.example"})
    assert status == 400

    status, _ = _req(
        "/broker/drain", method="POST",
        headers={"Origin": "http://evil.example"},
    )
    assert status == 403
