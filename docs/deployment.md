# Deployment Guide

This guide covers installing and running BASTION in production. Three deployment
methods are supported, from simplest to most isolated:

| Method | Best for | GPU required on host? |
|--------|----------|----------------------|
| [Desktop launcher](#desktop-launcher) | Single-user workstations | Yes |
| [Systemd services](#systemd-services) | Headless servers, always-on | Yes |
| [Docker Compose](#docker-compose) | Isolation, reproducibility | Yes (via NVIDIA Container Toolkit) |

In all three, BASTION takes port 11434, Ollama's usual one, and passes requests on
to Ollama. With the first two, Ollama moves to port 11435, and programs on the same
machine need no changes. With Docker, Ollama has no port on the host, and every
program needs a key.

---

## Prerequisites

### NVIDIA GPU and Drivers

BASTION requires an NVIDIA GPU with working drivers. Verify with:

```bash
nvidia-smi
```

If this fails after a reboot, the GPU device nodes (`/dev/nvidia*`) are missing.
Fix immediately:

```bash
sudo nvidia-modprobe && sudo nvidia-modprobe -u
```

To make this permanent (recommended):

```bash
sudo systemctl enable --now nvidia-persistenced
```

> **Why this happens:** The NVIDIA kernel modules load at boot, but device nodes
> require `nvidia-persistenced` or `nvidia-modprobe` to create them. Without
> either, `nvidia-smi` fails, Ollama runs in CPU-only mode, and BASTION's GPU
> monitoring returns nulls.

### Ollama

Install Ollama from [ollama.com](https://ollama.com/download). After
installation, Ollama's systemd service listens on port 11434 by default. BASTION
needs Ollama on port **11435** so it can own the standard port.

### Python

Python 3.11+ is required. The desktop launcher and the service files come with the
repository, so both need a checkout. The commands on this page run from there. Current
Ubuntu and Debian refuse `pip install` outside a virtual environment, so make one. That needs
the package `python3-venv` there:

```bash
git clone https://github.com/cypwin/bastion.git
cd bastion
python3 -m venv "$HOME/bastion-env"
source "$HOME/bastion-env/bin/activate"
pip install -e ".[dashboard,persistence]"
```

In every new terminal, run the `source` line again before you use `bastion`.

**For the desktop launcher, use a conda environment instead.** Started from the app menu,
it finds no other kind. In place of the `venv` and `source` lines, run
`conda create -n bastion python=3.12` and `conda activate bastion`.

`dashboard` is for the launcher, `persistence` for keeping the audit log and tasks in
SQLite. Without the launcher and the service files, BASTION is also on PyPI:
`pip install "bastion-broker[dashboard,persistence]"`.

---

## Desktop Launcher

The simplest method. A `.desktop` file launches a terminal with the TUI
dashboard, automatically starting Ollama and BASTION if needed.

### Setup

1. **Move Ollama to port 11435:**

   After this, nothing answers on port 11434 while BASTION is not running. Your own
   settings in `override.conf` stay as they are.
   [Going Back](getting-started.md#going-back) undoes the move.

   ```bash
   sudo mkdir -p /etc/systemd/system/ollama.service.d/
   sudo cp systemd/ollama-port-override.conf.example \
           /etc/systemd/system/ollama.service.d/zz-bastion-port.conf
   sudo systemctl daemon-reload
   sudo systemctl restart ollama
   ```

2. **Only if you want the [firewall rule](#port-lockdown-with-nftables):** create the
   group it is for, and join it. Without the rule, skip this step.

   ```bash
   getent group bastion || sudo groupadd --system bastion
   sudo usermod -aG bastion $USER
   ```

3. **Ensure GPU persistence across reboots:**

   ```bash
   sudo systemctl enable --now nvidia-persistenced
   ```

4. **Install the desktop app:**

   From a repo checkout, with your BASTION conda env **activated** (so the right
   interpreter is baked into the launcher), run the installer:

   ```bash
   conda activate <your-env>     # the env where BASTION + its deps are installed
   scripts/install-desktop.sh                 # app menu entry + login autostart
   # or: scripts/install-desktop.sh --no-autostart   # app menu entry only
   ```

   This writes `~/.local/share/applications/bastion-dashboard.desktop` (and an
   autostart entry unless `--no-autostart`). Search "BASTION" in your app menu,
   then right-click → Pin. Remove with `scripts/install-desktop.sh uninstall`.

   > **Why activate first:** GUI `.desktop` launches do **not** load your shell's
   > `~/.bashrc`, so conda is never initialised and `python` may not be on PATH.
   > The installer bakes the active env into the launcher as
   > `env BASTION_CONDA_ENV=<env>`. If you install without an env active, the
   > launcher falls back to auto-detecting a conda env that has the dashboard
   > dependencies. You can also force one by exporting `BASTION_CONDA_ENV=<env>`
   > before launching, or by editing the `Exec=` line of the `.desktop` file.

   Or skip the desktop entry and launch the dashboard directly:

   ```bash
   bash scripts/launch_dashboard.sh
   ```

5. **(Optional) Passwordless sudo** for fully hands-off launches after reboot:

   ```bash
   echo "$USER ALL=(ALL) NOPASSWD: /usr/bin/nvidia-modprobe, \
   /usr/bin/systemctl start ollama, \
   /usr/bin/systemctl stop ollama, \
   /usr/bin/systemctl restart ollama" \
     | sudo tee /etc/sudoers.d/bastion-launcher
   sudo chmod 0440 /etc/sudoers.d/bastion-launcher
   ```

### What the launcher does

1. Resolves a Python interpreter: activates `BASTION_CONDA_ENV` if set, otherwise
   auto-detects a conda env that can import the dashboard deps (`textual`,
   `httpx`, `psutil`). If none is found it prints an actionable error and **keeps
   the terminal window open** so the message is readable.
2. Creates GPU device nodes if missing (`nvidia-modprobe`)
3. Detects Ollama: starts/restarts via systemd, or falls back to manual launch
4. Starts BASTION, unless it is already running. If you are a member of the `bastion`
   group, BASTION runs under that group, which the firewall rule asks for
5. Launches the Textual TUI dashboard
6. On exit: stops BASTION if it was the launcher that started it (Ollama keeps running)

### Troubleshooting the launcher

| Symptom | Cause | Fix |
|---------|-------|-----|
| "Dashboard already running" but nothing visible | Stale lock file from a crash | `rm ${XDG_RUNTIME_DIR}/bastion-dashboard.lock` |
| Terminal opens then closes immediately | No Python/deps in the GUI launch env (conda not initialised) | The launcher now stays open and prints the cause. Install BASTION's deps in a conda env and re-run `scripts/install-desktop.sh` from that activated env, or set `BASTION_CONDA_ENV=<env>`. Debug: `bash -x scripts/launch_dashboard.sh 2>&1` |
| Ollama shows "unhealthy" in dashboard | BASTION can't reach Ollama on 11435 | Check that Ollama is on 11435: `curl -sf http://127.0.0.1:11435/api/tags`. With the firewall rule (see below), ask as the group: `sg bastion -c "curl -sf http://127.0.0.1:11435/api/tags"` |
| GPU panels show null values | `nvidia-smi` not working | Run `nvidia-smi` — if it fails, `sudo nvidia-modprobe && sudo nvidia-modprobe -u` |
| Duplicate Ollama instances fighting for port | Clicked launcher multiple times before it finished | `pkill -f "ollama serve"` then wait and relaunch |

### GPU fan control (optional)

The dashboard's `[f]` key and its auto-fan curve set GPU fan speeds, which needs
root. Current NVIDIA drivers set fans through NVML, which refuses everyone but
root, and the older no-root route (the X server's `Coolbits` option) no longer
helps. So the dashboard runs a root-owned copy of the fan wrapper through
`sudo -n`, and one installer sets that up:

```bash
sudo scripts/install-fan-helper.sh             # from a repo checkout
scripts/install-fan-helper.sh --dry-run        # see the sudoers rule first
```

It installs `/usr/local/libexec/bastion/gpu_fan_control_wrapper.py` (owned by
root) and `/etc/sudoers.d/bastion-fan`, a rule allowing that one script with
its fixed speeds and nothing else. The copy does not follow the repo, so re-run
the installer after pulling a change to the wrapper — that change then runs as
root, so read its diff first. The dashboard still needs
an X11 session, because the wrapper drives `nvidia-settings`.

Do not give your own user passwordless sudo on the repo's wrapper or a conda
`python`. You can edit both, so a rule like that hands root to anything running
as you. If an older setup did this, the installer lists those rules; check
again any time with `sudo scripts/install-fan-helper.sh --scan-legacy`.

**The fan curve starts by itself once the helper is installed.** While a dashboard is
open, a hot CPU makes the card's fan help to move air out of the case. It runs at 30 %
from 60 °C on the CPU, 50 % from 70 °C, 90 % from 80 °C and 100 % above 85 °C, and the
card's own temperature asks for the same steps. `bastion-dashboard --no-auto-fan` starts
without the curve, and `[f]` switches it off and on. Without the helper the dashboard
never touches the fan.

A fixed speed takes the fan away from the card's own control. So the card gets it back:

- when the broker or a temperature is missing, or none has come for 20 seconds;
- when the card has become hotter, and may want a faster fan than the fixed speed;
- when a new speed could not be set;
- when the CPU has cooled down, and when you quit. A dashboard that is killed with
  `kill -9` can't do that. Start it again and pick Auto in `[f]`.

After that the card runs its fan for at least half a minute, and the dashboard looks at what
it chooses. A fan needs time to follow the heat, so its speed counts once it has not become
faster for ten seconds. The dashboard takes the fan only to run it faster than that.

When work comes in turns, with pauses between them, the card is never hot for long enough to
show its choice. Then the dashboard goes by the fastest fan it saw in the last turns. The
curve watches for ten minutes before it does that. A speed you picked does not wait so long.
The fastest fan seen can be slower than the one the card would choose for steady work. So
the card gets its fan back when it becomes hotter than in the last ten minutes, and when it
stays hot for a minute and a half.

The curve also gives the fan back once before it takes it for the first time. A killed
dashboard, or another tool, may have left it at a fixed speed, and that would hide what the
card chooses.

If the fan can't be given back, an alert says so for as long as that lasts, and the
dashboard tries again every 5 to 20 seconds. It does that with the curve switched off, too.

A speed picked in `[f]` is the least the curve asks for, by the same rules. So the card can
get its fan back for half a minute right after your first pick, and again when it becomes
hotter than before. A pick between what the card chooses in a pause and what it chooses at
work can be held in the pauses only. If you switch the curve off yourself, a picked speed is
your own order: it stays, however hot the card gets, until you pick Auto or quit.

The curve switches itself off, and says so, where its temperature may not be this card's:
on a machine with several NVIDIA cards, whose fans the helper sets all at once, and with a
broker on another machine or in a container. It does the same for a card that does not
report its fan speed, and with `--interval` above 10 seconds. The card gets its fan back
then, and a speed you had picked no longer counts.

| Message in the dashboard | Cause | Fix |
|---|---|---|
| "fan writes need root: install the fan helper…" | The helper's sudoers rule is missing | `sudo scripts/install-fan-helper.sh` |
| "The GPU fan may still be held at …%" | The fan could not be given back to the card. The message ends with the reason | Remove the cause. The dashboard keeps trying. If you have quit it, start it again and pick Auto in `[f]` |
| "The card runs its fan itself again: the broker does not say how many cards there are…" | The dashboard is newer than the running broker | Restart the broker |
| "fan writes need root with this NVIDIA driver…" | Launched with `BASTION_FAN_CONTROL=direct` on a driver that sets fans through NVML | Install the helper, then re-create the launcher without that variable |

`BASTION_FAN_CONTROL=direct` runs the wrapper as you, without sudo. It is kept
for older drivers whose `nvidia-settings` still sets fans through the X server
with `Coolbits` enabled.

---

## Systemd Services

For headless servers or always-on operation. BASTION runs as a systemd service
with watchdog integration, automatic restart, and journal logging.

### Setup

1. **Move Ollama to port 11435** (same as desktop launcher step 1 above).

2. **Write a config**, as the user the service will run as:

   ```bash
   bastion --init-config
   ```

   It goes to `~/.config/bastion/broker.yaml`, and the service finds it there. A
   `config/broker.yaml` in the checkout or an `/etc/bastion/broker.yaml` comes first.

3. **Install the BASTION service:**

   ```bash
   sudo cp systemd/bastion.service.example /etc/systemd/system/bastion.service
   ```

   Edit `/etc/systemd/system/bastion.service` and replace all placeholders:

   | Placeholder | What to put there | Example |
   |-------------|-------------------|---------|
   | `<RUN_USER>` | your login name | `john` |
   | `<BASTION_DIR>` | the checkout | `/home/john/bastion` |
   | `<PYTHON_PATH>` | the Python that has BASTION installed | `/home/john/bastion-env/bin/python` |

4. **Enable GPU persistence:**

   ```bash
   sudo systemctl enable --now nvidia-persistenced
   ```

5. **Start everything:**

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl restart ollama
   sudo systemctl enable --now bastion
   ```

6. **Verify:**

   ```bash
   systemctl status ollama bastion --no-pager
   curl -s http://localhost:11434/broker/status | python3 -m json.tool
   ```

### Logs

```bash
journalctl -u bastion -f          # Live BASTION logs
journalctl -u ollama -f           # Live Ollama logs
journalctl -u bastion --since "1h ago"  # Last hour
```

After 5 failed starts within 1 minute, systemd stops trying. The log says why the start
failed. Once that is fixed, start the service again. Without `reset-failed`, systemd
refuses a start by hand too, until the minute is over:

```bash
sudo systemctl reset-failed bastion
sudo systemctl start bastion
```

### Where the service keeps its records

The service can read your home folder but not write to it. So the audit log, the VRAM
journal and the database are in `/var/lib/bastion`, and only the user the service runs as
can open that folder. If you ran BASTION by hand before, its older records are still in
`~/.local/share/bastion`.

---

## Docker Compose

BASTION and Ollama run in separate containers. Both reach the GPU through the
NVIDIA Container Toolkit.

There are two compose files. The stack is the same; BASTION comes from a different place:

| File | Where BASTION comes from | Use it when |
|------|--------------------------|-------------|
| `docker-compose.yml` | built from the checkout | you cloned the repository |
| `examples/docker-compose/docker-compose.yml` | `ghcr.io/cypwin/bastion` | you want one file and no checkout |

### Prerequisites

- **Official Docker** (not snap). The snap Docker package cannot access NVIDIA
  GPU libraries due to confinement. If you have snap Docker:

  ```bash
  sudo snap remove docker
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker $USER
  # Log out and back in
  ```

- **NVIDIA Container Toolkit:**

  ```bash
  # Follow: https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html
  # Then verify:
  nvidia-container-cli info
  ```

  If `nvidia-container-cli` fails with "driver not loaded", ensure GPU device
  nodes exist (`sudo nvidia-modprobe && sudo nvidia-modprobe -u`) and restart
  Docker (`sudo systemctl restart docker`).

- **GPU persistence:**

  ```bash
  sudo systemctl enable --now nvidia-persistenced
  ```

### Start

In the folder with `docker-compose.yml`, make a key once, then start:

```bash
(umask 077; echo "BASTION_API_KEYS=$(openssl rand -hex 32)" >> .env)
docker compose up --build -d
```

The key is not optional. In its container BASTION listens on every address, or
nothing outside could reach it, and it refuses to start like that without a key.
Compose checks first: without `BASTION_API_KEYS` it starts nothing and says what to
set. Keep the key in `.env`. Compose reads that file for every command, and `logs`
or `down` stop without it too.

Port 11434 is then open on every address of the machine. BASTION has no TLS, so the
key crosses the network in the clear. On a network you don't trust, change the
published port to `"127.0.0.1:11434:11434"` and put a
[reverse proxy](security.md#3-add-tls-via-reverse-proxy) in front.

### Verify

```bash
docker compose ps                                          # both healthy?
docker compose exec bastion python -m bastion --validate   # GPU and Ollama seen?

key=$(sed -n 's/^BASTION_API_KEYS=//p' .env | tail -n 1)
curl -s -H "Authorization: Bearer $key" http://localhost:11434/api/tags        # models
curl -s -H "Authorization: Bearer $key" http://localhost:11434/broker/status   # BASTION
```

Fetch models in Ollama's own container:
`docker compose exec ollama ollama pull llama3.1:8b`.

### Configuration

The image holds a small config, `config/broker.docker.yaml` in the repository. It
listens on every address of the container and turns the key on; the rest is at its
default. The compose files set these variables:

| Variable | Purpose | Set to |
|----------|---------|--------|
| `BASTION_API_KEYS` | The keys BASTION accepts, separated by commas | your own; there is no default |
| `BASTION_AUTH_ENABLED` | Ask for a key | `true` |
| `BASTION_OLLAMA_HOST` | Ollama's name on the Docker network | `ollama` |
| `BASTION_OLLAMA_PORT` | Ollama's port there | `11434` |
| `BASTION_PERSISTENCE_ENABLED` | Keep the audit log and tasks in SQLite | `true` |

[Environment variables](configuration.md#environment-variable-overrides) win over the
file. To change what they don't cover, such as `models:`, start from the file in the
image:

```bash
docker compose cp bastion:/etc/bastion/broker.yaml my-broker.yaml
```

Edit it, uncomment its line under `volumes:` in `docker-compose.yml`, and run
`docker compose up -d` again. After a later edit, run `docker compose restart bastion`:
`up -d` does not notice that the file changed. Leave `server.host` at `"0.0.0.0"`. With
`127.0.0.1` there, BASTION answers a container that calls it `bastion` with a 400,
because it does not know that name.

`docker compose exec bastion python -m bastion --detect-models` prints a `models:`
section for the models you have fetched.

### Docker troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `nvidia-container-cli: initialization error: load library failed` | NVIDIA driver not loaded or snap Docker | Ensure `nvidia-smi` works on host, use official Docker (not snap), restart Docker after fixing GPU |
| `required variable BASTION_API_KEYS is missing a value` | No key, or `.env` is in another folder | Make one as under [Start](#start), beside `docker-compose.yml` |
| `Missing Authorization header` (401) | A request without the key | Send `Authorization: Bearer <key>`, also from the same machine |
| `Invalid API key` (401), then `Too many failed authentication attempts` (429), also with the right key | Some program sends a wrong key, often a placeholder like `ollama`. After five in a row BASTION refuses the caller's address for 30 seconds. To the container, the programs on this machine usually all have the same address | Give that program the real key, then wait 30 seconds. `auth.lockout` sets both numbers |
| `address already in use` on port 11434 | Ollama or BASTION already runs on the host | [Turn it off](#docker-port-conflict-with-host-ollama) before `docker compose up` |
| BASTION `PermissionError` on audit log | Volume mounted as root, BASTION runs as non-root | Rebuild image: `docker compose up --build` (Dockerfile creates the data dir with correct ownership) |
| Ollama container "unhealthy" | An older compose file asks with curl, which the image lacks | Take the current `docker-compose.yml`, which asks with `ollama list` |
| Containers die after host reboot | GPU device nodes missing | `sudo systemctl enable --now nvidia-persistenced` |
| `The config file can't be read: [Errno 13] Permission denied`, again and again | Your config is private, and BASTION runs as another user in its container | [Let the container read it](#a-private-config-in-the-container) |

### A private config in the container

`bastion --init-config` writes a file that only your own account can read. In its
container BASTION runs as user number 999, so it can't read that file and stops. Do
one of these before you mount it:

- **No keys in the file.** Put them in `BASTION_API_KEYS`, and let everyone read the
  rest: `chmod 644 my-broker.yaml`.
- **Keys in the file.** Give it to the container's user: `sudo chown 999 my-broker.yaml`.
  From then on you need `sudo` to edit it. Take this way if you use `a2a.tokens`, which
  have no variable. If an account on your machine has the number 999 too, it can read
  the file.

### Volumes

| Volume | Contents | Safe to delete? |
|--------|----------|----------------|
| `ollama_data` | Downloaded models (~5-30 GB each) | Yes, but models must be re-pulled |
| `bastion_data` | Audit logs, SQLite DB | Yes, but history is lost |

```bash
docker compose down          # Stop containers, keep volumes
docker compose down -v       # Stop and DELETE volumes (data loss!)
```

---

## Security

### Port Lockdown with nftables

By default, any process on the host can bypass BASTION and talk to Ollama
directly on port 11435. A firewall rule can close that port to every program that does
not run under the group `bastion`. The [Security Guide](security.md#nftables-port-lockdown)
has the commands.

> **Impact:** With the rule, `curl http://127.0.0.1:11435/...` from your terminal
> gets "Connection refused" unless you run it as `sg bastion -c "curl ..."`. BASTION
> itself has to run under that group too. The launcher sees to it if you are a member.
> In the system service, turn on `Group=bastion`. The user service can't do it, so don't
> combine it with the rule.

This is optional but recommended for multi-user systems where you want to
ensure all inference goes through BASTION's queue, rate limiter, and audit log.

### Authentication

To ask for a key, turn authentication on in `broker.yaml` and run `bastion init`,
which writes one:

```yaml
auth:
  enabled: true
```

Any account that can read this file can use the key, so keep it private:
`chmod 600 broker.yaml`, owned by the account BASTION runs as.
`bastion --init-config` creates it that way. In Docker that account is
[the container's own user](#a-private-config-in-the-container).

Without a config file, set `BASTION_AUTH_ENABLED` to `true` and `BASTION_API_KEYS` to
keys of your own, separated by commas.

The key covers model requests (`/api/*`, `/v1/*`) and `/broker/*` alike. Programs on
BASTION's own machine get in without it, unless `auth.require_auth_loopback` is on. A
container counts as a machine of its own, so programs on its host need the key. The
[Security Guide](security.md) has the details.

---

## Post-Install Verification

After any deployment method, verify the full stack. With Docker, skip step 2 and add
`-H "Authorization: Bearer $key"` to the requests in steps 3 to 5, as under
[Verify](#verify):

```bash
# 1. GPU is accessible
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader

# 2. Ollama is on 11435
# (use sg bastion if nftables is enabled)
curl -sf http://127.0.0.1:11435/api/tags | python3 -m json.tool

# 3. BASTION proxies correctly on 11434
curl -sf http://localhost:11434/api/tags | python3 -m json.tool

# 4. Admin API works
curl -sf http://localhost:11434/broker/status | python3 -m json.tool

# 5. Watchdog sees everything healthy
curl -sf http://localhost:11434/broker/watchdog | python3 -m json.tool
# Expected: ollama_state: "healthy", gpu_state: "responsive"
```

---

## Common Issues

### nvidia-smi fails after reboot

**Symptom:** `nvidia-smi` returns "couldn't communicate with the NVIDIA driver".
GPU panels in dashboard show null. Ollama runs in CPU-only mode.

**Cause:** NVIDIA kernel modules are loaded but `/dev/nvidia*` device nodes
don't exist. This happens when `nvidia-persistenced` isn't enabled.

**Fix:**
```bash
sudo nvidia-modprobe && sudo nvidia-modprobe -u   # Immediate fix
sudo systemctl enable --now nvidia-persistenced    # Permanent fix
```

### BASTION shows "draining" state and Ollama "unhealthy"

**Symptom:** Dashboard shows Ollama as unhealthy, BASTION state is "draining",
circuit breaker is open.

**Cause:** BASTION cannot reach Ollama on port 11435. Common reasons:
- Ollama isn't running
- Ollama is on the wrong port (11434 instead of 11435)
- nftables blocks the connection (BASTION not running as `bastion` group)

**Diagnosis:**
```bash
# Is Ollama running?
pgrep -a ollama

# What port?
ss -tlnp | grep -E '11434|11435'

# With the firewall rule: can the bastion group reach it?
sg bastion -c "curl -sf http://127.0.0.1:11435/api/tags" | head -1

# With the firewall rule: which group does BASTION run under?
ps -o pid,group,cmd -p "$(pgrep -d, -f 'python[0-9.]* (-m |[^ ]*/)bastion( |$)')"
```

**Fix:** Restart Ollama on the correct port, then BASTION:
```bash
sudo systemctl restart ollama
sudo systemctl restart bastion      # if it runs as a service
```
If you started BASTION by hand, press Ctrl+C in its terminal and run `bastion` again, or
`sg bastion -c "bastion"` with the firewall rule.

### Snap Docker + NVIDIA GPU doesn't work

**Symptom:** `docker compose up` fails with `nvidia-container-cli: initialization
error: load library failed: libnvidia-ml.so.1`.

**Cause:** Snap's confinement sandbox prevents the NVIDIA Container Toolkit from
accessing host GPU libraries. This is a known incompatibility.

**Fix:** Switch to official Docker:
```bash
sudo snap remove docker
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
# Log out and back in
```

### Docker port conflict with host Ollama

**Symptom:** `docker compose up` fails with "address already in use" on port
11434.

**Cause:** Ollama or BASTION runs on the host and holds the port that the BASTION
container is to be published on.

**Fix:** Turn off the one you have before using Docker. After `stop` alone, the service
comes back with the next reboot and competes with the containers for the port and the
card:
```bash
sudo systemctl disable --now ollama
sudo systemctl disable --now bastion      # only if BASTION is a system service
systemctl --user disable --now bastion    # only if it is a service of your account
docker compose up -d
```

`enable` in place of `disable` brings a service back.

Docker and systemd deployments are mutually exclusive — use one or the other,
not both.
