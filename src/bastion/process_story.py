"""The story of one process: its command, its folder, who started it, and why.

This is the only module that reads what another program was told. It is for the screen of
the person at this machine: the dashboard's program list and ``bastion diagnose``. The
broker must not import it, because names are all that may leave over the port.

Secrets are hidden while a command line is read, even for your own screen: dashboards end
up in screenshots. And Textual prints the local variables of every frame when it crashes,
so no raw text may sit in a frame that an exception can pass through.
"""

from __future__ import annotations

import os
import pwd
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from bastion.hostproc import clean_name, kernel_name, start_ticks

_HIDDEN = "(hidden)"
_LONGEST_ARGUMENT = 200
_LONGEST_COMMAND = 2000
_LONGEST_READ = 4000  # an argument beyond this is not looked at, so it is not shown either
_READ_AT_MOST = 65536  # bytes of a command line; the kernel allows megabytes

# Whole words that announce a secret. "tokens" is not among them: --max-tokens 20 must
# stay readable. It counts when it is the whole name.
_SECRET_WORDS = frozenset({
    "key", "keys", "apikey", "authkey", "secret", "secrets", "token", "password", "passwords",
    "passwd", "passphrase", "passcode", "pass", "pwd", "pw", "auth", "authorization", "bearer",
    "credential", "credentials", "cred", "creds", "cookie", "cookies", "signature", "sig", "pat",
    "jwt", "psk", "otp", "passin", "passout",
})
# PGPASSWORD and the like are one word.
_SECRET_ENDINGS = (
    "password", "passwd", "passphrase", "pass", "pwd", "secret", "token", "credentials", "creds",
    "jwt", "psk", "auth", "steamaccount", "apikey", "authkey", "accesskey", "secretkey",
    "privatekey", "masterkey", "encryptionkey",
)
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_LONG_FLAG = re.compile(r"--[A-Za-z][\w.-]*(=.*)?", re.DOTALL)

# Keys that give themselves away by how they start.
_KNOWN_KEYS = re.compile(
    r"(?:sk|pk|rk)-[\w-]{16,}|(?:sk|pk|rk)_(?:live|test)_\w{10,}|gh[a-z]_\w{20,}"
    r"|github_pat_\w{20,}|glpat-[\w-]{16,}|gls[a-z]_\w{16,}|xox[a-z]-[\w-]{10,}|xapp-[\w-]{10,}"
    r"|A[KS]IA[0-9A-Z]{12,}|AIza[\w-]{20,}|ya29\.[\w.-]{10,}|hf_\w{20,}|bst_[\w-]{20,}"
    r"|hvs\.[\w-]{10,}|npm_\w{20,}|pypi-[\w-]{16,}|tskey-[\w-]{10,}|whsec_\w{10,}"
    r"|shp[a-z]{2}_\w{10,}|SG\.[\w.-]{16,}|do[a-z]_v1_\w{16,}|AGE-SECRET-KEY-\w+"
    r"|\d{8,10}:AA[\w-]{20,}|eyJ[\w-]{8,}\.[\w.-]+"
)
_URL = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)(\S*)")
_NEXT_URL = re.compile(r"([,;])(?=[A-Za-z][A-Za-z0-9+.-]*://)")
# After these, "name:word" is an image or a model and its tag. After any other scheme it is
# a host and its port, and what can't be a port is a password: redis://me:abc.
_TAGGED = frozenset({
    "docker", "docker-daemon", "docker-archive", "oci", "oci-archive", "containers-storage",
    "ollama", "hf", "huggingface", "ms", "modelscope", "rlcr",
})
_KEY_IN_A_PATH = re.compile(r"(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}")
_IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# What may stand before "=" as a name. Anything else, such as root:abc@tcp(db)/x?a=b, is
# looked at as a whole.
_SETTING_NAME = re.compile(r"[\w.+/:-]+")
# After -p, which is a port for some programs and a password for others. Names are hidden
# there too, as in `cargo build -p mycrate`: a list of the programs for which it is a name
# would uncover the password of every tool that these programs start.
_NO_PASSWORD = re.compile(
    r"[\d.,:-]+(?:/\w+)?|[.~]?/.*|\.\.?|[a-z0-9._-]+/[a-z0-9._/-]*"
    r"|[\w-]+\.(?:json|ya?ml|toml|txt|ini|cfg|conf|py|js|ts|sh)"
)
# A switch that turns something off takes no value: --no-auth, --noauth.
_TURNS_OFF = re.compile(r"--?no(?:-.*|auth|pass|passwd|password)")
_CONSOLE_COMMAND = re.compile(r"\+[a-z_.]{3,}")  # +app_update, of a game server
_WINDOWS_STYLE = re.compile(r"/(?:p|gp|pth):", re.IGNORECASE)  # xfreerdp /p:abc


