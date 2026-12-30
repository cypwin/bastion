# Security Guide

## Threat Model

BASTION is a local GPU broker. It is designed to run on a single machine or
trusted LAN. It is NOT designed for public internet exposure.

Default configuration (ADR-006):
- Binds to `127.0.0.1` (loopback only) on port 11434
- Loopback requests are exempt from authentication unless both
  `auth.enabled: true` and `auth.require_auth_loopback: true` are set
- A non-loopback bind (`0.0.0.0`, a LAN address) **refuses to start**
  unless `auth.enabled: true` — exposure is a deliberate, auth-gated
  decision, never a default
- A web page you have open gets nothing from the broker, unless it is a
  front end that Ollama lets in as well (see
  [Web pages](#web-pages-and-browser-front-ends)). The loopback exemption is
  a convenience for local programs. A browser is a local program too, and it
  sends requests on behalf of any page, which is why the guard exists
- No TLS (terminate TLS at a reverse proxy for remote access)
- Model management (pull, push, delete, copy, create, blob uploads) is
  open to every local process until you set a management token; see
  step 7 below

On a workstation that only you use, this keeps other machines out. It does
not protect you from programs on the workstation itself: they need no key.
For shared or remote access, follow the hardening steps below.

## What Is Protected, and Against Whom

| Who | As installed | On a network, with a key |
|---|---|---|
| Another machine | Kept out. BASTION listens only to its own machine | Needs the key for `/api`, `/v1` and `/broker`. Without it, it sees that BASTION is here and in which version (`/` and the agent card are open) |
| A web page you have open | Kept out, also when its own name was made to point at your machine. Front ends that Ollama lets in may use `/api` and `/v1` | The same, except that a page whose name points at your machine is asked for the key |
| A program on BASTION's machine, under any account | **Not kept out.** It can run and delete models, stop new work, restart BASTION, and read the status and the names of busy programs | **Not kept out,** unless you set `auth.require_auth_loopback: true`. Then it needs the key |
| The same program, once you set a [management token](#7-gate-model-management-and-the-safety-controls) | It can run, load and unload models. It can't delete or replace one through BASTION, nor drain, resume or restart BASTION or release the swap brake | The same |
| Someone with the key | There is no key | May do all that a program on this machine may do |
| Someone who listens on the network | Nothing crosses the network | **Not kept out.** Prompts, answers and the key go over the wire as they are, until a [reverse proxy](#3-add-tls-via-reverse-proxy) or an SSH tunnel encrypts them |

What BASTION does not do at all:

| Gap | What you can do |
|---|---|
| **Ollama's own port, 11435, asks for nothing.** Any program on the machine can use it and go around BASTION | A [firewall rule](#nftables-port-lockdown) |
| **All accounts of a machine share its loopback address.** BASTION can't tell them apart | Create a key with `bastion init`, then set both `auth.enabled: true` and `auth.require_auth_loopback: true` ([step 1](#1-enable-authentication)). The second does nothing without the first. Give the key only to those who may have it, and close Ollama's own port as well. Every program on the machine then needs the key, yours too. The `ollama` command can't send one, so it no longer works through BASTION, neither on the machine nor through a tunnel |
| **One program can crowd out the others.** It can send many requests, and call itself `interactive` | Against another machine: a [rate limit](#4-enable-rate-limiting). It counts per address, so it does not help between programs on this machine: they share one limit, and a greedy one uses it up for all of them. BASTION takes a program's word for its priority |
| **Open connections have no limit.** One machine on the network can use them all up, without a key | See [Known issues](../KNOWN_ISSUES.md#on-a-network-one-machine-can-take-up-all-connections) |
| **A model is not checked.** BASTION doesn't look at what a pulled model is or answers | Pull only from people you trust |

### Using BASTION from another machine

The `ollama` command has no way to send BASTION's key. Against a BASTION that wants one,
`ollama list` fails with "something went wrong", and `ollama run` says "You need to be
signed in to Ollama to run Cloud models". Your Ollama account has nothing to do with it.
Two ways work:

- **An SSH tunnel.** Run `ssh -N -L 11434:127.0.0.1:11434 you@the-machine` on the second
  machine. Programs there then use `localhost:11434`, the `ollama` command too. To BASTION
  they are programs on its own machine, so they need no key, and it can keep listening to
  that machine only. SSH encrypts the way. With `auth.require_auth_loopback` on, they need
  the key through the tunnel as well, and the `ollama` command does not work.
- **A program that can send a key.** Programs made for OpenAI have a field for it; the
  address is `http://the-machine:11434/v1`. Ollama's Python library takes the key from the
  variable `OLLAMA_API_KEY`.

## Reporting Vulnerabilities

If you discover a security vulnerability in BASTION, please report it
responsibly:

1. **Do NOT open a public issue.**
2. Use GitHub's
   [private security advisory](https://github.com/cypwin/bastion/security/advisories/new)
   feature to report the issue confidentially — this is the only reporting
   channel. See [`SECURITY.md`](../SECURITY.md) for what to include and when
   to expect an answer.

## Hardening Checklist

### 1. Enable Authentication

BASTION's canonical credential is an on-disk bearer token (ADR-006).
Issue one:

```bash
# writes ~/.config/bastion/token, mode 0600
bastion init
# replace an existing token
bastion init --rotate
```

The token is `bst_`-prefixed, 256-bit random, and compared in constant
time. It is read **only** from that file — never from environment
variables or command-line arguments.

BASTION does not check later who may read the file. A copy, or a file that came back from
a backup, can be open to every account on the machine. Close it again with
`chmod 600 ~/.config/bastion/token`. If someone may have read it, run
`bastion init --rotate`.

Enable auth in `broker.yaml`:

```yaml
auth:
  enabled: true
  # require_auth_loopback: true  # shared hosts: local programs need the key too
  # api_keys:                    # optional static keys, still supported
  #   - "your-secret-key-1"
  # lockout:
  #   enabled: true              # per-IP 30s lockout after 5 consecutive 401s
```

A `broker.yaml` that holds keys (`auth.api_keys`, `a2a.tokens`) must be private, or
any account on the machine can read them. `bastion --init-config` creates it with
mode 0600. For a file you wrote yourself, or one that 0.6.0 generated:

```bash
chmod 600 ~/.config/bastion/broker.yaml
```

Test with curl:

```bash
# From this machine (loopback) -- exempt by default, returns 200
curl http://localhost:11434/broker/status

# From another machine without a credential -- returns 401
curl http://<host>:11434/broker/status

# With the token -- returns 200
curl http://<host>:11434/broker/status \
  -H "Authorization: Bearer $(cat ~/.config/bastion/token)"
```

The dashboard and `bastion diagnose` take the key from a file, or from the
variable `BASTION_API_KEY`:

```bash
bastion-dashboard --api-key-file ~/.config/bastion/token
```

Don't use `--api-key` on a shared machine. Every local user can read the command
line of a running program.

Non-loopback binds refuse to start while `auth.enabled: false`; the fatal
error message includes the exact remediation. An empty `host` counts as
non-loopback, because the system then listens on every interface. Repeated
auth failures from one IP trip a 30-second lockout (tunable via
`auth.lockout`). Behind a reverse proxy, all callers have the same IP until you
[list the proxy](#list-the-proxy-in-trusted_proxies).

The broker keeps its key to itself: it is taken out of a request before the
request goes on to Ollama. Any other `Authorization` value is passed on.

### 2. Restrict Network Access

#### Bind to localhost only (the default)

Loopback-only is already the shipped default:

```yaml
server:
  host: "127.0.0.1"    # only accessible from this machine
```

To expose the broker on a LAN, set `host: "0.0.0.0"` (or a specific
address) **and** enable auth — the broker refuses to start otherwise.

#### Web pages and browser front ends

A web page can send requests to your machine. The browser says where they come
from, and the broker goes by that before it queues, loads or unloads anything:

| Request from | `/api/*`, `/v1/*` | `/broker/*`, `/a2a/*` |
|---|---|---|
| a page on `localhost` or `127.0.0.1`, any port | answered | answered, but the page can't read the answer |
| a desktop app's page: `app://`, `file://`, `tauri://`, `vscode-webview://`, `vscode-file://` | answered | refused, unless its host is `localhost` |
| a desktop app that switched its browser's web security off | answered | answered |
| a page named in `server.allowed_origins` | answered | refused |
| a page on a host from `server.trusted_hosts` or `server.public_url` | answered | answered, but the page can't read the answer |
| a file opened in a browser | refused, 403 | refused, 403 |
| any other page | refused, 403 | refused, 403 |
| a link, frame or picture on any page | refused, 403 | refused, 403 |
| a program that is no browser | answered | answered |

The first three rows, and a page on `0.0.0.0`, are what Ollama lets in by default.
To let in another front end, or a browser extension, name it the way
`OLLAMA_ORIGINS` does:

```yaml
server:
  allowed_origins:
    - "https://chat.example"
    - "chrome-extension://*"
```

Ollama's own `OLLAMA_ORIGINS` has no say in requests that come through BASTION.
The log names a page that was refused on `/api` or `/v1`. It has no line for a link,
a frame or a picture, because those don't say which page they are on.

#### DNS-rebinding guard

A page can also have its own name point at your machine. The browser then takes
the broker for part of that page. Its requests carry the page's name in the
`Host` header, and the broker goes by that (the gap behind Ollama's
CVE-2024-28224).

- **On this machine only** (the default): a request under any name but a loopback
  name, the bind host or the `public_url` host gets a 400.
- **On a network** (`0.0.0.0` or a LAN address): clients may call the broker by any
  name, but every one of them needs the key. Programs on the machine itself need
  none as long as they call the broker `localhost` or `127.0.0.1`.

Add other names here:

```yaml
server:
  trusted_hosts:
    - "bastion.lan"
```

On a network this list also shuts out every name that is not on it. That
includes the machine's own LAN address, so add that too if clients use it.

#### nftables port lockdown

Restrict Ollama's backend port (11435) so only BASTION can reach it.
This prevents local users from bypassing the broker.

```bash
# Create the bastion group
getent group bastion || sudo groupadd --system bastion

# Add your user to the group
sudo usermod -aG bastion $USER

# Add nftables rules
sudo nft add table inet bastion_guard
sudo nft add chain inet bastion_guard output '{ type filter hook output priority 0; policy accept; }'
sudo nft add rule inet bastion_guard output tcp dport 11435 skgid != bastion reject
```

The rule looks at the group a program runs under. Being a member of `bastion` is not
enough: your programs run under your login group. So start BASTION under the bastion group:

```bash
sg bastion -c "bastion"
```

Or turn it on in the system service (`systemd/bastion.service.example`):

```ini
[Service]
Group=bastion
```

A user service (`systemd/bastion-user.service.example`) can't run under another group.
With this rule it can't reach Ollama, so use the system service.

nft keeps the rule only until the next reboot. To have it back by itself, add it to
whatever loads your firewall at boot, for example `/etc/nftables.conf` with
`nftables.service`. Read that file first: the one Debian and Ubuntu ship begins with
`flush ruleset`, which also clears the rules of ufw and Docker.

### 3. Add TLS via Reverse Proxy

BASTION does not terminate TLS directly. Use a reverse proxy for HTTPS.

Do step 1 first, and add the proxy's name to `server.trusted_hosts`, or the
rebinding guard answers with a 400. The proxy runs on this machine, so BASTION
sees each of its callers arrive from loopback. A forwarding header such as
`X-Forwarded-For` tells them apart: a request that carries one is never treated
as local, and needs the token. Caddy sends that header by itself. With another
proxy, make sure that it does; without it, anyone who reaches the proxy gets in
as if they sat at this machine.

The A2A routes (`/a2a/*`, off by default) take the same token while `a2a.tokens` is
empty. An agent that holds it can also drain and restart the broker, so give agents
a token of their own in `a2a.tokens`. Then only those open the A2A routes, for
programs on this machine as well.

#### List the proxy in `trusted_proxies`

The rate limit and the lockout after wrong tokens count per address: the one the
connection comes from. Behind a proxy that is the proxy's own address, so all its
callers share one limit and one lockout. A single caller with wrong tokens then
locks out the rest.

Programs on this machine connect from `127.0.0.1`, and so does a proxy that runs
here. Until you list it, its callers therefore share the limit with your local
programs too. A stranger without a key can use it up, and your local programs then
get a 429. With `auth.require_auth_loopback` on, the lockout is shared in the same way.

To tell the callers apart, list the proxy:

```yaml
rate_limit:
  trusted_proxies: ["127.0.0.1"]   # the address the proxy connects from
```

BASTION then reads `X-Forwarded-For` on requests from that address. From the right,
the first address that is not itself a listed proxy counts. The lockout uses the list
too, also while `rate_limit.enabled` is false.

From an address that is not listed, `X-Forwarded-For` is not read for this. A caller
that makes up a new address for each request still counts as one caller.

- List a proxy only if it sets or extends `X-Forwarded-For` itself. If it passes on
  what the caller sent, every caller can make up an address.
- With `127.0.0.1` listed, a program on this machine can make up addresses again:
  BASTION can't tell it from the proxy. The rate limit and the lockout then hold for
  the proxy's callers, not for local programs.
- List single addresses. A network such as `192.168.1.0/24` is accepted too, but then
  every machine in it is believed. Each can make up addresses and escape the limit and
  the lockout, either directly or through a proxy that keeps what the caller sent. Use a
  network only if the proxy's address changes, as it can in a container, and nothing
  else is in that network.
- Never list `*`. It believes everyone.

BASTION logs a warning at the start when the list holds a network or `*`.

#### Caddy (recommended -- automatic HTTPS)

```
bastion.local {
    reverse_proxy localhost:11434
}
```

#### nginx

```nginx
# In broker.yaml, list this proxy: rate_limit.trusted_proxies: ["127.0.0.1"]
# Without that, all its callers share one rate limit and one lockout.
server {
    listen 443 ssl;
    server_name bastion.local;

    ssl_certificate /etc/ssl/certs/bastion.crt;
    ssl_certificate_key /etc/ssl/private/bastion.key;

    location / {
        proxy_pass http://127.0.0.1:11434;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_buffering off;          # important for streaming
        proxy_read_timeout 660s;      # more than the wait in the queue plus the answer
    }
}
```

### 4. Enable Rate Limiting

Keep one machine on the network from sending too much. Programs on BASTION's own
machine share one address, and so one limit:

```yaml
rate_limit:
  enabled: true
  requests_per_minute: 60
  burst: 10
```

Adjust `requests_per_minute` based on your expected traffic. The `burst`
parameter allows short spikes above the sustained rate. Behind a reverse proxy,
[list the proxy](#list-the-proxy-in-trusted_proxies), or all its callers share one
limit with each other and with the programs on this machine. A call to a safety
control that carries the right management token is never limited, so you can
still drain the broker while another program on your machine floods it.

### 5. Systemd Security Hardening

Running and restarting the broker needs no sudoers rule: restarts go through the
auth-gated, audit-logged `POST /broker/control/restart` endpoint (the broker
drains gracefully and re-execs itself), and the user-mode unit
(`systemd/bastion-user.service.example`) runs entirely without root —
see `systemd/README.md`. Two optional extras of the desktop do add a sudoers
rule, if you set them up: a [launcher that asks for no
password](deployment.md#desktop-launcher), and [GPU fan
control](deployment.md#gpu-fan-control-optional).

The example service file includes security directives:

```ini
[Service]
# Run as your user (not a dedicated bastion user)
User=<RUN_USER>

# Filesystem protection. The records go to /var/lib/bastion, open to that user only
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=<BASTION_DIR>
StateDirectory=bastion
StateDirectoryMode=0700
Environment=BASTION_DATA_DIR=/var/lib/bastion

# Privilege escalation prevention
NoNewPrivileges=true
PrivateTmp=true

# Network restrictions
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

# Capability restrictions
CapabilityBoundingSet=
LockPersonality=true
MemoryDenyWriteExecute=true
RestrictRealtime=true
RestrictSUIDSGID=true
SystemCallArchitectures=native
```

### 6. Audit Log Security

Audit logs are written to `~/.local/share/bastion/bastion-audit.jsonl`. The system
service writes them to `/var/lib/bastion/bastion-audit.jsonl`.

BASTION creates the log, its rotated copies, the memory journal and the database
with mode 0600, so only the account that runs the broker can read them. It creates
the data folder with mode 0700. At each start it sets these modes again on what an
older version left open. If `BASTION_DATA_DIR` names a folder that already exists,
BASTION leaves that folder's own mode alone.

Configure audit tier in `broker.yaml`:

```yaml
audit:
  tier: 2                # 1 = no content, 2 = hashes (default), 3 = full text
  content_hashing: true  # false = no hashes, at any tier
```

**The tiers cover agent tasks only.** Hashes and text are kept for an A2A `infer`
task whose answer is not streamed. An ordinary `/api` or `/v1` request leaves no
content in the log, at any tier.

| Line in the log | What it holds |
|---|---|
| Every line | Time and kind of event |
| `request_complete`: an ordinary request that went through the queue | Model, route, priority tier, time in the queue, how long the answer took, its status, whether it was streamed, the agent ID and complexity if the client sent them, and how the model was chosen |
| `a2a_infer_complete`: an agent task | Task, context and skill IDs, model, tokens in the answer, duration, status |
| ... at tier 2 | Also SHA-256 hashes of the prompt and the answer |
| ... at tier 3 | Also the full prompt and answer. For debugging only: do not use it with sensitive data |

An ordinary request is logged without its result, its token counts, a request ID or
the caller's address. A failed one looks like a good one. So this log can't prove
what was asked, or by whom.

The hashes and the texts go to the log file only. `/broker/status` lists recent
events without them.

### 7. Gate Model Management and the Safety Controls

Ollama has no authentication, and the loopback exemption above lets every
local process through. Without this step, any program on the host, a coding
agent included, can pull, delete, copy or replace a model with one request.
The model-management gate closes that on BASTION's port: pull, push, delete, copy, create,
blob uploads and Ollama's ollama.com account routes (`/api/me`,
`/api/signin`, `/api/signout`, `/api/user/...`, `/api/usage`, `/api/balance`,
`/api/experimental/web_search`, `/api/experimental/web_fetch`) need a token from
every caller, loopback included. Inference and the read-only routes (`/api/tags`,
`/api/ps`, `/api/show`) stay open.

The same token guards BASTION's own safety controls: restart, drain, resume and
the swap-brake override (`/broker/control/restart`, `/broker/drain`,
`/broker/resume`, `/broker/swap-brake`). Without it, a local process could
release the brake that limits model swaps, or lift the drain the watchdog put on
during a GPU fault. The admin key still applies on top. Preload, unload, status
and health stay open.

Every request path must also be in plain form, gate or no gate: a path with
a percent sign left after one decode (double encoding), a `.` or `..`
segment, a backslash or a control character gets a 400. A doubled or trailing
slash gets a redirect to the clean path instead, and the request that follows
meets the gate. Without the rule, a spelling such as
`/api/delete/%252e%252e/..` reached Ollama as `/api/delete` while the gate saw
`/`, and `/api/./chat` ran without the scheduler.

The broker never stores the token, only its SHA-256. Create both:

```bash
python3 -c 'import secrets, hashlib; t = "bst_" + secrets.token_urlsafe(32); print(t); print(hashlib.sha256(t.encode()).hexdigest())'
```

Keep the first line (the token) where the processes you want to keep out
cannot read it, for example a root-only file. Give the broker the second
line (the hash) where they cannot change it, for example a root-owned
systemd drop-in:

```ini
# /etc/systemd/system/bastion.service.d/management-token.conf
[Service]
Environment=BASTION_MANAGEMENT_TOKEN_SHA256=<the hash>
```

The environment variable wins over `auth.management_token_sha256` in
`broker.yaml`, so a config edit cannot turn the gate off while it is set.
A hash that is not 64 hex characters refuses all management and the four
safety controls with a 503 until it is fixed. A blank value counts as not 64 hex
characters, both as an empty variable and as `management_token_sha256:` with
nothing after it; only leaving the key out turns the gate off. The hash of an
empty token is refused the same way.

Send the token in the `X-Bastion-Management-Token` header:

```bash
printf 'X-Bastion-Management-Token: %s\n' "$(sudo cat /etc/bastion/management-token)" |
  curl -H @- http://127.0.0.1:11434/api/pull -d '{"model": "llama3.2:3b"}'
```

Feed it in through a pipe like this, not with `-H "...: $(cat ...)"`. Any process
on the machine can read curl's command line, and a pull keeps it there for the
whole download.

The token may hold non-ASCII characters; the hash is over its UTF-8 bytes, and
the header may carry it as UTF-8 or latin-1.

The `ollama` command line cannot send that header. With the gate on, run it
against Ollama's own port as the broker's group instead, for example
`sudo -g bastion env OLLAMA_HOST=127.0.0.1:11435 ollama pull llama3.2:3b`
when port 11435 is restricted to that group.

Check the running broker: `/broker/status` reports `management_gate` with
its state (`off`, `on` or `misconfigured`) and a count of refused requests.
`bastion --validate` warns while the gate is off; it reads only your shell
and the config, so a hash set in a systemd drop-in shows on `/broker/status`,
not there.

What this does not stop:

- A program that asks Ollama's own port, 11435, instead. The
  [firewall rule](#nftables-port-lockdown) closes that way. But if your account is a member
  of the group `bastion`, every program you start can switch to the group with `sg`. The
  system service does not need you to be a member.
- A process that can edit the broker's code or its service file.
- A process that can edit `broker.yaml`. It can switch the swap brake off or set
  `gpu.hardware_gate_fail_mode: open`, and the next restart applies it.
- A process that runs as the broker's own user. It can kill the broker, and
  systemd then starts it again with whatever the config says.

To close the last three, run the broker as a user of its own, and let root own its
code, its config and its service file.

## Supported Versions

Security fixes go into the newest release. [SECURITY.md](../SECURITY.md#supported-versions)
names it.
