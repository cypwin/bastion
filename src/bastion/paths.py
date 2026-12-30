"""Platform-aware directory resolution for BASTION data and config files.

Resolves paths using XDG conventions on Linux, with environment variable
overrides for containerized deployments:

- ``BASTION_DATA_DIR``   — override data directory (audit logs, VRAM journal)
- ``BASTION_CONFIG_DIR`` — override config directory (broker.yaml)

Default locations (Linux):
  - Data:   ``~/.local/share/bastion/``
  - Config: ``~/.config/bastion/``
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from pathlib import Path


def _from_env(variable: str, default: Callable[[], Path]) -> Path:
    """The folder *variable* names, else the default.

    An empty variable names nothing, so it counts as unset. Taken as a path it
    would mean the folder the command happens to run in.

    The default is worked out only when it is needed: a user without a home
    folder has none, and must not fail for it.
    """
    value = os.environ.get(variable)
    return Path(value) if value else default()


def _xdg_data_home() -> Path:
    """Return XDG_DATA_HOME or its default ``~/.local/share``."""
    return _from_env("XDG_DATA_HOME", lambda: Path.home() / ".local" / "share")


def _xdg_config_home() -> Path:
    """Return XDG_CONFIG_HOME or its default ``~/.config``."""
    return _from_env("XDG_CONFIG_HOME", lambda: Path.home() / ".config")


def data_dir() -> Path:
    """Return the BASTION data directory, creating it if needed.

    Override with ``BASTION_DATA_DIR`` environment variable. A new one is for its
    owner alone: what goes in it can hold prompts and answers.
    """
    d = _from_env("BASTION_DATA_DIR", lambda: _xdg_data_home() / "bastion")
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def open_private(path: str, flags: int) -> int:
    """An ``opener`` for :func:`open` that creates the file for its owner alone."""
    return os.open(path, flags, 0o600)


def config_dir() -> Path:
    """Return the BASTION config directory, creating it if needed.

    Override with ``BASTION_CONFIG_DIR`` environment variable.
    """
    d = _from_env("BASTION_CONFIG_DIR", lambda: _xdg_config_home() / "bastion")
    d.mkdir(parents=True, exist_ok=True)
    return d


def token_path() -> Path:
    """Return the path to the auth token file (ADR-006) without creating anything.

    Resolves the config dir like :func:`config_dir` (``BASTION_CONFIG_DIR`` override,
    else ``${XDG_CONFIG_HOME:-~/.config}/bastion``) but does NOT create it — the
    bearer-auth dependency reads this on every request, so it must be side-effect-free.
    ``bastion init`` creates the parent before writing.
    """
    base = _from_env("BASTION_CONFIG_DIR", lambda: _xdg_config_home() / "bastion")
    return base / "token"


def gpu_profile_path() -> Path:
    """Return the path to the calibrated GPU profile without creating anything.

    Every start looks for this file, also one that may not write to the home
    folder, and most machines have none.
    """
    return token_path().parent / "gpu-profile.yaml"


def audit_log_path() -> str:
    """Return the path to the audit log file.

    Returns ``str`` for direct use by ``logging.handlers.RotatingFileHandler``.
    """
    return str(data_dir() / "bastion-audit.jsonl")


def vram_journal_path() -> Path:
    """Return the path to the VRAM journal."""
    return data_dir() / "bastion-vram-journal.jsonl"


def database_path() -> Path:
    """Return the default path to the SQLite persistence database."""
    return data_dir() / "bastion.db"


def harden_audit_log() -> None:
    """Close the audit log, and our files beside it, to other local users.

    The log holds hashed tokens and, at tier 3, whole prompts; its rotated copies,
    the memory journal and the database lie in the same folder. An older version may
    have left any of them open. A folder that ``BASTION_DATA_DIR`` names can hold
    other programs' files too, so only the default one is closed as a whole.
    Idempotent; no-op for files that do not exist yet.
    """
    folder = data_dir()
    modes = {
        file: 0o600
        for ours in ("bastion-audit.jsonl*", "bastion-vram-journal.jsonl", "bastion.db*")
        for file in folder.glob(ours)
    }
    if "BASTION_DATA_DIR" not in os.environ:
        modes[folder] = 0o700
    for path, mode in modes.items():
        # Best-effort; failure to chmod should not crash the service.
        with contextlib.suppress(OSError):
            os.chmod(path, mode)