@dataclass(frozen=True)
class _Flags:
    """The flags of a program that take a secret, though their names don't say so."""

    short: str = ""  # -u me:abc and -ume:abc
    glued: str = ""  # only -pabc; a lone -p takes nothing
    env: str = ""  # -e NAME=abc: the name may stay
    plain: str = ""  # -X PATCH: an ordinary value, so the letters after it are no flags
    long: frozenset[str] = frozenset()  # --user me:abc
    long_env: frozenset[str] = frozenset()  # --env NAME=abc
    pair: frozenset[str] = frozenset()  # --setenv NAME abc

    def and_those_of(self, other: _Flags) -> _Flags:
        return _Flags(
            self.short + other.short, self.glued + other.glued, self.env + other.env,
            self.plain + other.plain, self.long | other.long, self.long_env | other.long_env,
            self.pair | other.pair,
        )


def _for(names: str, flags: _Flags) -> dict[str, _Flags]:
    return dict.fromkeys(names.split(), flags)


_PROGRAMS: dict[str, _Flags] = {
    "curl": _Flags("uUHbdFE", plain="cCDeKmoQrtTwxXyYz", long=frozenset({
        "user", "proxy-user", "header", "proxy-header", "cookie", "data", "data-raw", "data-ascii",
        "data-binary", "data-urlencode", "form", "form-string", "json", "url-query", "cert",
    })),
    "wget": _Flags(long=frozenset({"header", "post-data", "body-data", "user"})),
    **_for(
        "mysql mysqldump mysqladmin mysqlimport mysqlcheck mysqlshow mysqlslap mysqlpump "
        "mysqlbinlog mysqlsh mariadb mariadb-dump mariadb-admin mariadb-import mariadb-check "
        "mariadb-show mariadb-slap mariadb-binlog 7z 7za 7zr 7zz rar unrar",
        _Flags(glued="p"),
    ),
    **_for(
        "sshpass mycli pgcli mongo mongosh mongodump mongorestore mongoimport mongoexport "
        "mongostat mongotop mongofiles mydumper myloader openfortivpn rdesktop cqlsh "
        "cypher-shell twine poetry yt-dlp youtube-dl login",  # docker login, az login
        _Flags("p"),
    ),
    **_for("redis-cli redis-benchmark valkey-cli keydb-cli http https xh", _Flags("a")),
    "ab": _Flags("A"),
    "lftp": _Flags("u"),
    **_for("ipmitool sqlcmd bcp mosquitto_pub mosquitto_sub mosquitto_rr zip unzip", _Flags("P")),
    **_for("ldapsearch ldapadd ldapmodify ldapdelete ldapwhoami", _Flags("w")),
    "smbclient": _Flags("U"),
    "ssh-keygen": _Flags("NP"),
    "ttyd": _Flags("c"),
    "openssl": _Flags(long=frozenset({"k", "K"})),
    **_for(
        "docker podman nerdctl docker-compose podman-compose",
        _Flags(env="e", long_env=frozenset({"env", "build-arg"})),
    ),
    **_for(
        "ansible ansible-playbook", _Flags(env="e", long_env=frozenset({"extra-vars"})),
    ),
    "systemd-run": _Flags(env="E", long_env=frozenset({"setenv"})),
    **_for("consul nomad serf", _Flags(long=frozenset({"encrypt"}))),
    "flatpak": _Flags(long_env=frozenset({"env"})),
    "kubectl": _Flags(long_env=frozenset({"from-literal"})),
    "bwrap": _Flags(pair=frozenset({"setenv"})),
}
_VALUE_FLAGS = frozenset({"--value", "--body", "--secret-string", "-b"})
# What comes after these is a name somebody chose, and no program that was started.
_NAMING_FLAGS = frozenset({"--name", "--hostname", "--network", "--service-name"})


