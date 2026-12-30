"""Color helpers, formatters, sparkline, and visualization utilities."""
from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from rich.text import Text

# ---------------------------------------------------------------------------
# Sparkline / history configuration (overridable via CLI --sparkline-width)
# ---------------------------------------------------------------------------

SPARKLINE_WIDTH: int = 20      # Characters shown per sparkline
HISTORY_LEN: int = 120         # Samples kept in history deques (~2 min at 1Hz)

# ---------------------------------------------------------------------------
# Color helpers
# ---------------------------------------------------------------------------

# This close below the heat limit it is worth a warning.
NEAR_HEAT_LIMIT_C = 8


def figure(value: Any) -> float | None:
    """*value* if it is a number. What answers on the port may be no broker at all."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def over(value: Any, limit: Any) -> bool:
    """Whether a figure is above its limit, by the broker's own rule: at the limit is fine."""
    number, most = figure(value), figure(limit)
    return number is not None and most is not None and number > most


def temp_color(temp: float | None, limit: float | None) -> str:
    """The colour of a GPU temperature. *limit* is the broker's; without it, no colour."""
    if temp is None:
        return "dim"
    if limit is None:
        return ""
    if over(temp, limit):
        return "red bold"
    return "yellow" if temp >= limit - NEAR_HEAT_LIMIT_C else "green"


def usage_color(pct: float | None) -> str:
    """The colour of a share in use, for this machine's CPU and RAM."""
    if pct is None:
        return "dim"
    if pct < 75:
        return "green"
    return "yellow" if pct < 90 else "red bold"


def state_color(state: str) -> str:
    """Return a rich color string for scheduler state."""
    if state == "running":
        return "green"
    if state == "draining":
        return "yellow"
    return "red"


def cb_state_color(state: str) -> str:
    """Return a rich color string for circuit breaker state."""
    if state == "closed":
        return "green"
    if state == "half_open":
        return "yellow"
    return "red bold"


def a2a_state_color(state: str) -> str:
    """Return a rich color string for A2A task state."""
    if state in ("completed",):
        return "green"
    if state in ("working", "submitted"):
        return "yellow"
    if state in ("failed", "canceled"):
        return "red"
    return "dim"


def lease_state_color(state: str) -> str:
    """Return a rich color string for lease state."""
    if state == "active":
        return "green"
    if state == "expired":
        return "red"
    return "yellow"


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------

def format_uptime(seconds: float) -> str:
    """Format seconds into a human-readable uptime string."""
    total = int(seconds)
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    if not days:
        parts.append(f"{secs}s")
    return " ".join(parts)


_LONGEST_NAME = 40


def name_list(names: list[str], most: int = 2, last: str = ", ") -> str:
    """The first *most* names and how many more there are. Of a long one its end is shown:
    ``hf.co/…`` names begin alike, and the tag comes last."""
    shown = [one if len(one) <= _LONGEST_NAME else f"…{one[-_LONGEST_NAME:]}" for one in names]
    if len(names) > most:
        return f"{', '.join(shown[:most])} and {len(names) - most} more"
    return last.join(shown)


def format_countdown(seconds: float) -> str:
    """Format a countdown in seconds to a compact string."""
    if seconds <= 0:
        return "now"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{minutes}m{secs}s"


def format_bytes_gb(b: int | None) -> str:
    """Format bytes as GB string."""
    if b is None:
        return "n/a"
    return f"{b / (1024 * 1024 * 1024):.1f}GB"


def format_bytes_mb(b: int | None) -> str:
    """Format bytes as MB string."""
    if b is None:
        return "n/a"
    return f"{b / (1024 * 1024):.0f}MB"


# ---------------------------------------------------------------------------
# Sparkline and VRAM bar
# ---------------------------------------------------------------------------

def sparkline(
    values: list[float], top: float | None, *, bottom: float = 0.0, width: int | None = None,
) -> str:
    """A trend as block characters, on a fixed scale from *bottom* to *top*.

    Drawn between its own smallest and largest value, an idle card that goes from 31 to
    45 W would look like a climb to full power. So the scale ends at the figure's limit,
    and anything above *bottom* shows at least the lowest block. Without a *top* there is
    no scale, and nothing is drawn.
    """
    if not values or top is None or top <= bottom:
        return ""
    shown = values[-(SPARKLINE_WIDTH if width is None else width):]
    return "".join(_block((value - bottom) / (top - bottom)) for value in shown)


def _block(share: float) -> str:
    """The full block is kept for a value at its limit or above it."""
    if share <= 0:
        return " "
    return "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"[min(int(share * 7), 7)]


def local_hms(iso_timestamp: str) -> str:
    """``HH:MM:SS`` in LOCAL time from an ISO-8601 timestamp.

    Every clock on this dashboard reads local; a raw UTC substring sitting
    among them reads as a stale component rather than as a different timezone.

    Falls back to the raw ``HH:MM:SS`` slice when the value will not parse — an
    unconverted label beats a crashed panel, and this is display-only.
    """
    try:
        dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return iso_timestamp[11:19] if len(iso_timestamp) >= 19 else iso_timestamp
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone().strftime("%H:%M:%S")


def vram_bar(
    used_mb: int | None, total_mb: int | None, width: int = 16, color: str = "cyan",
) -> Text:
    """How much of the card is in use. The colour is the caller's: a card that is full of
    the models asked for is a normal day."""
    if used_mb is None or total_mb is None or total_mb == 0:
        return Text("no data", style="dim")
    pct = used_mb / total_mb
    filled = min(width, int(pct * width))
    empty = width - filled
    bar = Text()
    bar.append("\u2588" * filled, style=color)
    bar.append("\u2591" * empty, style="dim")
    bar.append(f" {used_mb / 1024:.1f}/{total_mb / 1024:.0f}GB {pct:.0%}", style=color)
    return bar


# ---------------------------------------------------------------------------
# New v2 helpers
# ---------------------------------------------------------------------------

def core_char(pct: float) -> tuple[str, str]:
    """Return (character, style) for CPU core visualization.

    Thresholds:
        >= 90%  -> '#' / red
        >= 70%  -> '=' / yellow
        >= 30%  -> '-' / green
        < 30%   -> '.' / dim
    """
    if pct >= 90:
        return "#", "red"
    if pct >= 70:
        return "=", "yellow"
    if pct >= 30:
        return "-", "green"
    return ".", "dim"


def get_rate(bytes_val: float) -> str:
    """Convert bytes/sec to human-readable rate string."""
    if bytes_val < 1024:
        return f"{bytes_val:.0f} B/s"
    if bytes_val < 1024 * 1024:
        return f"{bytes_val / 1024:.1f} KB/s"
    if bytes_val < 1024 * 1024 * 1024:
        return f"{bytes_val / (1024 * 1024):.1f} MB/s"
    return f"{bytes_val / (1024 * 1024 * 1024):.2f} GB/s"


def get_size(bytes_val: float) -> str:
    """Convert bytes to human-readable size string."""
    if bytes_val < 1024:
        return f"{bytes_val:.0f} B"
    if bytes_val < 1024 * 1024:
        return f"{bytes_val / 1024:.1f} KB"
    if bytes_val < 1024 * 1024 * 1024:
        return f"{bytes_val / (1024 * 1024):.1f} MB"
    return f"{bytes_val / (1024 * 1024 * 1024):.2f} GB"
