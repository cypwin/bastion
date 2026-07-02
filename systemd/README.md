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

```bash
mkdir -p ~/.config/systemd/user
cp bastion-user.service.example ~/.config/systemd/user/bastion.service
# Edit ~/.config/systemd/user/bastion.service — replace all <PLACEHOLDERS>

systemctl --user daemon-reload
systemctl --user enable --now bastion

# Keep the broker running when you are not logged in:
loginctl enable-linger $USER
```

The Ollama port override and (optional) GPU power cap below are system-level
and still require sudo to install — they are one-time setup, not runtime
grants.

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

   # Ollama port override (moves Ollama to 11435)
   sudo mkdir -p /etc/systemd/system/ollama.service.d/
   sudo cp ollama-port-override.conf.example /etc/systemd/system/ollama.service.d/override.conf

   # GPU power cap (optional, recommended for high-TDP GPUs)
   sudo cp nvidia-powercap.service.example /etc/systemd/system/nvidia-powercap.service
   # Edit — set your GPU's power limit
   ```

3. **Reload and start:**

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl restart ollama
   sudo systemctl enable --now bastion
   ```

## Restarting the broker

No sudoers entry is needed for restarts (the former `bastion-sudoers.example`
is retired). Options:

- Dashboard: press `[s]` — POSTs the auth-gated `/broker/control/restart`;
  the broker drains gracefully and re-execs itself.
- API: `curl -X POST http://127.0.0.1:11434/broker/control/restart`
  (add `Authorization: Bearer <token>` on non-loopback binds).
- systemd: `systemctl --user restart bastion` (user service) or
  `sudo systemctl restart bastion` (system service).

## Files

| File                                | Purpose                                             |
|-------------------------------------|-----------------------------------------------------|
| `bastion-user.service.example`      | User-mode BASTION unit (no root, recommended)       |
| `bastion.service.example`           | System-wide BASTION service unit                    |
| `ollama-port-override.conf.example` | Moves Ollama to port 11435 so BASTION owns 11434   |
| `nvidia-powercap.service.example`   | Sets GPU power limit on boot (crash prevention)     |