def _names_a_secret(name: str) -> bool:
    words = [word.lower() for word in _WORD.findall(name)]
    return (
        words == ["tokens"]
        or any(word in _SECRET_WORDS or word.endswith(_SECRET_ENDINGS) for word in words)
        or (name.isupper() and name.endswith("KEY"))
        or name.endswith("sonar.login")
    )


def _is_the_name_of_a_secret(arg: str) -> bool:
    """A plain word that says "the next one is secret": ``password``, ``GH_TOKEN``,
    ``//registry/:_authToken``. Its last part has to say so: ``token.py`` is a file."""
    name = re.split(r"[/:]", arg.removeprefix("+"))[-1]  # +rcon_password abc
    last = _WORD.findall(name)[-1:]
    return bool(re.fullmatch(r"[\w.-]+", name)) and bool(last) and _names_a_secret(last[0])


def _cut(text: str) -> str:
    text = clean_name(text, _LONGEST_ARGUMENT + 1)
    return text if len(text) <= _LONGEST_ARGUMENT else text[:_LONGEST_ARGUMENT] + "…"


def _is_port(text: str) -> bool:
    """A number that no port can have is a password."""
    return bool(re.fullmatch(r"[0-9]{1,5}", text)) and int(text) <= 65535


def _hide_address(match: re.Match[str]) -> str:
    """An address without its login, its settings, and what looks like a key in its path.

    Cameras take the login in the path, as in ``/user=me&password=abc``.
    """
    scheme, rest = match.groups()
    rest, *more = re.split(r"([?#;])", rest, maxsplit=1)
    host, _, path = rest.partition("/")
    _, colon, port = host.rpartition(":")
    if "@" in host:
        rest = rest[host.rindex("@") + 1:]
    elif "@" in path and colon and not _is_port(port):
        rest = rest.rpartition("@")[2]  # a password with a slash in it
    elif more and "@" in more[1] and colon and not _is_port(port):
        rest = _HIDDEN  # a password with a ? or a ; in it
    elif (
        colon and port and not _is_port(port)
        and not (host.startswith("[") and host.endswith("]"))  # http://[::1]/x
        and scheme[:-3].lower() not in _TAGGED
    ):
        rest = _HIDDEN  # a login without its host
    host, slash, path = rest.partition("/")
    path, equals, _ = path.partition("=")
    path = _KEY_IN_A_PATH.sub("…", path) + (equals and "=…")
    return scheme + host + slash + path + (more[0] + "…" if more else "")


def _cut_at_a_secret(arg: str) -> str | None:
    """Settings in one argument: ``username=me,password=abc``. From the first secret on
    nothing is shown, as a value may hold the sign that separates. What stands before it is
    judged as a whole, as it may be an address. ``None`` without a secret in it."""
    place = 0
    for part in re.split(r"([,&;])", arg):
        *names, value = part.split("=")  # volume-opt=password=abc has two names
        while names and re.search(r"@|://", names[-1]):
            names.pop()  # an address with ?authSource=admin is no name
            value = ""
        count = next((n for n, name in enumerate(names or [value], 1) if _names_a_secret(name)), 0)
        inner = value.partition(":")[0]  # headers=Authorization:abc
        if place and (count or (value != inner and _names_a_secret(inner))):
            before, sign = arg[:place - 1], arg[place - 1]
            # The cut may go through a login, whose first half looks like a host and a port.
            login = re.search(r"://[^@/\s]*:([^@/\s]*)[^@\s]*$", before)
            if login and not _is_port(login[1]):
                before = before[:login.start()] + "://" + _HIDDEN
            shown = "".join(f"{_cut(name)}=" for name in names[:count or None])
            return _hide_one(before) + sign + shown + ("" if count else f"{inner}:") + _HIDDEN
        place += len(part)
    return None


