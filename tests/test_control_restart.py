"""Tests for ADR-006 slice 5 (call-7): POST /broker/control/restart.

The auth-gated control endpoint replaces the dashboard's ``sudo -n systemctl
restart`` shellout — the last privileged escape hatch around the auth layer.
Contract:

* 202 + ``{"status": "restarting"}`` and the registered restart handler is
  invoked AFTER the response is sent (BackgroundTasks).
* 503 when no handler is registered (broker embedded / not launched via
  ``python -m bastion``) — fail loud, never pretend a restart is coming.
* Inherits the broker_router admin auth: loopback exempt by default,
  non-loopback requires the on-disk bearer token (ADR-006 slice 2).
* Emits a ``control_restart`` audit record.
* Exposed by BOTH app factories (routes are defined twice in server.py).

The re-exec plumbing in ``bastion.__main__`` is unit-tested here too:
``_request_self_restart`` flags + SIGTERMs the current process (uvicorn's
graceful shutdown), and ``_maybe_reexec`` re-execs the original argv only
when the flag is set.

Config-dir isolation comes from the autouse ``_isolate_bastion_config_dir``
fixture in conftest.
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import bastion.__main__ as main_mod
import bastion.server as server_mod
from bastion.auth import issue_token
from bastion.dashboard.client import BastionClient
from bastion.models import AuthConfig, BrokerConfig
from bastion.paths import token_path
from bastion.server import create_admin_app, create_app, set_restart_handler
from tests.live_run_a import LiveBroker, free_port

LOOPBACK = "127.0.0.1"
REMOTE = "203.0.113.7"  # TEST-NET-3, guaranteed non-loopback


@pytest.fixture(autouse=True)
def _reset_restart_state():
    """Restart handler + re-exec flag are module state — never leak across tests."""
    yield
    set_restart_handler(None)
    main_mod._restart_requested = False
    server_mod._restart_in_progress = False


def _client(
    auth: AuthConfig | None = None,
    *,
    client_host: str = LOOPBACK,
    factory=create_app,
) -> TestClient:
    config = BrokerConfig()
    if auth is not None:
        config.auth = auth
    app = factory(config)
    return TestClient(app, client=(client_host, 12345))


# ---------------------------------------------------------------------------
# Endpoint contract
# ---------------------------------------------------------------------------


class TestControlRestartEndpoint:
    def test_no_handler_returns_503(self) -> None:
        client = _client()
        resp = client.post("/broker/control/restart")
        assert resp.status_code == 503
        assert "restart" in resp.json()["error"].lower()

    def test_202_and_handler_runs_after_response(self) -> None:
        calls: list[str] = []
        set_restart_handler(lambda: calls.append("restart"))
        client = _client()
        resp = client.post("/broker/control/restart")
        assert resp.status_code == 202
        assert resp.json()["status"] == "restarting"
        # TestClient runs BackgroundTasks before returning — handler fired once.
        assert calls == ["restart"]

    def test_non_loopback_without_credentials_is_401(self) -> None:
        calls: list[str] = []
        set_restart_handler(lambda: calls.append("restart"))
        issue_token()
        client = _client(AuthConfig(enabled=True), client_host=REMOTE)
        resp = client.post("/broker/control/restart")
        assert resp.status_code == 401
        assert calls == []  # auth failure must never trigger a restart

    def test_non_loopback_with_disk_token_is_202(self) -> None:
        calls: list[str] = []
        set_restart_handler(lambda: calls.append("restart"))
        issue_token()
        token = token_path().read_text(encoding="ascii").strip()
        client = _client(AuthConfig(enabled=True), client_host=REMOTE)
        resp = client.post(
            "/broker/control/restart",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 202
        assert calls == ["restart"]

    def test_loopback_exempt_when_auth_enabled(self) -> None:
        set_restart_handler(lambda: None)
        issue_token()
        client = _client(AuthConfig(enabled=True), client_host=LOOPBACK)
        assert client.post("/broker/control/restart").status_code == 202

    def test_emits_audit_record(self) -> None:
        set_restart_handler(lambda: None)
        with patch("bastion.audit.emit") as emit:
            client = _client()
            assert client.post("/broker/control/restart").status_code == 202
        events = [call.args[0] for call in emit.call_args_list]
        assert "control_restart" in events

    def test_admin_app_also_exposes_endpoint(self) -> None:
        calls: list[str] = []
        set_restart_handler(lambda: calls.append("restart"))
        client = _client(factory=create_admin_app)
        resp = client.post("/broker/control/restart")
        assert resp.status_code == 202
        assert calls == ["restart"]


# ---------------------------------------------------------------------------
# Re-exec plumbing (bastion.__main__)
# ---------------------------------------------------------------------------


class TestSelfRestartPlumbing:
    def test_request_self_restart_flags_and_sigterms(self) -> None:
        with patch.object(main_mod.os, "kill") as kill:
            main_mod._request_self_restart()
        assert main_mod._restart_requested is True
        kill.assert_called_once_with(os.getpid(), signal.SIGTERM)

    def test_reexec_argv_is_the_command_it_was_started_with(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            sys, "orig_argv", ["python", "-I", "/x/bin/bastion", "--config", "b.yaml"]
        )
        assert main_mod._reexec_argv() == [
            sys.executable, "-I", "/x/bin/bastion", "--config", "b.yaml",
        ]

    def test_maybe_reexec_noop_without_flag(self) -> None:
        with patch.object(main_mod.os, "execv") as execv:
            main_mod._maybe_reexec()
        execv.assert_not_called()

    def test_maybe_reexec_execs_when_flagged(self) -> None:
        main_mod._restart_requested = True
        with patch.object(main_mod.os, "execv") as execv:
            main_mod._maybe_reexec()
        execv.assert_called_once()
        path, argv = execv.call_args.args
        assert path == sys.executable
        assert argv == [sys.executable, *sys.orig_argv[1:]]


def test_a_restart_runs_no_file_from_the_folder_it_was_started_in(tmp_path: Path) -> None:
    """The ``bastion`` command does not look there for modules; ``python -m`` does.

    A project folder can well hold a ``queue.py``. In a folder others can write to,
    a restart would run their code as the user of the broker.
    """
    command = tmp_path / "bastion-command"
    command.write_text("from bastion.__main__ import main\nmain()\n")
    project = tmp_path / "project"
    project.mkdir()
    for name in ("yaml.py", "queue.py"):
        (project / name).write_text(f"print('FOREIGN {name} RUNS')\nraise SystemExit(42)\n")
    with LiveBroker(
        tmp_path, free_port(), command=[sys.executable, str(command)], cwd=project,
    ) as broker:
        assert broker.post("/broker/control/restart", {})[0] == 202
        broker.wait_until(
            lambda: broker.process.poll() is not None
            or broker.log.count("Application startup complete") == 2,
        )
        assert "FOREIGN" not in broker.log
        assert broker.process.poll() is None
        broker.wait_until(broker._is_up)


# ---------------------------------------------------------------------------
# Dashboard client
# ---------------------------------------------------------------------------


class TestDashboardClientPostRestart:
    @pytest.mark.asyncio
    async def test_posts_control_restart_and_returns_json(self) -> None:
        client = BastionClient("http://test")
        resp = MagicMock(status_code=202)
        resp.json = MagicMock(return_value={"status": "restarting"})
        resp.raise_for_status = MagicMock(return_value=None)
        client._client.post = AsyncMock(return_value=resp)

        result = await client.post_restart()

        assert result == {"status": "restarting"}
        url = client._client.post.call_args.args[0]
        assert url.endswith("/broker/control/restart")

    @pytest.mark.asyncio
    async def test_raises_on_http_error(self) -> None:
        client = BastionClient("http://test")
        resp = MagicMock(status_code=503)
        resp.raise_for_status = MagicMock(
            side_effect=Exception("503 Service Unavailable")
        )
        client._client.post = AsyncMock(return_value=resp)

        with pytest.raises(Exception, match="503"):
            await client.post_restart()


# ---------------------------------------------------------------------------
# Systemd contract: an in-process re-exec must NOT send STOPPING=1
# ---------------------------------------------------------------------------


class TestRestartSuppressesSystemdStopping:
    """Regression for the 2026-07-03 SIGKILL loop (journal-confirmed).

    ADR-006 call-7 re-execs in place (``os.execv`` preserves the PID). If the
    graceful-shutdown path tells systemd ``STOPPING=1``, systemd enters
    ``stop-sigterm``, waits ``TimeoutStopSec``, and SIGKILLs the still-alive
    PID (``Failed with result 'timeout'``) — a real outage window + a burned
    ``StartLimitBurst`` slot. So a *restart* must suppress ``STOPPING=1`` while
    a *genuine stop* must still send it (systemd needs the honest signal).
    """

    def test_request_self_restart_marks_restart_in_progress(self) -> None:
        assert server_mod._restart_in_progress is False
        with patch.object(main_mod.os, "kill"):
            main_mod._request_self_restart()
        assert server_mod._restart_in_progress is True

    def test_shutdown_notify_suppressed_during_restart(self) -> None:
        with patch.object(server_mod, "notify_stopping") as ns:
            server_mod.mark_restart_in_progress()
            server_mod._shutdown_notify()
        ns.assert_not_called()

    def test_shutdown_notify_sent_on_genuine_stop(self) -> None:
        with patch.object(server_mod, "notify_stopping") as ns:
            server_mod._shutdown_notify()  # flag stays False
        ns.assert_called_once()

    def test_no_stopping_datagram_reaches_notify_socket_on_restart(
        self, tmp_path, monkeypatch
    ) -> None:
        """Faithful reproduction: drive the real sd_notify unix socket."""
        import socket as _socket

        import bastion.watchdog as wd

        sockpath = str(tmp_path / "notify.sock")
        try:  # sandboxed CI may forbid AF_UNIX socket creation/bind entirely
            srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_DGRAM)
            srv.bind(sockpath)
        except OSError as exc:
            pytest.skip(f"AF_UNIX datagram socket not permitted here: {exc}")
        srv.settimeout(0.3)
        monkeypatch.setenv("NOTIFY_SOCKET", sockpath)
        assert wd.init_watchdog() is True
        try:
            # Re-exec path: systemd must receive nothing (no STOPPING=1).
            server_mod.mark_restart_in_progress()
            server_mod._shutdown_notify()
            with pytest.raises(_socket.timeout):
                srv.recv(64)

            # Genuine stop: STOPPING=1 must still be delivered.
            server_mod._restart_in_progress = False
            server_mod._shutdown_notify()
            assert srv.recv(64) == b"STOPPING=1"
        finally:
            srv.close()
            wd._socket = None
            wd._notify_addr = None
