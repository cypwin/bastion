"""The story of one process: what it runs, where, and who started it, with secrets hidden.

A command line is the one place where BASTION reads what other programs were told, so
most of this is about what must not come out: on the screen, in a terminal, or in the
local variables that a crash report prints.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from unittest.mock import mock_open, patch

import pytest

import bastion.process_story as story
from bastion.process_story import hide

pytestmark = pytest.mark.skipif(
    not Path("/proc/self/comm").exists(), reason="reads /proc, so Linux only"
)

S = "S3cr3t-Value"


def shown(*args: str) -> str:
    return " ".join(hide(list(args)))


@pytest.mark.parametrize("args", [
    # the name stays, the value goes
    # (The tag at the end of a line is for a scanner that takes these for real keys.)
    ["x", f"--api-key={S}"], ["x", "--api-key", S], ["x", "--password", S],  # trufflehog:ignore
    ["x", "-password", S], ["x", f"--apiKey={S}"], ["x", f"--auth-token={S}"],  # trufflehog:ignore
    ["x", "--client_secret", S],
    [f"PGPASSWORD={S}", "psql"], ["env", f"OPENAI_API_KEY={S}", "x"], ["x", f"token={S}"],
    ["java", f"-Dspring.datasource.password={S}", "-jar", "a.jar"], ["x", f"--env=API_KEY={S}"],
    ["npm", f"--//registry.example/:_authToken={S}"], ["http", "GET", "h", f"X-Api-Key:{S}"],
    ["x", "--token", f"-{S}"], ["x", "--tokens", S], ["x", "--no-auth", "--api-key", S],
    ["x", "--password", "--api-key", S], ["openssl", "rsa", "-passin", f"pass:{S}"],
    # flags that only mean a secret for one program, wherever it stands
    ["curl", "-u", f"me:{S}", "h"], ["curl", f"-ume:{S}", "h"], ["curl", "-su", f"me:{S}", "h"],
    ["curl", "--user", f"me:{S}"], ["curl", "-H", f"X-Thing:{S}"], ["curl", f"-HX-Thing:{S}"],
    ["curl", "--header", f"X-Thing:{S}"], ["curl", "-b", f"sid={S}"], ["curl", "-d", f"k={S}"],
    ["curl", f"--data-raw={S}"], ["/usr/bin/curl", "-u", f"me:{S}"],
    ["sudo", "timeout", "5", "curl", "-u", f"me:{S}"], ["mysql", f"-p{S}", "db"],
    ["mysqldump", "-u", "me", f"-p{S}"], ["redis-cli", "-a", S], ["sshpass", "-p", S, "ssh"],
    ["sshpass", f"-p{S}", "ssh"], ["docker", "run", "-e", f"KEY={S}", "image"],
    ["docker", "run", f"-eKEY={S}", "image"], ["podman", "run", "--env", f"KEY={S}", "image"],
    ["wget", f"--header=X-Thing:{S}"], ["http", "-a", f"me:{S}", "h"],
    # addresses
    ["git", "clone", f"https://me:{S}@host/repo"], ["x", f"https://host/a?token={S}"],
    ["x", f"https://host/a#{S}"], ["x", f"postgresql://me:{S}@db:5432/x"],
    ["x", f"--url=redis://:{S}@h:6379/0"], ["x", f"me:{S}@host"],
    ["x", "https://hooks.example/services/T00/B00/abcDEF123456ghiJKL789012mno"],
    # an argument with spaces, a prompt, JSON
    ["sh", "-c", f"echo {S}"], ["sh", "-c", f"PGPASSWORD={S} psql"], ["x", f'{{"k":"{S}"}}'],
    ["x", f"[{S}]"], [f"report-worker --api-key={S}"], ["x", f"Authorization: Bearer {S}"],
    ["x", f"--prompt=tell me about {S}"], ["x", f"a\tb{S}"], ["x", f"a\nb{S}"],
    # keys that give themselves away
    ["x", f"sk-{'a1B2' * 8}"], ["x", "ghp_" + "a1B2" * 9], ["x", "AKIA" + "IOSFODNN7EXAMPLE"],
    ["x", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcDEF123"], ["x", "bst_" + "a1B2" * 9],
    # a flag that only sounds secret must not use up the hiding
    ["redis-cli", "-h", "c", "--no-auth-warning", "-a", S, "monitor"],
    ["curl", "-XPATCH", "-u", f"me:{S}", "h"], ["curl", "-X", "PUT", "-u", f"me:{S}", "h"],
    ["curl", "--junk-session-cookies", "-u", f"me:{S}", "h"], ["curl", "-4su", f"me:{S}", "h"],
    # a word that looks like another program must not take flags away
    ["curl", "https://h/v2/library/mysql", "-u", f"me:{S}"], ["curl", "-o", "/tmp/docker", "-u", S],
    ["curl", "-fsSL", "https://h/docker", "-u", f"me:{S}"],
    ["docker", "run", "-v", "/srv/mysql:/var/lib/mysql", "-e", f"SALT={S}", "mysql"],
    ["docker", "run", "--name", "mongo", "-e", f"LICENSE={S}", "mongo"],
    # settings behind an address, and lists of addresses
    ["java",
     f"-Dspring.datasource.url=jdbc:sqlserver://db:1433;user=sa;password={S}"],  # trufflehog:ignore
    ["nats-server", "--routes", f"nats://r:{S}@n1:6222,nats://r:{S}@n2:6222"],
    ["x", f"--elasticsearch.hosts=https://e:{S}@e1:9200,https://e:{S}@e2:9200"],
    ["celery", "-b", f"amqp://u:{S}@a//;amqp://u:{S}@b//"], ["x", f"Server=db;Uid=sa;Pwd={S}"],
    ["x", f"postgresql://me:ab?{S}@db/x"], ["x", f"postgresql://me:ab/{S}@db/x"],
    # siblings
    ["mongoimport", "-u", "me", "-p", S], ["mariadb-admin", f"-p{S}", "status"],
    ["mysqlcheck", f"-p{S}"], ["mycli", "-p", S], ["valkey-cli", "-a", S], ["sqlcmd", "-P", S],
    ["mosquitto_sub", "-u", "me", "-P", S], ["xfreerdp", "/u:me", f"/p:{S}"],
    ["7z", "x", f"-p{S}"],
    ["zip", "-P", S, "a.zip"], ["ttyd", "-c", f"me:{S}", "bash"], ["yt-dlp", "-p", S, "h"],
    ["docker", "login", "-u", "me", "-p", S], ["docker-compose", "run", "-e", f"A={S}", "i"],
    ["systemd-run", f"--setenv=K={S}", "x"], ["systemd-run", "-E", f"K={S}", "x"],
    ["flatpak", "run", f"--env=K={S}", "app"], ["ansible-playbook", "-e", f"k={S}", "p.yml"],
    ["docker", "build", "--build-arg", f"K={S}", "."], ["ssh-keygen", "-N", S, "-f", "k"],
    ["kubectl", "create", "secret", "generic", "x", f"--from-literal=foo={S}"],
    ["openssl", "enc", "-aes-256-cbc", "-k", S],
    # more names for a secret
    ["x", f"--jwt={S}"], ["env", f"JWT={S}", "x"], ["x", "--creds", f"me:{S}"], ["x", "--psk", S],
    ["env", f"DB_CREDS={S}", "x"], ["x", "--passcode", S], ["x", "--otp", S], ["x", "--authkey", S],
    ["x", f"--masterkey={S}"], ["x", f"--encryptionkey={S}"],
    # the name and the value as two words
    ["bwrap", "--setenv", "GH_TOKEN", S, "x"], ["bwrap", "--setenv", "SALT", S, "x"],
    ["npm", "config", "set", "//registry.npmjs.org/:_authToken", S],
    ["aws", "configure", "set", "aws_secret_access_key", S], ["git", "config", "github.token", S],
    ["nmcli", "device", "wifi", "connect", "ssid", "password", S],
    # text before "=" that is no name
    ["ansible-playbook", "-e", '{"api_token":"' + S + '=="}'],
    ["ansible-playbook", "--extra-vars={\"db\":\"postgres://u:" + S + "@h/x?sslmode=require\"}"],
    ["api", f"--dsn=root:{S}@tcp(db:3306)/app?parseTime=true"],
    ["api", f"--dsn=app:{S}@tcp(db:3306)/auth_service?parseTime=true"],
    ["api", f"--dsn=app:{S}@tcp(db:3306)/a?x=1&password={S}"], ["x", f"user=me&password={S}&n=1"],
    # game servers and cameras
    ["srcds_linux", "+map", "de_dust2", "+rcon_password", S, "+sv_password", S],
    ["RustDedicated", "-batchmode", "+rcon.password", S], ["srcds", "+sv_setsteamaccount", S],
    ["steamcmd", "+login", "me", S, "+app_update", "740", "+quit"],
    ["ffmpeg", "-i", f"rtsp://192.168.1.10:554/user=admin&password={S}&channel=1&stream=0.sdp"],
    ["vlc", f"rtsp://192.168.1.10:554/user=admin_password={S}_channel=1_stream=0.sdp?real_stream"],
    # programs that take it after -p, -P, -u or -A, in our list or not
    ["ipmitool", "-I", "lanplus", "-U", "admin", "-P", S, "sol", "activate"],
    ["lftp", "-u", f"me,{S}", "sftp://h"], ["openfortivpn", "h:443", "-u", "me", "-p", S],
    ["cypher-shell", "-u", "neo4j", "-p", S], ["mysqlbinlog", "-u", "root", f"-p{S}", "--raw"],
    ["redis-benchmark", "-h", "h", "-a", S], ["ab", "-A", f"me:{S}", "h"],
    ["never-heard-of-it", "-p", S], ["never-heard-of-it", "-P", S],
    ["never-heard-of-it", "-u", f"me:{S}"], ["never-heard-of-it", "-A", f"me:{S}"],
    # names in one word
    ["sonar-scanner", f"-Dsonar.login={S}"], ["mitmdump", "--proxyauth", f"me:{S}"],
    ["celery", "flower", f"--basicauth=me:{S}"], ["redis-server", "--masterauth", S],
    ["consul", "agent", f"-encrypt={S}"],
    # a flag between the name and the value
    ["aws", "ssm", "put-parameter", "--name", "/app/db_password", "--value", S],
    ["az", "keyvault", "secret", "set", "--name", "DbPassword", "--value", S],
    ["gh", "secret", "set", "API_KEY", "--body", S], ["gh", "secret", "set", "API_KEY", "-b", S],
    ["pulumi", "config", "set", "--secret", "dbPassword", S], ["openssl", "passwd", "-6", S],
    ["redis-cli", "--no-auth-warning", "AUTH", S],
    # settings in one argument, and names with brackets
    ["mount.cifs", "//n/s", "/m", "-o", f"username=me,password={S}"],
    ["qemu", "-spice", f"port=5900,addr=127.0.0.1,password={S}"],
    ["qemu", "-object", f"secret,id=sec0,data={S}"], ["x", f"--db=host=h,password={S}"],
    ["helm", "--set", f"image.tag=1,auth.password={S}"], ["x", f"--set=auth.passwords[0]={S}"],
    ["docker", "volume", "create", "-o", f"o=addr=nas,username=me,password={S}"],
    ["x", "--opts", f"lr=1,api_key={S}"], ["x", f"user[password]={S}"], ["x", f"$PASSWORD={S}"],
    ["x", f"Driver=x;Server=db;Pwd={{a;{S}}};Encrypt=yes"],  # trufflehog:ignore
    ["x", f"a=1,password={S},u=https://h"],
    # a program, or the name of a secret, right after a flag that takes no value
    ["sudo", "-A", "mysql", f"-p{S}"], ["sudo", "-P", "mysql", f"-p{S}"],
    ["time", "-p", "mysqldump", "-u", "root", f"-p{S}", "db"],
    ["systemd-run", "--user", "-P", "mysql", f"-p{S}"], ["python", "-u", "/bin/mysql", f"-p{S}"],
    ["sudo", "-A", "redis-cli", "-a", S], ["sudo", "-A", "docker", "run", "-e", f"FOO={S}", "x"],
    ["time", "-p", "curl", f"-u{S}", "h"], ["tool", "-u", "password", S],
    ["tool", "-p", "password", S], ["tool", "-A", "token", S],
    ["x", "--note-token", S], ["steamcmd", "+login", "me", S, "+quit"],
    # an image with a tag
    ["docker", "run", "--rm", "curlimages/curl:latest", "-su", f"me:{S}", "https://h"],
    # glued to a short flag, with a space in it
    ["mysql", f"-pab {S}", "db"], ["curl", f"-ume:ab {S}", "h"],
    ["docker", "run", f"--env=A=b {S}"],
    ["curl", f"-Hx: {S}"], ["x", "y" * 3990 + S], ["x", f"https://me:{'p' * 4000}{S}@h"],
])
def test_a_secret_does_not_come_out(args: list[str]) -> None:
    out = shown(*args)
    for secret in (S, "a1B2a1B2", "AKIAIOSFODNN7", "eyJhbGci", "abcDEF123456"):
        assert secret not in out, out


@pytest.mark.parametrize("key", [
    "sk_live_" + "a1B2" * 6, "rk_live_" + "a1B2" * 6, "hvs." + "a1B2" * 6, "npm_" + "a1B2" * 9,
    "pypi-" + "a1B2" * 9, "tskey-auth-" + "a1B2" * 6, "whsec_" + "a1B2" * 6, "shpat_" + "a1B2" * 8,
    "SG." + "a1B2" * 5 + "." + "a1B2" * 9, "dop_v1_" + "a1B2" * 9, "glsa_" + "a1B2" * 8,
    "ya29." + "a1B2" * 8, "xapp-1-" + "a1B2" * 6, "ASIA" + "A1B2" * 4,
    "AGE-SECRET-KEY-1" + "A1B2" * 9, "123456789:AA" + "a1B2" * 8,
])
def test_a_key_that_stands_alone_is_known_by_its_start(key: str) -> None:
    assert "1B2" not in shown("x", key)


@pytest.mark.parametrize(("args", "expected"), [
    (["curl", "-XPATCH", "https://h/x"], "curl -XPATCH https://h/x"),
    (["docker", "run", "-d", "--name", "mongo", "-p", "27017:27017", "mongo"],
     "docker run -d --name mongo -p 27017:27017 mongo"),
    (["docker", "run", "nginx:1@sha256:" + "ab" * 32], "docker run nginx:1@sha256:" + "ab" * 32),
    (["python", "token.py", "in.txt"], "python token.py in.txt"),
    (["docker", "run", "-p", "127.0.0.1:80:80/tcp", "-u", "1000:1000", "nginx:1.27"],
     "docker run -p 127.0.0.1:80:80/tcp -u 1000:1000 nginx:1.27"),
    (["mkdir", "-p", "./a/b"], "mkdir -p ./a/b"), (["cp", "-p", "-r", "a", "b"], "cp -p -r a b"),
    (["sudo", "-u", "postgres", "psql", "-U", "me"], "sudo -u postgres psql -U me"),
    (["srcds_linux", "+map", "de_dust2", "+maxplayers", "16"],
     "srcds_linux +map de_dust2 +maxplayers 16"),
    (["rsync", "-P", "src/", "host:dst"], "rsync -P src/ host:dst"),
    (["mkdir", "-p", "build/x"], "mkdir -p build/x"),
    (["tsc", "--watch", "-p", "tsconfig.json"], "tsc --watch -p tsconfig.json"),
    (["filebrowser", "--noauth", "-p", "8080", "-r", "/srv"],
     "filebrowser --noauth -p 8080 -r /srv"),
    (["mongod", "--noauth", "-f", "/etc/mongod.conf"], "mongod --noauth -f /etc/mongod.conf"),
    (["app", "--no-auth", "-v", "-d", "-H", "0.0.0.0"], "app --no-auth -v -d -H 0.0.0.0"),
    # after -p a name is hidden, for the sake of the passwords there
    (["cargo", "test", "-p", "mycrate"], "cargo test -p (hidden)"),
    (["gpg", "--encrypt", "file.txt"], "gpg --encrypt file.txt"),
    (["steamcmd", "+login", "anonymous", "+app_update", "740"],
     "steamcmd +login anonymous +app_update 740"),
    (["ffmpeg", "-i", "in.mp4", "-vf", "scale=640:-1,fps=30", "out.mp4"],
     "ffmpeg -i in.mp4 -vf scale=640:-1,fps=30 out.mp4"),
    (["java", "-Xmx4g", "-cp", "a.jar:b.jar", "Main"], "java -Xmx4g -cp a.jar:b.jar Main"),
    (["x", "https://h/page?id=1"], "x https://h/page?…"),
    (["cat", "/etc/keys/readme", "b"], "cat /etc/keys/readme b"),
    (["bwrap", "--ro-bind", "/usr", "/usr", "bash"], "bwrap --ro-bind /usr /usr bash"),
    (["x", "https://a/x,https://b/y"], "x https://a/x,https://b/y"),
    (["x", "z" * 5000], "x (5000 characters)"),
    (["x", "--max-tokens", "20"], "x --max-tokens 20"),
    (["x", "--tokenizer", "bpe", "--keyboard", "us"], "x --tokenizer bpe --keyboard us"),
    (["python", "-m", "pytest", "-n", "4", "tests/"], "python -m pytest -n 4 tests/"),
    (["x", "--api-key=abc", "--port", "80"], "x --api-key=(hidden) --port 80"),
    (["x", "--api-key", "abc", "--port", "80"], "x --api-key (hidden) --port 80"),
    (["x", "--no-auth", "--port", "80"], "x --no-auth --port 80"),
    (["tar", "-xf", "a.tar"], "tar -xf a.tar"),
    (["ssh", "-p", "22", "me@host"], "ssh -p 22 me@host"),
    (["mysql", "-p", "db"], "mysql -p db"),
    (["docker", "run", "-e", "KEY=abc", "image"], "docker run -e KEY=(hidden) image"),
    (["curl", "-u", "me:abc", "https://h/x"], "curl -u (hidden) https://h/x"),
    (["curl", "-o", "out.html", "https://h/a/b"], "curl -o out.html https://h/a/b"),
    (["git", "clone", "https://me:abc@host/r?x=1#f"],  # trufflehog:ignore
     "git clone https://host/r?…"),
    (["sh", "-c", "sleep 5; echo hi"], "sh -c sleep …"),
    (["sh", "-c", "PW_TOKEN=abc run it"], "sh -c PW_TOKEN=(hidden) …"),
    (["x", '{"a": 1}'], "x {…"),
    (["x", "a\x1b[31mb"], "x a\ufffd[31mb"),
    (["llama-server", "--model", "/m/blobs/sha256-" + "ab12" * 16, "--port", "40001"],
     "llama-server --model /m/blobs/sha256-" + "ab12" * 16 + " --port 40001"),
    ([], ""),
])
def test_what_is_no_secret_stays_readable(args: list[str], expected: str) -> None:
    assert shown(*args) == expected


def test_a_very_long_command_is_cut() -> None:
    assert len(shown("x", *["word"] * 5000)) < 2100
    assert len(shown("x", "y" * 5000)) < 300


@pytest.fixture
def child(tmp_path: Path):
    """A sleeping process with a secret in its arguments."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", f"--api-key={S}", "--port", "80"],
        cwd=tmp_path,
    )
    deadline = time.monotonic() + 10
    while b"--port" not in Path(f"/proc/{proc.pid}/cmdline").read_bytes():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    yield proc
    proc.kill()
    proc.wait()