def _hide_one(arg: str) -> str:
    """One argument, judged by itself."""
    if arg[:1] in ("{", "["):
        return arg[0] + "…"
    words = arg.split(None, 1)
    if len(words) > 1 or (words and words[0] != arg):
        return _hide_one(words[0]) + " …"
    name, equals, value = arg.partition("=")
    if equals and "://" not in name and _SETTING_NAME.fullmatch(name):
        if _names_a_secret(name):
            return f"{_cut(name)}={_HIDDEN}"
        return f"{_hide_one(name)}={_hide_one(value) if value else ''}"
    if equals and "://" not in name:
        if (cut := _cut_at_a_secret(arg)) is not None:
            return _cut(cut)
        if _names_a_secret(name):  # user[password]=abc, $PASSWORD=abc
            return _HIDDEN
    if "://" in arg:
        # A list of addresses is cleaned one by one.
        parts = _NEXT_URL.split(arg)
        return _cut("".join(
            _KNOWN_KEYS.sub(_HIDDEN, _URL.sub(_hide_address, part)) for part in parts
        ))
    if _WINDOWS_STYLE.match(arg):
        return f"{arg.partition(':')[0]}:{_HIDDEN}"
    name, colon, value = arg.partition(":")
    if colon and value and _names_a_secret(name):
        return f"{_cut(name)}:{_HIDDEN}"
    login, at, host = arg.rpartition("@")
    if at and ":" in login and not _IMAGE_DIGEST.fullmatch(host):
        return f"{_HIDDEN}@{_cut(host)}"
    return _cut(_KNOWN_KEYS.sub(_HIDDEN, arg))


def _name_only(setting: str) -> str:
    """``NAME=abc`` with the value hidden, whatever the name says."""
    name, equals, _ = setting.partition("=")
    if equals and _SETTING_NAME.fullmatch(name):
        return f"{_cut(name)}={_HIDDEN}"
    return _hide_one(setting) if not equals or setting[:1] in ("{", "[") else _HIDDEN


def _after_flag(arg: str, flags: _Flags) -> tuple[str, str]:
    """The flag *arg* as it is shown, and what the next argument is.

    That is "" (nothing special), "plain" (its ordinary value), "secret", "env" (NAME=abc),
    "pair" (a name, and then its value), "port" (a port, or else a password) or "login"
    (a name, perhaps with a password after a colon).
    """
    name, equals, value = arg.lstrip("-").partition("=")
    kind = next((kind for kind, names in (
        ("secret", flags.long), ("env", flags.long_env), ("pair", flags.pair),
    ) if name in names), "")
    if not arg.startswith("--") and not kind:
        for place, letter in enumerate(arg[1:], start=2):
            rest = arg[place:]
            if letter in flags.short or (letter in flags.glued and rest):
                return (arg[:place] + _HIDDEN, "") if rest else (arg, "secret")
            if letter in flags.env:
                return (arg[:place] + _name_only(rest), "") if rest else (arg, "env")
            if letter in flags.plain:
                return (arg[:place] + _hide_one(rest), "") if rest else (arg, "plain")
            if letter in "-=./" or letter.isspace():
                break  # no cluster of letters after all
    if kind and not equals:
        return arg, kind
    if kind:
        dashes = arg[:len(arg) - len(arg.lstrip("-"))]
        return f"{dashes}{name}={_HIDDEN if kind == 'secret' else _name_only(value)}", ""
    if equals or re.search(r"\s", arg) or _TURNS_OFF.fullmatch(arg):
        return _hide_one(arg), ""
    if _names_a_secret(arg):
        return _hide_one(arg), "secret"
    # For any program we don't know. In a list of programs one is always missing.
    if arg in ("-p", "-P") and arg[1] not in flags.glued:
        return arg, "port"
    return _hide_one(arg), "login" if arg in ("-u", "-U", "-A", "--user", "--login") else ""


def _maybe_secret(arg: str, kind: str) -> str:
    """What comes after a ``-p`` or ``-u`` of a program we don't know."""
    if kind == "port":
        return _hide_one(arg) if _NO_PASSWORD.fullmatch(arg) else _HIDDEN
    name, colon, _ = arg.partition(":")
    if colon and "/" not in arg and not _NO_PASSWORD.fullmatch(arg):
        return f"{_cut(name)}:{_HIDDEN}"
    return _hide_one(arg)


