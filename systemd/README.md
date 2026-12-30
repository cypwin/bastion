# Systemd Service Files

This directory contains `.example` templates for running BASTION as a systemd service.

Two ways to run the broker:

- **User service** (`bastion-user.service.example`) — recommended for
  single-operator workstations (ADR-006). Runs under your user account; no
  root, no sudoers grant. Manual restarts are `systemctl --user restart
  bastion`, and the dashboard's restart key uses the auth-gated
  `POST /broker/control/restart` endpoint.
- **System service** (`bastion.service.example`) — for shared hosts or
  boot-time starts independent of any user session.

## Setup — user service (recommended)

Run these commands from this folder. First move Ollama from port 11434 to 11435. BASTION
takes over port 11434, and it can't start while Ollama still has it:

```bash
sudo mkdir -p /etc/systemd/system/ollama.service.d/
sudo cp ollama-port-override.conf.example /etc/systemd/system/ollama.service.d/zz-bastion-port.conf
sudo systemctl daemon-reload
sudo systemctl restart ollama
```

Then set up BASTION:

```bash
# writes ~/.config/bastion/broker.yaml, if you have none yet
bastion --init-config

mkdir -p ~/.config/systemd/user
cp bastion-user.service.example ~/.config/systemd/user/bastion.service
# Edit ~/.config/systemd/user/bastion.service — replace all <PLACEHOLDERS>

systemctl --user daemon-reload
systemctl --user enable --now bastion

# Keep the broker running when you are not logged in:
loginctl enable-linger $USER
```

Moving Ollama and the (optional) GPU power cap below are system-level, so they
need sudo — they are one-time setup, not runtime grants.

Don't combine the user service with the
[firewall rule for port 11435](../docs/security.md#nftables-port-lockdown). The rule lets
in only programs that run under the group `bastion`, and a user service can't. Use the
system service for that.

## Setup — system service

1. **Copy and customize** each `.example` file, replacing placeholders with your actual values:

   | Placeholder           | Description                              | Example                                    |
   |-----------------------|------------------------------------------|--------------------------------------------|
   | `<RUN_USER>`          | Linux user the bastion.service unit runs as | `john`                                  |
   | `<BASTION_DIR>`       | Absolute path to BASTION project root    | `/home/john/bastion`                       |
   | `<PYTHON_PATH>`       | Absolute path to Python binary           | `/home/john/miniconda3/envs/ml/bin/python` |
   | `<POWER_LIMIT_WATTS>` | GPU power cap in watts                   | `425`                                      |

2. **Install the files:**

   ```bash
   # BASTION service
   sudo cp bastion.service.example /etc/systemd/system/bastion.service
   # Edit /etc/systemd/system/bastion.service — replace all <PLACEHOLDERS>

   # Ollama port override (moves Ollama to 11435, and leaves your own override.conf alone)
   sudo mkdir -p /etc/systemd/system/ollama.service.d/
   sudo cp ollama-port-override.conf.example /etc/systemd/system/ollama.service.d/zz-bastion-port.conf

   # GPU power cap (optional, recommended for high-TDP GPUs)
   sudo cp nvidia-powercap.service.example /etc/systemd/system/nvidia-powercap.service
   # Edit — set the power limit of your GPU
   ```

3. **Write a config**, as `<RUN_USER>`:

   ```bash
   # writes ~/.config/bastion/broker.yaml, if you have none yet
   bastion --init-config
   ```

4. **Reload and start:**

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl restart ollama
   sudo systemctl enable --now bastion
   ```

The system service can read your home folder but not write to it. It keeps the audit log,
the VRAM journal and the database in `/var/lib/bastion`.

## When it does not start

Both units look for the config in `<BASTION_DIR>/config/broker.yaml` first, then in the
[other places](../docs/configuration.md#config-file-location), and start on the defaults
when there is none. The log says why a start failed: `journalctl --user -u bastion` or
`journalctl -u bastion`.

systemd waits three seconds and tries again, but not for ever:

- **User service:** it stops trying after 20 failed starts within 5 minutes. If every start
  fails at once, that is a little over a minute. A user service can't wait for the network,
  so this leaves some time for an address that is not there yet right after a boot.
- **System service:** it stops trying after 5 failed starts within 1 minute.

Once the cause is fixed, start it again. Without `reset-failed`, systemd refuses a start by
hand too, until those minutes are over:

```bash
# user service
systemctl --user reset-failed bastion
systemctl --user start bastion

# system service
sudo systemctl reset-failed bastion
sudo systemctl start bastion
```

## Restarting the broker

No sudoers entry is needed for restarts (the former `bastion-sudoers.example`
is retired). Options:

- Dashboard: press `[s]` — POSTs the auth-gated `/broker/control/restart`;
  the broker drains gracefully and re-execs itself. It asks for the management
  token when the management gate is on.
- API: `curl -X POST http://127.0.0.1:11434/broker/control/restart`
  (add `Authorization: Bearer <token>` on non-loopback binds, and the
  `X-Bastion-Management-Token` header when the management gate is on).
- systemd: `systemctl --user restart bastion` (user service) or
  `sudo systemctl restart bastion` (system service).

## Files

| File                                | Purpose                                             |
|-------------------------------------|-----------------------------------------------------|
| `bastion-user.service.example`      | User-mode BASTION unit (no root, recommended)       |
| `bastion.service.example`           | System-wide BASTION service unit                    |
| `ollama-port-override.conf.example` | Moves Ollama to port 11435 so BASTION owns 11434   |
| `nvidia-powercap.service.example`   | Limits how much power the card may draw, from boot  |