def test_the_story_of_a_real_process(child, tmp_path: Path) -> None:
    told = story.tell(child.pid)
    assert told is not None
    assert told.command.endswith("-c import … --api-key=(hidden) --port 80")
    assert told.folder == str(tmp_path).replace(str(Path.home()), "~", 1)
    assert told.started_by[0].endswith(f"({os.getpid()})")
    assert abs(told.started - time.time()) < 60
    assert S not in repr(told)


def test_the_padding_of_a_renamed_program_is_no_argument() -> None:
    """nginx and postgres write their new title over the old one and fill up with zeros."""
    padded = b"nginx: worker process" + b"\0" * 400
    with patch("builtins.open", mock_open(read_data=padded)):
        assert story._command(1) == "nginx: …"


def test_a_long_address_is_cleaned_in_no_time() -> None:
    started = time.monotonic()
    shown("x", "https://h/" + "a" * 3900)
    assert time.monotonic() - started < 0.5


def test_there_is_no_story_without_a_process() -> None:
    assert story.tell(10**8) is None


def test_what_can_not_be_read_is_said_and_not_guessed(child, monkeypatch) -> None:
    def denied(*_args: object, **_kwargs: object) -> str:
        raise PermissionError("no")

    monkeypatch.setattr(story.os, "readlink", denied)
    told = story.tell(child.pid)
    assert told is not None and told.folder is None
    assert "Folder      not visible from here" in "\n".join(story.lines(told))