def hide(args: Iterable[str]) -> list[str]:
    """The arguments of a command, with every secret we know how to recognise hidden.

    When in doubt it hides: a hidden folder name costs a look, a shown key costs a key.
    """
    shown: list[str] = []
    flags = _Flags()
    coming = ""  # what the argument before makes of this one
    before = ""
    named = False  # the name of a secret was given, so a later --value holds it
    console = False  # words with a plus sign are commands
    length = 0
    for arg in args:
        is_flag = arg.startswith("-") and len(arg) > 1
        console = console or arg.startswith("+")
        if console and coming == "secret" and _CONSOLE_COMMAND.fullmatch(arg):
            coming = ""  # +login anonymous +app_update 740
        if len(arg) > _LONGEST_READ:
            text, coming = f"({len(arg)} characters)", ""
        elif named and arg in _VALUE_FLAGS:
            text, coming = arg, "secret"
        elif is_flag and (coming in ("", "port", "login") or _LONG_FLAG.fullmatch(arg)):
            text, coming = _after_flag(arg, flags)
        elif is_flag and (after := _after_flag(arg, flags))[1] in ("secret", "env", "pair"):
            # The flag before only sounded secret (--no-auth-warning -a abc). This one is.
            text, coming = after
        elif coming == "pair" and "=" not in arg:
            text, coming = _cut(arg), "secret"
        elif coming in ("env", "pair"):
            text, coming = _name_only(arg), ""
        elif coming == "secret":
            text = _HIDDEN
            # `passwd -6 abc`, and `--secret dbPassword abc`: that was not it yet.
            option = is_flag and len(arg) <= 3 and before.endswith("passwd")
            if not option and not _is_the_name_of_a_secret(arg):
                coming = ""
        else:
            # Not only the first argument: sudo, env and timeout start other programs, also
            # right after a flag of their own. Flags are added and never taken away, as the
            # word may be a file and no program.
            known = None
            if before not in _NAMING_FLAGS and "://" not in arg:
                known = _PROGRAMS.get(os.path.basename(arg).partition(":")[0].lower())
                flags = flags.and_those_of(known) if known else flags
            if coming in ("port", "login") and not (known and ":" not in arg):
                text = _maybe_secret(arg, coming)  # -u mysql:abc is a login
            else:
                text = _hide_one(arg) if arg else "''"
            coming = "secret" if shown and _is_the_name_of_a_secret(arg) else ""
            named = named or bool(coming)
            if arg == "+login":  # steamcmd +login me abc
                coming = "pair"
        shown.append(text)
        before = arg
        length += len(text) + 1
        if length > _LONGEST_COMMAND:
            shown.append("…")
            break
    return shown


def _raw_arguments(pid: int) -> list[str]:
    with open(f"/proc/{pid}/cmdline", "rb") as cmdline:
        raw = cmdline.read(_READ_AT_MOST)  # a program that renames itself pads with zeros
    return [part.decode("utf-8", "replace") for part in raw.rstrip(b"\0").split(b"\0")]


def _command(pid: int) -> str | None:
    """The command of *pid*, safe to show, or ``None`` when it has none we may read.

    Nothing leaves this function as an exception, because the frames below it hold the
    raw text, and a crash report prints them.
    """
    try:
        return " ".join(hide(_raw_arguments(pid))).removesuffix("''") or None
    except OSError:
        return None
    except Exception:
        return "(could not be made safe to show)"


def model_file(pid: int) -> str | None:
    """The model file a runner of Ollama was started with, by its name in Ollama's store.

    Only a name of the form ``sha256-…`` comes back, so nothing else can slip out.
    """
    try:
        args = _raw_arguments(pid)
        for flag, following in zip(args, [*args[1:], ""], strict=True):
            name, _, glued = flag.partition("=")
            if name == "--model":
                found = re.fullmatch(r"(?:.*/)?(sha256-[0-9a-f]{64})", glued or following)
                return found[1] if found else None
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# Why: what the unit file says
# ---------------------------------------------------------------------------

# Not /run/systemd/transient: the description of a unit made by systemd-run is its whole
# command line.
_SYSTEM_UNITS: tuple[Path, ...] = tuple(map(Path, (
    "/etc/systemd/system", "/run/systemd/system", "/usr/local/lib/systemd/system",
    "/usr/lib/systemd/system", "/lib/systemd/system", "/run/systemd/generator",
)))
_USER_UNITS: tuple[Path, ...] = (
    Path.home() / ".config/systemd/user",
    Path.home() / ".local/share/systemd/user",
    *map(Path, ("/etc/systemd/user", "/usr/local/lib/systemd/user", "/usr/lib/systemd/user")),
)
_SLICES = r"(?:[^/]+\.slice/)*"
_SYSTEM_SERVICE = re.compile(rf"/system\.slice/{_SLICES}([^/]+\.service)")
_USER_SERVICE = re.compile(
    rf"/user\.slice/user-(\d+)\.slice/user@\1\.service/{_SLICES}([^/]+\.service)"
)


