"""Walk a stranger's first run with an installed wheel, and fail loudly if it breaks.

Run it with the interpreter of an environment that has only the wheel installed,
from anywhere outside the repository:

    python scripts/check_wheel_first_run.py

It needs no GPU and no Ollama. That is the point: the first start must work, and
say what is missing, before either is set up. It writes only to a temporary folder.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

START_SECONDS = 30
STOP_SECONDS = 20


def fail(step: str, detail: str) -> None:
    print(f"FAIL  {step}\n{detail}")
    sys.exit(1)


def ok(step: str) -> None:
    print(f"ok    {step}")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def run(env: dict[str, str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "bastion", *args],
        env=env, cwd=cwd, capture_output=True, text=True, timeout=60, check=False,
    )


def get(url: str) -> tuple[int, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=5) as answer:
            return int(answer.status), answer.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except OSError:
        return 0, ""


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="bastion-first-run-") as folder:
        home = Path(folder)
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("BASTION_", "PYTHON"))},
            "HOME": str(home),
            "BASTION_CONFIG_DIR": str(home / "config"),
            "BASTION_DATA_DIR": str(home / "data"),
        }

        where = subprocess.run(
            [sys.executable, "-c", "import bastion; print(bastion.__file__)"],
            env=env, cwd=home, capture_output=True, text=True, check=True,
        ).stdout.strip()
        if "site-packages" not in where:
            fail("the wheel is what runs", f"bastion was imported from {where}")
        ok(f"the wheel is what runs ({where})")

        version = run(env, home, "--version")
        package = importlib.metadata.version("bastion-broker")
        if version.returncode != 0 or version.stdout.strip() != f"bastion {package}":
            fail(f"--version says {package}, like the package", version.stdout + version.stderr)
        ok(f"--version ({version.stdout.strip()})")

        made = run(env, home, "--init-config")
        config = home / "config" / "broker.yaml"
        if made.returncode != 0 or not config.is_file():
            fail("--init-config", made.stdout + made.stderr)
        ok("--init-config writes a config")

        port = free_port()
        checked = run(env, home, "--validate", "--port", str(port))
        for line in ("[PASS] Start:", "[PASS] Config:", "[PASS] Port:"):
            if line not in checked.stdout:
                fail(f"--validate says {line}", checked.stdout + checked.stderr)
        if "Config keys" in checked.stdout or "Traceback" in checked.stderr:
            fail("--validate finds nothing wrong with our own config",
                 checked.stdout + checked.stderr)
        ok("--validate passes the config and predicts the start")

        log = home / "broker.log"
        with log.open("w") as out:
            broker = subprocess.Popen(
                [sys.executable, "-m", "bastion", "--port", str(port)],
                env=env, cwd=home, stdout=out, stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + START_SECONDS
            while get(f"http://127.0.0.1:{port}/broker/livez")[0] != 200:
                if broker.poll() is not None:
                    fail("the broker starts", f"exit {broker.returncode}\n{log.read_text()}")
                if time.monotonic() > deadline:
                    fail("the broker starts", f"no answer in {START_SECONDS} s\n{log.read_text()}")
                time.sleep(0.25)
            ok("the broker starts without Ollama")

            code, body = get(f"http://127.0.0.1:{port}/broker/status")
            if code != 200:
                fail("/broker/status answers", f"HTTP {code}\n{body}")
            status = json.loads(body)
            if status["vram_state"] != "unknown":
                fail("status admits Ollama is not there", json.dumps(status["vram_state"]))
            ok(f"status says Ollama can't be read; GPU state is {status['gpu_state']}")

            deadline = time.monotonic() + START_SECONDS
            readings: list[dict[str, dict[str, object] | None]] = []
            while len(readings) < 3:  # the first one only sets the starting point
                if time.monotonic() > deadline:
                    fail("the broker reads the machine",
                         f"{len(readings)} readings\n{log.read_text()}")
                time.sleep(0.5)
                code, body = get(f"http://127.0.0.1:{port}/broker/snapshot?history=3")
                readings = json.loads(body)["snapshots"] if code == 200 else []
            for part, what in (("contention", "psi_cpu_some_avg10"), ("process", "top_processes")):
                seen = readings[0][part]
                if not seen or what not in seen or (part == "process" and not seen[what]):
                    fail("the broker reads the machine", f"{part}: {seen}\n{log.read_text()}")
            if "Traceback" in log.read_text():
                fail("the broker runs without a traceback", log.read_text())
            ok("the broker reads the machine, and its log holds no traceback")

            broker.send_signal(signal.SIGTERM)
            code = broker.wait(timeout=STOP_SECONDS)
            if code != 0:
                fail("the broker stops cleanly", f"exit {code}\n{log.read_text()}")
            ok("the broker stops cleanly")
        finally:
            if broker.poll() is None:
                broker.kill()
                broker.wait()
    print("The first run works.")


if __name__ == "__main__":
    main()