def test_a_crash_report_holds_no_raw_command(child, monkeypatch) -> None:
    """Textual prints the local variables of every frame when it crashes."""
    def broken(*_args: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(story, "_hide_one", broken)
    try:
        told = story.tell(child.pid)
        report = repr(told)
    except Exception as exc:
        report = "".join(
            traceback.TracebackException.from_exception(exc, capture_locals=True).format()
        )
    assert S not in report


def test_a_runners_model_file_is_the_one_thing_taken_raw(tmp_path: Path) -> None:
    blob = tmp_path / ("sha256-" + "ab12" * 16)
    for args in (["--model", str(blob)], [f"--model={blob}"]):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *args])
        try:
            deadline = time.monotonic() + 10
            while (found := story.model_file(proc.pid)) is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert found == blob.name
        finally:
            proc.kill()
            proc.wait()
    assert story.model_file(os.getpid()) is None


# ---------------------------------------------------------------------------
# Why it was started: the public unit file, never a unit's own description
# ---------------------------------------------------------------------------


@pytest.fixture
def unit_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "system").mkdir()
    (tmp_path / "user").mkdir()
    monkeypatch.setattr(story, "_SYSTEM_UNITS", (tmp_path / "system",))
    monkeypatch.setattr(story, "_USER_UNITS", (tmp_path / "user",))
    return tmp_path