def _unescape(name: str) -> str:
    return re.sub(r"\\x([0-9a-f]{2})", lambda m: chr(int(m[1], 16)), name)


def why(unit: str) -> str | None:
    """What the public unit file says about the service at this path, if it is one.

    The whole path counts, not the last part: any user can make a folder called
    ``ollama.service`` of their own.
    """
    if found := _SYSTEM_SERVICE.fullmatch(unit):
        service, folders = found[1], _SYSTEM_UNITS
    elif (found := _USER_SERVICE.fullmatch(unit)) and int(found[1]) == os.getuid():
        service, folders = found[2], _USER_UNITS
    else:
        return None
    if service.startswith("run-"):
        return None
    base = service.removesuffix(".service")
    template, at, instance = base.partition("@")
    names = [base, f"{template}@"] if at else [base]

    def first(suffix: str) -> Path | None:
        files = (folder / f"{name}{suffix}" for name in names for folder in folders)
        return next((file for file in files if file.is_file()), None)

    try:
        file = first(".service")
        text = file.read_text(errors="replace") if file else ""
        has_timer = first(".timer") is not None
    except OSError:
        return None
    said = re.search(r"^Description=(.+)$", text, re.MULTILINE)
    if not said:
        return None
    words = said[1].replace("%i", instance).replace("%I", _unescape(instance))
    words = clean_name(re.sub(r"%.", "", words).strip(), 120)
    return f"{words} (has a timer of that name)" if has_timer else words


# ---------------------------------------------------------------------------
# The story
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Story:
    """What there is to say about one process. ``None``: it can't be seen from here."""

    pid: int
    name: str
    command: str | None
    folder: str | None
    started: float | None
    started_by: tuple[str, ...]
    user: str | None
    service: str | None


def _parent(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            return int(stat.read().rpartition(b")")[2].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def _ancestors(pid: int) -> tuple[str, ...]:
    chain: list[str] = []
    while len(chain) < 8 and (pid := _parent(pid)) > 0:
        name = kernel_name(pid) or "?"
        chain.append(name if chain else f"{name} ({pid})")
    return tuple(chain)


def _started(pid: int) -> float | None:
    ticks = start_ticks(pid)
    try:
        booted = re.search(r"^btime (\d+)$", Path("/proc/stat").read_text(), re.MULTILINE)
    except OSError:
        return None
    if ticks is None or booted is None:
        return None
    return int(booted[1]) + ticks / os.sysconf("SC_CLK_TCK")


def _folder(pid: int) -> str | None:
    try:
        folder = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None
    home = str(Path.home())
    if folder == home or folder.startswith(home + "/"):
        folder = "~" + folder[len(home):]
    return clean_name(folder, _LONGEST_ARGUMENT)


def _user(pid: int) -> str | None:
    try:
        uid = os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def unit_path(pid: int) -> str:
    """The path of the unit *pid* runs in, from the top of the tree; "" when unknown."""
    try:
        lines = Path(f"/proc/{pid}/cgroup").read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return next((line[3:] for line in lines if line.startswith("0::")), "")


def tell(pid: int) -> Story | None:
    """The story of *pid*, or ``None`` when there is no such process."""
    name = kernel_name(pid)
    if name is None:
        return None
    return Story(
        pid=pid,
        name=name,
        command=_command(pid),
        folder=_folder(pid),
        started=_started(pid),
        started_by=_ancestors(pid),
        user=_user(pid),
        service=why(unit_path(pid)),
    )


def ago(since: float) -> str:
    """How long ago, in the one unit that matters."""
    seconds = max(0, time.time() - since)
    for size, unit in ((86400, "days"), (3600, "h"), (60, "min")):
        if seconds >= 2 * size or (unit == "min" and seconds >= size):
            return f"{seconds / size:.0f} {unit} ago"
    return "less than a minute ago"


def lines(told: Story) -> list[str]:
    """The story as lines of plain text, for the screen and for a terminal."""
    unseen = "not visible from here"
    rows = [
        ("Command", told.command or unseen),
        ("Folder", told.folder or unseen),
        ("Started", ago(told.started) if told.started else unseen),
        ("Started by", " < ".join(told.started_by) or unseen),
        ("User", told.user or unseen),
    ]
    if told.service:
        rows.append(("Service", told.service))
    return [f"PID {told.pid}  {told.name}", *(f"  {head:<11} {text}" for head, text in rows)]
