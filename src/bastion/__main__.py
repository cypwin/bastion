"""CLI entry point for BASTION.

Usage:
    python -m bastion                    # Start with default config
    python -m bastion --config my.yaml   # Start with custom config
    python -m bastion --port 11434       # Override listen port
    python -m bastion --admin-port 9999  # Two-port mode (admin on 9999)
    python -m bastion diagnose           # What uses this machine right now
    bastion                              # If installed via pip
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import ipaddress
import logging
import math
import os
import re
import signal
import sys
from collections.abc import Mapping
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

import uvicorn

import bastion

if TYPE_CHECKING:
    from bastion.models import BrokerConfig
    from bastion.stress import StressConfig

logger = logging.getLogger(__name__)


def _covers_many_addresses(entry: str) -> bool:
    """Whether a ``trusted_proxies`` entry is ``*`` or a network, not one address."""
    if entry == "*":
        return True
    try:
        return ipaddress.ip_network(entry).num_addresses > 1
    except ValueError:  # a name, or a typing error: uvicorn compares it as plain text
        return False


# All but the tab: C0, DEL, C1 and the two Unicode line ends.
_CONTROL = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]")


# Enough for a list of models or an error with its reason.
_MAX_VALUE = 2000


def _tame(value: object) -> object:
    """``value`` as it is, or its text cut to length, every control character written out."""
    text = str(value)
    if len(text) <= _MAX_VALUE and not _CONTROL.search(text):
        return value
    if len(text) > _MAX_VALUE:
        text = f"{text[:_MAX_VALUE]}... ({len(text)} characters)"
    return _CONTROL.sub(lambda found: found[0].encode("unicode_escape").decode(), text)


class _LineFormatter(logging.Formatter):
    """Writes out the control characters in the values of a log message, and cuts long ones.

    A client chooses some of them, such as its own name. A line break in one would
    start a line that looks as if the broker had written it, and one as long as a
    request body may be would fill the log. The broker's own text around them, and a
    traceback, stay as they are.
    """

    def format(self, record: logging.LogRecord) -> str:
        record = copy.copy(record)
        if isinstance(record.args, Mapping):
            record.args = {key: _tame(v) for key, v in record.args.items()}
        elif record.args:
            record.args = tuple(_tame(v) for v in record.args)
        else:
            record.msg = _tame(record.msg)
        return super().format(record)


def _security_banner_lines(config: BrokerConfig) -> list[str]:
    """Return warning lines for insecure server configuration, or an empty list.

    Checks 1 to 3 apply to a public bind only. Check 4 applies to every bind, because
    a proxy usually reaches the broker over loopback.
    1. Auth disabled or no API keys configured.
    2. A2A enabled with no tokens — agents need the broker's own key.
    3. Rate limiting disabled — GPU saturation risk (applies to all proxy traffic).
    4. A trusted_proxies entry that covers more than one address.
    """
    warnings: list[str] = []
    host = config.server.host
    from bastion.auth import is_public_bind
    from bastion.paths import token_path

    auth_on = config.auth.enabled
    keys_configured = bool(config.auth.api_keys) or token_path().exists()

    # Compute once; reused by all three checks below.
    public_bind = is_public_bind(host)

    # Check 1: auth disabled or no API keys on public bind.
    if public_bind and (not auth_on or not keys_configured):
        warnings.append("=" * 72)
        warnings.append("*** SECURITY WARNING ***")
        if not auth_on:
            warnings.append(
                f"  Listening on {host}:{config.server.port} with auth is disabled."
            )
        else:
            warnings.append(
                f"  Listening on {host}:{config.server.port} with auth.enabled=true "
                "but no api_keys configured and no token: only programs on this "
                "machine get in until you run `bastion init`."
            )
        warnings.append(
            "  Anyone who can reach this port can run inference against your GPU."
        )
        warnings.append(
            "  To secure: set auth.enabled: true + auth.api_keys: [\"<key>\"] in broker.yaml,"
        )
        warnings.append(
            "  OR restrict server.host to 127.0.0.1 for localhost-only."
        )
        warnings.append("=" * 72)

    # Check 2: A2A enabled but no tokens configured — the broker's own key opens it.
    if public_bind and config.a2a.enabled and not config.a2a.tokens:
        warnings.append("-" * 72)
        warnings.append("A2A endpoints (/a2a/*) take the broker's own key: a2a.tokens is empty.")
        warnings.append(
            "  An agent that holds it can also drain and restart the broker. "
            "Set a2a.tokens in broker.yaml to give agents a key of their own."
        )
        warnings.append("-" * 72)

    # Check 3: Rate limiting disabled on a public bind — GPU saturation risk.
    if public_bind and not config.rate_limit.enabled:
        warnings.append("-" * 72)
        warnings.append("Rate limiting is DISABLED on a public bind.")
        warnings.append(
            "  A single client can saturate your GPU. "
            "Set rate_limit.enabled: true in broker.yaml to throttle per-IP."
        )
        warnings.append("-" * 72)

    # Check 4: more machines than the proxy are believed about their address.
    wide = [entry for entry in config.rate_limit.trusted_proxies if _covers_many_addresses(entry)]
    if wide:
        warnings.append(
            f"rate_limit.trusted_proxies covers more than single addresses: {', '.join(wide)}. "
            "Every machine in there can make up an address in X-Forwarded-For, and so escape "
            "the rate limit and the lockout after wrong tokens. List only the proxy's own "
            "address if you can."
        )

    return warnings


# The example config: inside the package in a wheel, in config/ in a checkout.
_EXAMPLE_CONFIG_PLACES: tuple[Path, ...] = (
    Path(__file__).resolve().parent / "broker.example.yaml",
    Path(__file__).resolve().parents[2] / "config" / "broker.example.yaml",
)


def _generate_config() -> None:
    """Write a starter config: a copy of the example, which detects the GPU itself."""
    from bastion.paths import config_dir

    dest = config_dir() / "broker.yaml"
    if dest.exists():
        print(f"Config already exists: {dest}")
        print("Remove it first if you want to regenerate.")
        return

    example = next((place for place in _EXAMPLE_CONFIG_PLACES if place.is_file()), None)
    if example is None:
        print(
            "This installation is missing its example config (broker.example.yaml). "
            "Reinstall with: pip install --force-reinstall bastion-broker",
            file=sys.stderr,
        )
        sys.exit(1)
    # Contents only: a package folder may hold it read-only. Private from the first byte,
    # because the guides have people put their keys in this file.
    with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as private:
        private.write(example.read_bytes())
    print(f"Config written to {dest}")
    print("Edit to customize, then start BASTION with: bastion")
    print("Run `bastion --detect-models` to discover installed Ollama models.")
    print("Run `bastion --validate` to see whether they fit your card.")


def _init_token(*, rotate: bool) -> None:
    """Issue the first-run auth token (ADR-006) and exit.

    Writes a 256-bit bearer token to ``token_path()`` at mode 0600. No-op when
    the token already exists unless ``--rotate`` is passed.
    """
    from bastion.auth import issue_token

    path, created = issue_token(rotate=rotate)
    if created:
        print(f"Auth token written to {path} (mode 0600).")
        print("Present it to admin endpoints as: Authorization: Bearer <token>")
    else:
        print(f"Auth token already exists: {path}")
        print("Pass `--rotate` to replace it.")


def _init_command(argv: list[str]) -> None:
    """``bastion init``: create the access token, or replace it."""
    parser = argparse.ArgumentParser(
        prog="bastion init",
        description="Create the access token and write it to the config folder.",
        allow_abbrev=False,  # a guess must not replace a token that is in use
    )
    parser.add_argument(
        "--rotate", action="store_true",
        help="replace the token that is there; the old one stops working",
    )
    _init_token(rotate=parser.parse_args(argv).rotate)


def _port(text: str, lowest: int = 1) -> int:
    """A port from the command line. Linux would quietly take 99999 for 34463."""
    if not text.isdecimal() or not lowest <= int(text) <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port. Use {lowest} to 65535")
    return int(text)


def _load_config_or_exit(path: Path | None) -> BrokerConfig:
    """The config, or a message that says what to change, and exit 1."""
    from bastion.config import ConfigError, load_config

    try:
        return load_config(path)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
    except ConfigError as exc:
        given = f" --config {path}" if path else ""
        logger.error(
            "The config file %s can't be used: %s. Check it with: bastion%s --validate",
            exc.path, exc, given,
        )
    except OSError as exc:
        logger.error("The config file can't be read: %s", exc)
    sys.exit(1)


def _why_not_start(config: BrokerConfig, host: str, port: int) -> str | None:
    """What keeps the broker from starting, in the words ``--validate`` uses."""
    from bastion.validate import port_problem, start_problem

    return start_problem(config, host, port) or asyncio.run(port_problem(config, host, port))


# ── ADR-006 call-7: self-restart plumbing ───────────────────────────────
# POST /broker/control/restart (server.py) invokes _request_self_restart
# after its 202 response is flushed: SIGTERM triggers uvicorn's graceful
# shutdown (queue drain, watchdog STOPPING), then main() re-execs the
# original command line so the new process picks up updated code/config.
_restart_requested = False


def _request_self_restart() -> None:
    """Flag a restart and SIGTERM ourselves (uvicorn handles TERM gracefully)."""
    global _restart_requested
    _restart_requested = True
    # Tell the server lifespan this SIGTERM is a re-exec, not a stop, so it
    # suppresses systemd STOPPING=1 (else systemd SIGKILLs the PID-preserved
    # process after TimeoutStopSec — see server.mark_restart_in_progress).
    from bastion.server import mark_restart_in_progress

    mark_restart_in_progress()
    os.kill(os.getpid(), signal.SIGTERM)


def _reexec_argv() -> list[str]:
    """The command this process was started with, word for word.

    Not ``python -m bastion`` for all: that looks for modules in the current folder
    first, which the ``bastion`` command does not. A file there named like a module
    of ours, say ``queue.py``, would run in its place.
    """
    return [sys.executable, *sys.orig_argv[1:]]


def _maybe_reexec() -> None:
    """Replace this process with a fresh broker if a restart was requested."""
    if not _restart_requested:
        return
    argv = _reexec_argv()
    logging.getLogger("bastion").info("Restart requested — re-exec: %s", argv)
    os.execv(sys.executable, argv)


# uvicorn cuts connections without a word, so it waits a little longer than the broker,
# which tells the clients of unfinished answers why they end.
_LAST_WORDS_SECONDS = 2


def _stop_limit(config: BrokerConfig) -> float:
    """How long answers that already run may go on once the broker is to stop.

    A service manager kills the process soon after a stop. Nobody counts the time of a
    restart asked for through the API, so there every normal answer may finish.
    """
    if _restart_requested:
        return config.proxy.inference_timeout_seconds
    return config.scheduler.shutdown_timeout_seconds


# How long clients get to take the rest of their answers once nothing runs any more.
_READERS_GET_SECONDS = 3.0

_cutting_off: asyncio.Task[None] | None = None


async def _cut_off_readers(servers: list[uvicorn.Server]) -> None:
    """Close the connections that are left some seconds after the last work is done.

    uvicorn waits for them all, and a client that stopped reading never takes the rest
    of its answer. The port would stay shut for the whole limit because of it.
    """
    from bastion.server import anything_runs

    while anything_runs():
        await asyncio.sleep(0.1)
    await asyncio.sleep(_READERS_GET_SECONDS)
    for server in servers:
        for connection in list(server.server_state.connections):
            connection.transport.abort()


def _wind_down(config: BrokerConfig, servers: list[uvicorn.Server]) -> None:
    """The stop signal came: refuse the queue and give running answers their limit."""
    from bastion.server import begin_shutdown

    global _cutting_off
    limit = _stop_limit(config)
    for server in servers:
        server.config.timeout_graceful_shutdown = math.ceil(limit) + _LAST_WORDS_SECONDS
    begin_shutdown(limit)
    if _cutting_off is None:
        _cutting_off = asyncio.get_running_loop().create_task(_cut_off_readers(servers))


def _hear_the_stop_signal(config: BrokerConfig) -> None:
    """Wrap uvicorn's signal handlers, once it has put them in place.

    ``uvicorn.run`` keeps its server to itself; the handler it installs is the only
    way to it. Under another server there is nothing to wrap, and it stops as it likes.
    """
    from bastion.server import stop_at_once

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        serving = signal.getsignal(sig)
        server = getattr(serving, "__self__", None)
        if not callable(serving) or not isinstance(server, uvicorn.Server):
            continue

        def on_signal(
            signum: int, frame: FrameType | None,
            serving: Any = serving, server: uvicorn.Server = server,
        ) -> None:
            loop.call_soon_threadsafe(_wind_down, config, [server])
            if signum == signal.SIGINT and server.should_exit:  # pressed again: don't wait
                loop.call_soon_threadsafe(stop_at_once)
            serving(signum, frame)

        signal.signal(sig, on_signal)


def _absorb_sigterm(signum: int, frame: object) -> None:  # noqa: ARG001
    """Survive the SIGTERM that uvicorn re-raises after graceful shutdown.

    uvicorn's ``capture_signals()`` restores whatever handlers were
    installed before ``serve()``, then re-raises captured signals so the
    exit status reflects them (verified on uvicorn 0.40.0). The default
    disposition would kill the process before ``_maybe_reexec()`` runs.
    With this absorber installed as the "original" handler, a requested
    restart reaches the re-exec, and a normal stop falls through to a
    clean exit 0 — which systemd also treats as success.
    """


def _server_options(config: BrokerConfig, host: str, log_level: str) -> dict[str, Any]:
    """The uvicorn settings that every port of the broker shares.

    uvicorn replaces a connection's address with the one in ``X-Forwarded-For`` when the
    connection comes from an address in ``forwarded_allow_ips``. The rate limit, the
    lockout and the logs all read the result. Left alone, uvicorn trusts everything on
    this machine, or whatever ``FORWARDED_ALLOW_IPS`` says, and then any local program can
    make up an address. So the operator's list goes in even when it is empty.
    """
    return {
        "host": host,
        "log_level": log_level,
        "forwarded_allow_ips": config.rate_limit.trusted_proxies,
        "timeout_graceful_shutdown": math.ceil(_stop_limit(config)) + _LAST_WORDS_SECONDS,
    }


def main() -> None:
    # ADR-006: `bastion init [--rotate]` issues the first-run auth token, then exits.
    # Handled before argparse (options-only) so the existing flag CLI is untouched.
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        _init_command(sys.argv[2:])
        return
    # What uses this machine: reads the machine and asks the broker, never the config.
    if len(sys.argv) > 1 and sys.argv[1] == "diagnose":
        from bastion.diagnose import main as diagnose

        sys.exit(diagnose(sys.argv[2:]))

    parser = argparse.ArgumentParser(
        prog="bastion",
        description="BASTION — Batch Affinity Scheduler for Throttled Inference on Ollama Networks",
        epilog="Also: `bastion init` issues the access token, and `bastion diagnose [PID]` shows "
               "what uses this machine.",
    )
    parser.add_argument(
        "--version", action="version", version=f"bastion {bastion.__version__}",
    )
    parser.add_argument(
        "--config", "-c",
        type=Path,
        default=None,
        help="Path to broker.yaml (default: the first one found; see docs/configuration.md)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Listen address (default: from config, else 127.0.0.1)",
    )
    parser.add_argument(
        "--port", "-p",
        type=_port,
        default=None,
        help="Listen port (default: from config or 11434)",
    )
    parser.add_argument(
        "--admin-port",
        type=lambda text: _port(text, lowest=0),  # 0 turns two-port mode off
        default=None,
        help="Admin+A2A port (default: from config or disabled). "
             "Enables two-port mode when set to a port different from --port.",
    )
    parser.add_argument(
        "--ollama-port",
        type=_port,
        default=None,
        help="Ollama backend port (default: from config or 11435)",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging level (default: INFO)",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write a starter config file to ~/.config/bastion/broker.yaml, then exit. "
             "The size of the card is not in it; BASTION reads that at each start.",
    )
    parser.add_argument(
        "--detect-models",
        action="store_true",
        help="Discover installed Ollama models and print a YAML models "
             "section to paste into broker.yaml, then exit.",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Run pre-flight checks to verify your system is ready for BASTION, "
             "then exit.",
    )
    parser.add_argument(
        "--stress-test",
        action="store_true",
        help="Swap two small models faster and faster and watch the card. If it "
             "can't hold a step, BASTION swaps more slowly from its next start "
             "(gpu-profile.yaml, beside the config). Requires BASTION to be running.",
    )
    args = parser.parse_args()

    handler = logging.StreamHandler()
    handler.setFormatter(_LineFormatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S",
    ))
    logging.basicConfig(level=getattr(logging, args.log_level), handlers=[handler])
    if args.log_level != "DEBUG":
        # One line for every call to Ollama, several a second, would bury all others.
        logging.getLogger("httpx").setLevel(
            max(logging.WARNING, getattr(logging, args.log_level)),
        )

    if args.init_config:
        _generate_config()
        return

    if args.detect_models:
        from bastion.discovery import detect_models

        config = _load_config_or_exit(args.config)
        if not detect_models(
            config.ollama.host, args.ollama_port or config.ollama.port, config,
        ):
            sys.exit(1)
        return

    if args.validate:
        from bastion.validate import (
            compute_exit_code,
            format_results,
            run_all_checks,
        )

        results = asyncio.run(run_all_checks(
            ollama_port=args.ollama_port,
            bastion_port=args.port,
            config_path=args.config,
            host=args.host,
            admin_port=args.admin_port,
        ))
        print(format_results(results))
        sys.exit(compute_exit_code(results))

    if args.stress_test:
        from bastion.stress import (
            SAFETY_BANNER,
            StressConfig,
            recovery_phase,
        )

        stress_config = StressConfig(
            # On another port than the usual one, the config of the broker says which.
            bastion_url="http://127.0.0.1:"
            f"{args.port or _load_config_or_exit(args.config).server.port}",
            config_path=args.config,
        )

        # Safety ceremony
        print(SAFETY_BANNER)
        try:
            response = input().strip()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            sys.exit(0)

        if response.lower() != "i understand":
            print("Aborted -- you must type 'I understand' to continue.")
            sys.exit(0)

        try:
            asyncio.run(_run_stress_test(stress_config))
        except KeyboardInterrupt:
            print("\n\nCtrl+C -- running recovery phase...")
            asyncio.run(
                recovery_phase(
                    stress_config.bastion_url,
                    baseline_temp=40,  # conservative fallback
                )
            )
            print("Recovery complete. Exiting.")
        sys.exit(0)

    # Lazy import to allow config override before app creation
    from bastion.config import listen_address_source
    from bastion.server import create_app, set_restart_handler, set_serving_hook

    config = _load_config_or_exit(args.config)

    # CLI overrides take precedence over config file. They go into the config, because
    # the guard, the warnings below, the self-test and the agent card read it there.
    host = config.server.host = args.host or config.server.host
    port = config.server.port = args.port or config.server.port
    if args.admin_port is not None:
        config.server.admin_port = args.admin_port
    if args.ollama_port:
        config.ollama.port = args.ollama_port

    # ADR-006 §3: refuse to start on a non-loopback bind without enforced auth.
    from bastion.auth import public_bind_auth_error

    fatal = public_bind_auth_error(config.auth, host)
    if fatal:
        logger.error("%s The address is from %s", fatal, listen_address_source(config, args.host))
        sys.exit(1)

    bastion_logger = logging.getLogger("bastion")

    for line in _security_banner_lines(config):
        logger.warning(line)

    problem = _why_not_start(config, host, port)
    if problem:
        logger.error("BASTION does not start: %s", problem)
        sys.exit(1)

    # ADR-006 call-7: POST /broker/control/restart triggers a graceful
    # SIGTERM-shutdown, then _maybe_reexec() below relaunches the broker.
    set_restart_handler(_request_self_restart)
    signal.signal(signal.SIGTERM, _absorb_sigterm)

    if config.server.two_port_mode:
        # Two-port mode: proxy on port, admin on admin_port
        admin_port = config.server.admin_port
        bastion_logger.info(
            "Starting BASTION in two-port mode: "
            "proxy %s:%d, admin %s:%d → Ollama at %s:%d",
            host, port, host, admin_port,
            config.ollama.host, config.ollama.port,
        )
        asyncio.run(_run_two_port(config, host, port, admin_port, args.log_level.lower()))
    else:
        # Single-port mode (backward compatible)
        app = create_app(config)
        bastion_logger.info(
            "Starting BASTION on %s:%d → Ollama at %s:%d",
            host, port, config.ollama.host, config.ollama.port,
        )
        set_serving_hook(lambda: _hear_the_stop_signal(config))
        uvicorn.run(app, port=port, **_server_options(config, host, args.log_level.lower()))

    _maybe_reexec()


async def _run_two_port(
    config: BrokerConfig,  # noqa: F821 — lazy import avoids circular
    host: str,
    proxy_port: int,
    admin_port: int,
    log_level: str,
) -> None:
    """Run proxy and admin servers concurrently using asyncio.

    Both servers share the same module-level state (scheduler, queue,
    VRAM tracker) via the proxy app's lifespan. They start together
    and shut down together via asyncio.gather.

    Signal handling: SIGTERM and SIGINT trigger graceful shutdown of
    both servers. Waiting requests are refused at once and running answers
    get a limit (:func:`_wind_down`); then the lifespan shutdown handler in
    server.py closes the rest.

    Parameters
    ----------
    config : BrokerConfig
        Validated broker configuration.
    host : str
        Bind address for both servers.
    proxy_port : int
        Port for the Ollama-compatible proxy.
    admin_port : int
        Port for admin + A2A endpoints.
    log_level : str
        Uvicorn log level (e.g. "info", "debug").
    """
    from bastion.server import create_admin_app, create_proxy_app, stop_at_once
    from bastion.watchdog import notify_stopping

    proxy_app = create_proxy_app(config)
    admin_app = create_admin_app(config)

    options = _server_options(config, host, log_level)
    proxy_config = uvicorn.Config(proxy_app, port=proxy_port, **options)
    admin_config = uvicorn.Config(admin_app, port=admin_port, **options)

    proxy_server = uvicorn.Server(proxy_config)
    admin_server = uvicorn.Server(admin_config)

    logger = logging.getLogger("bastion")

    # Register signal handlers for graceful shutdown of both servers
    loop = asyncio.get_running_loop()

    def _handle_signal(sig: signal.Signals) -> None:
        logger.info("Received %s — initiating graceful shutdown", sig.name)
        # A self-restart re-exec must not tell systemd STOPPING=1 (it would
        # SIGKILL the PID-preserved process after TimeoutStopSec).
        if not _restart_requested:
            notify_stopping()
        _wind_down(config, [proxy_server, admin_server])
        if sig is signal.SIGINT and proxy_server.should_exit:  # pressed again: don't wait
            proxy_server.force_exit = admin_server.force_exit = True
            stop_at_once()
        proxy_server.should_exit = True
        admin_server.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handle_signal, sig)
    # Their own handling is for one server alone. The first to end sends the signal on,
    # and the other takes that for a second Ctrl-C and drops its running answers.
    for server in (proxy_server, admin_server):
        server.capture_signals = contextlib.nullcontext  # type: ignore[assignment, method-assign]

    await asyncio.gather(
        proxy_server.serve(),
        admin_server.serve(),
    )


async def _run_stress_test(config: StressConfig) -> None:
    """Run the full stress test sequence with phase-by-phase confirmation."""
    from bastion.models import GPUConfig
    from bastion.stress import (
        CalibrationResult,
        baseline_phase,
        check_prerequisites,
        concurrent_load_phase,
        limits_to_write,
        lost_card,
        recovery_phase,
        single_load_phase,
        small_text_models,
        swap_ramp_phase,
        write_profile,
    )
    from bastion.validate import _query_driver_version, _query_gpu_name

    # Prerequisites
    print("\nChecking prerequisites...")
    ok, msg = await check_prerequisites(config)
    if not ok:
        print(f"\n  FAILED: {msg}")
        return
    print(f"  {msg}")

    # Get GPU info
    gpu_name = _query_gpu_name() or ""
    driver = _query_driver_version() or "unknown"

    from bastion.health import query_gpu_status
    status = await query_gpu_status()

    result = CalibrationResult(
        gpu_name=gpu_name,
        vram_total_mb=status.vram_total_mb or 0,
        driver=driver,
    )

    import httpx
    async with httpx.AsyncClient(trust_env=False) as client:
        in_force = await client.get(f"{config.bastion_url}/broker/status", timeout=5.0)
        catalog = await client.get(f"{config.bastion_url}/broker/catalog", timeout=5.0)
    runs_with = catalog.json().get("registry_source")
    # The operator's own limit: above it the broker holds the test's requests back.
    max_temperature_c = in_force.json().get("max_temperature_c") or GPUConfig().max_temperature_c
    small_models = await small_text_models(config.bastion_url)
    result.models_used = small_models

    # Phase 1: Baseline
    print(f"\n--- Phase 1: Baseline ({config.baseline_duration_s:.0f}s) ---")
    phase1 = await baseline_phase(config.baseline_duration_s, config.sample_interval_s)
    result.phases.append(phase1)

    if not phase1.success:
        print(f"  FAILED: {phase1.error}")
        await recovery_phase(config.bastion_url, 40)
        return

    print(f"  Idle temp: {phase1.data['idle_temp_c']}C")
    print(f"  Idle power: {_reading(phase1.data['idle_power_w'], 'W')}")
    print(f"  VRAM in use: {_reading(phase1.data['vram_in_use_mb'], ' MB')}")
    if not _confirm_continue():
        await recovery_phase(config.bastion_url, phase1.data["idle_temp_c"])
        return

    baseline_temp = phase1.data["idle_temp_c"]

    # Phase 2: Single load
    print(f"\n--- Phase 2: Single Load ({small_models[0]}) ---")
    phase2 = await single_load_phase(config.bastion_url, small_models[0], baseline_temp)
    result.phases.append(phase2)

    if not phase2.success:
        print(f"  FAILED: {phase2.error}")
        await recovery_phase(config.bastion_url, baseline_temp)
        return

    print(f"  Inference latency: {phase2.data['inference_latency_s']}s")
    print(f"  Thermal delta: +{phase2.data['thermal_delta_c']}C")
    print(f"  Peak VRAM: {_reading(phase2.data['peak_vram_mb'], ' MB')}")
    if not _confirm_continue():
        await recovery_phase(config.bastion_url, baseline_temp)
        return

    # Phase 3: Swap ramp
    print("\n--- Phase 3: Swap Ramp ---")
    phase3 = await swap_ramp_phase(
        config.bastion_url, small_models, max_temperature_c,
        thermal_cutoff_pct=config.thermal_cutoff_pct,
        pauses_s=config.swap_pauses_s, swaps_per_step=config.swaps_per_step,
    )
    result.phases.append(phase3)
    if not phase3.success:
        print(f"  FAILED: {phase3.error}")
        print("  No profile was written.")
        await recovery_phase(config.bastion_url, baseline_temp)
        return
    print(f"  Swaps: {phase3.data.get('swaps', '?')}, "
          f"at up to {phase3.data.get('fastest_swaps_per_min', '?')} a minute")
    print(f"  Stop reason: {phase3.data['stop_reason']}")
    print(f"  Avg swap duration: {phase3.data['swap_duration_avg_s']}s")
    if not _confirm_continue():
        await recovery_phase(config.bastion_url, baseline_temp)
        return

    # Phase 4: Concurrent load
    print(f"\n--- Phase 4: Steady Load ({small_models[0]}) ---")
    phase4 = await concurrent_load_phase(config.bastion_url, small_models[0])
    result.phases.append(phase4)
    print(f"  Requests sent at once and answered: {phase4.data['requests_answered']}")
    print(f"  Stop reason: {phase4.data['stop_reason']}")

    # Phase 5: Recovery
    print("\n--- Phase 5: Recovery ---")
    phase5 = await recovery_phase(config.bastion_url, baseline_temp)
    result.phases.append(phase5)
    print(f"  Cooldown: {phase5.data['cooldown_duration_s']}s")
    print(f"  Final temp: {phase5.data.get('final_temp_c', '?')}C")

    lost = await lost_card()
    if lost is not None:
        print(f"  FAILED: {lost}")
        print("  No profile was written.")
        return

    # Asked again if the first try gave nothing. Without a name the old limits count.
    result.gpu_name = result.gpu_name or _query_gpu_name() or ""
    result.calibrated, said = limits_to_write(
        phase3.data.get("safe_swap_rate_per_min"), phase3.data["fastest_swaps_per_min"],
        result.gpu_name, config.config_path, runs_with, _confirm_drop,
    )
    result.measured = {
        key: phase3.data.get(key)
        for key in ("swaps", "fastest_swaps_per_min", "hottest_c", "swap_duration_avg_s")
    }
    if "note" not in phase5.data:  # the note says that the card never cooled down in time
        result.measured["cooldown_duration_s"] = phase5.data["cooldown_duration_s"]

    # Written without a limit too: it replaces the profile of an earlier run.
    dest = write_profile(result)
    print(f"\n  Profile written to {dest}")
    print(f"  {said}")
    # Nobody can see from here which folder the broker reads.
    print(
        "\n  BASTION reads that file only when it runs as the same user with the same\n"
        "  BASTION_CONFIG_DIR as this test. Its log names the profile at the start. If it\n"
        "  runs as another user or in a container, copy the file to its config folder."
    )


def _reading(value: float | None, unit: str) -> str:
    """A figure with its unit, or that the card did not tell."""
    return "not reported" if value is None else f"{value}{unit}"


def _confirm_continue() -> bool:
    """Ask user to continue to next phase. Returns False on abort."""
    try:
        response = input("\n  Continue to next phase? [Y/n] ").strip().lower()
        return response in ("", "y", "yes")
    except (KeyboardInterrupt, EOFError):
        print("\n  Aborting -- running recovery...")
        return False


def _confirm_drop(looser: list[str]) -> bool:
    """Ask before limits of an earlier profile go. Anything but a yes keeps them."""
    print("\n  An earlier profile holds limits that this test did not find:")
    for line in looser:
        print(f"    {line}")
    print("  They were in force during the test and may have slowed it, so a test without")
    print("  trouble is no proof against them.")
    try:
        response = input("\n  Drop them? BASTION then allows more. [y/N] ").strip().lower()
        return response in ("y", "yes")
    except (KeyboardInterrupt, EOFError):
        return False


if __name__ == "__main__":
    main()