def test_a_service_is_explained_by_its_unit_file(unit_files: Path) -> None:
    (unit_files / "system/ollama.service").write_text("[Unit]\nDescription=Ollama Service\n")
    assert story.why("/system.slice/ollama.service") == "Ollama Service"
    (unit_files / "system/ollama.timer").write_text("[Timer]\n")
    assert story.why("/system.slice/ollama.service") == (
        "Ollama Service (has a timer of that name)"
    )


def test_a_template_unit_names_its_instance(unit_files: Path) -> None:
    (unit_files / "system/getty@.service").write_text("[Unit]\nDescription=Getty on %I\n")
    assert story.why("/system.slice/system-getty.slice/getty@tty1.service") == "Getty on tty1"


def test_a_users_own_ollama_service_is_not_the_systems(unit_files: Path) -> None:
    (unit_files / "system/ollama.service").write_text("[Unit]\nDescription=Ollama Service\n")
    me = os.getuid()
    mine = f"/user.slice/user-{me}.slice/user@{me}.service/app.slice/ollama.service"
    assert story.why(mine) is None
    (unit_files / "user/ollama.service").write_text("[Unit]\nDescription=my notes\n")
    assert story.why(mine) == "my notes"
    # A folder of that name somewhere else is nobody's service.
    assert story.why("/user.slice/ollama.service") is None


@pytest.mark.parametrize("path", [
    "/user.slice/user-1000.slice/user@1000.service/app.slice/run-r45fe.scope",
    "/system.slice/run-u12.service", "/", "", "/system.slice/../../etc/x.service",
])
def test_a_transient_unit_is_never_described(unit_files: Path, path: str) -> None:
    """Its description is the whole command line."""
    (unit_files / "system/run-u12.service").write_text(f"[Unit]\nDescription=x --key {S}\n")
    assert story.why(path) is None
