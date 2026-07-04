# Security Guide

## Threat Model

BASTION is a local GPU broker. It is designed to run on a single machine or
trusted LAN. It is NOT designed for public internet exposure.

Default configuration (ADR-006):
- Binds to `127.0.0.1` (loopback only) on port 11434
- Loopback requests are exempt from authentication unless
  `auth.require_auth_loopback: true` is set
- A non-loopback bind (`0.0.0.0`, a LAN address) **refuses to start**
  unless `auth.enabled: true` — exposure is a deliberate, auth-gated
  decision, never a default
- A DNS-rebinding guard rejects requests with foreign `Host` headers and
  cross-origin browser requests to `/broker/*` and `/a2a/*`. The loopback
  exemption is a convenience for local CLI tools — kernel loopback routing
  alone is **not** a security boundary against in-browser attackers, which
  is why the guard exists
- No TLS (terminate TLS at a reverse proxy for remote access)

This is safe for single-user workstations. For shared or remote access,
follow the hardening steps below.

## Reporting Vulnerabilities

If you discover a security vulnerability in BASTION, please report it
responsibly:

1. **Do NOT open a public issue.**
2. Email **cw.claustrum@gmail.com** with a description of the
   vulnerability, steps to reproduce, and any relevant logs or config.
3. Alternatively, use GitHub's
   [private security advisory](https://github.com/cypwin/bastion/security/advisories/new)
   feature to report the issue confidentially.

You should receive an acknowledgement within 72 hours. We will work with you to
understand the issue and coordinate a fix before any public disclosure.

## Hardening Checklist

### 1. Enable Authentication

BASTION's canonical credential is an on-disk bearer token (ADR-006).
Issue one:

```bash
bastion init            # writes ~/.config/bastion/token, mode 0600
bastion init --rotate   # replace an existing token
```

The token is `bst_`-prefixed, 256-bit random, and compared in constant
time. It is read **only** from that file — never from environment
variables or command-line arguments. On read, the broker refuses to start
if the file mode is looser than 0600 or the owner is not the invoking
user.

Enable auth in `broker.yaml`:

```yaml
auth:
  enabled: true
  # require_auth_loopback: true  # shared hosts: drop the loopback exemption
  # api_keys:                    # optional static keys, still supported
  #   - "your-secret-key-1"
  # lockout:
  #   enabled: true              # per-IP 30s lockout after 5 consecutive 401s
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

Non-loopback binds refuse to start while `auth.enabled: false`; the fatal
error message includes the exact remediation. Repeated auth failures from
one IP trip a 30-second lockout (tunable via `auth.lockout`).

### 2. Restrict Network Access

#### Bind to localhost only (the default)

Loopback-only is already the shipped default:

```yaml
server:
  host: "127.0.0.1"    # only accessible from this machine
```

To expose the broker on a LAN, set `host: "0.0.0.0"` (or a specific
address) **and** enable auth — the broker refuses to start otherwise.

#### DNS-rebinding guard

The broker rejects requests whose `Host` header — or, on `/broker/*` and
`/a2a/*`, whose `Origin` — is not an allowed name. Loopback names, the
bind host, and the `public_url` host are always allowed; add others
explicitly:

```yaml
server:
  trusted_hosts:
    - "bastion.lan"
```

This closes the class of attack where a malicious web page rebinds its
hostname to 127.0.0.1 and drives the auth-exempt loopback surface from
the victim's browser (the gap behind Ollama's CVE-2024-28224).

#### nftables port lockdown

Restrict Ollama's backend port (11435) so only BASTION can reach it.
This prevents local users from bypassing the broker.

```bash
# Create the bastion group
sudo groupadd bastion

# Add your user to the group
sudo usermod -aG bastion $USER

# Add nftables rules
sudo nft add table inet bastion_guard
sudo nft add chain inet bastion_guard output '{ type filter hook output priority 0; policy accept; }'
sudo nft add rule inet bastion_guard output tcp dport 11435 skgid != bastion reject
```

Run BASTION under the bastion group:

```bash
sg bastion -c "bastion"
```

Or configure in the systemd service:

```ini
[Service]
Group=bastion
```

### 3. Add TLS via Reverse Proxy

BASTION does not terminate TLS directly. Use a reverse proxy for HTTPS.

#### Caddy (recommended -- automatic HTTPS)

```
bastion.local {
    reverse_proxy localhost:11434
}
```

#### nginx

```nginx
server {
    listen 443 ssl;
    server_name bastion.local;

    ssl_certificate /etc/ssl/certs/bastion.crt;
    ssl_certificate_key /etc/ssl/private/bastion.key;

    location / {
        proxy_pass http://127.0.0.1:11434;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_buffering off;          # important for streaming
        proxy_read_timeout 300s;      # match inference timeout
    }
}
```

### 4. Enable Rate Limiting

Prevent abuse from any single IP:

```yaml
rate_limit:
  enabled: true
  requests_per_minute: 60
  burst: 10
```

Adjust `requests_per_minute` based on your expected traffic. The `burst`
parameter allows short spikes above the sustained rate.

### 5. Systemd Security Hardening

No sudoers grant is needed anywhere: broker restarts go through the
auth-gated, audited `POST /broker/control/restart` endpoint (the broker
drains gracefully and re-execs itself), and the user-mode unit
(`systemd/bastion-user.service.example`) runs entirely without root —
see `systemd/README.md`.

The example service file includes security directives:

```ini
[Service]
# Run as your user (not a dedicated bastion user)
User=<RUN_USER>
Group=bastion

# Filesystem protection
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=<BASTION_DIR>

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

Audit logs are written to `~/.local/share/bastion/bastion-audit.jsonl`.

Protect log files:

```bash
chmod 600 ~/.local/share/bastion/bastion-audit.jsonl
```

Configure audit tier in `broker.yaml`:

```yaml
audit:
  tier: 2          # 1=minimal, 2=hashes (default), 3=full content
  content_hashing: true
```

- **Tier 1**: Timestamps, request ID, model, operation, token counts, latency
- **Tier 2**: Tier 1 + SHA-256 content hashes of prompt/response
- **Tier 3**: Tier 2 + full prompt/response text (debugging only -- do not use in production with sensitive data)

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 0.5.x   | :white_check_mark: |
| 0.4.x   | :white_check_mark: |
| < 0.4   | :x:                |
