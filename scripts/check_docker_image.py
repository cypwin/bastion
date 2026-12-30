"""Check a freshly built Docker image, and fail loudly if a start would break.

    docker build -t bastion:check .
    python scripts/check_docker_image.py bastion:check

It needs Docker, but no GPU and no Ollama. It runs `bastion --validate` in the image,
then starts it without a key, which must be refused, and with one, and asks the running
container from outside. Its containers are removed at the end.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

START_SECONDS = 60
STOP_SECONDS = 20
# What `bastion --validate` finds missing on a machine without a GPU and without Ollama.
MISSING_HERE = {"NVIDIA GPU", "Ollama"}

NAME = f"bastion-image-check-{os.getpid()}"
KEY = secrets.token_hex(32)


def fail(step: str, detail: str) -> None:
    print(f"FAIL  {step}\n{detail}")
    sys.exit(1)


def ok(step: str) -> None:
    print(f"ok    {step}")


def docker(*args: str, key: bool = False) -> subprocess.CompletedProcess[str]:
    """Run a docker command. `--env BASTION_API_KEYS` picks the key up from here."""
    env = {k: v for k, v in os.environ.items() if k != "BASTION_API_KEYS"}
    if key:
        env["BASTION_API_KEYS"] = KEY
    return subprocess.run(
        ["docker", *args], env=env, timeout=120, check=False,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def get(url: str, key: str | None = None) -> tuple[int, str]:
    request = urllib.request.Request(url)
    if key is not None:
        request.add_header("Authorization", f"Bearer {key}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as answer:
            return int(answer.status), answer.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except OSError as exc:
        return 0, str(exc)


def state(field: str) -> str:
    return docker("inspect", "--format", f"{{{{.State.{field}}}}}", NAME).stdout.strip()


def check_validate(image: str) -> None:
    said = docker(
        "run", "--rm", "--env", "BASTION_API_KEYS", image, "--validate", key=True,
    ).stdout
    for line in ("[PASS] Start: may listen on 0.0.0.0:",
                 "[PASS] Config: /etc/bastion/broker.yaml", "[PASS] Port:"):
        if line not in said:
            fail(f"--validate says {line}", said)
    wrong = set(re.findall(r"^\[FAIL\] ([^:]+):", said, re.MULTILINE)) - MISSING_HERE
    if wrong or "Config keys" in said or "Traceback" in said:
        fail("--validate finds nothing wrong with the image", said)
    ok("--validate passes the config and predicts the start")


def check_refusal(image: str) -> None:
    started = docker("run", "--detach", "--name", NAME, image)
    if started.returncode != 0:
        fail("the image runs", started.stdout)
    deadline = time.monotonic() + START_SECONDS
    while state("Status") != "exited":
        if time.monotonic() > deadline:
            fail("without a key it does not start", docker("logs", NAME).stdout)
        time.sleep(0.5)
    said = docker("logs", NAME).stdout
    if state("ExitCode") != "1" or "Set BASTION_API_KEYS" not in said:
        fail("without a key it says what to set", f"exit {state('ExitCode')}\n{said}")
    docker("rm", "--force", NAME)
    ok("without a key it does not start, and says what to set")


def check_start(image: str) -> None:
    started = docker(
        "run", "--detach", "--name", NAME, "--publish", "127.0.0.1::11434",
        "--env", "BASTION_API_KEYS", image, key=True,
    )
    if started.returncode != 0:
        fail("the image runs", started.stdout)
    deadline = time.monotonic() + START_SECONDS
    while state("Health.Status") != "healthy":
        if state("Status") != "running" or time.monotonic() > deadline:
            fail("with a key it becomes healthy",
                 f"{state('Status')}, {state('Health.Status')}\n{docker('logs', NAME).stdout}")
        time.sleep(0.5)
    ok("with a key it starts, and its own health check passes")

    address = f"http://{docker('port', NAME, '11434/tcp').stdout.split()[0]}"
    for path, key, wanted in (
        ("/", None, 200),
        ("/broker/status", None, 401),
        ("/api/tags", None, 401),
        ("/broker/status", KEY, 200),
    ):
        code, body = get(address + path, key)
        if code != wanted:
            fail(f"{path} {'with' if key else 'without'} the key answers {wanted}",
                 f"HTTP {code}\n{body}\n{docker('logs', NAME).stdout}")
    ok("from outside the container it answers, and asks for the key")

    docker("stop", "-t", str(STOP_SECONDS), NAME)
    said = docker("logs", NAME).stdout
    if state("ExitCode") != "0" or "Traceback" in said:
        fail("it stops cleanly", f"exit {state('ExitCode')}\n{said}")
    ok("it stops cleanly, and its log holds no traceback")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    image = sys.argv[1]
    try:
        check_validate(image)
        check_refusal(image)
        check_start(image)
    finally:
        docker("rm", "--force", NAME)
    print("The image works.")


if __name__ == "__main__":
    main()
