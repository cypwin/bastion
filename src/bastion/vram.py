"""VRAM tracking — fuses nvidia-smi ground truth with Ollama /api/ps state.

VRAM tracking via Ollama /api/ps and nvidia-smi fusion. Both are needed:
nvidia-smi (the card's own count) and Ollama /api/ps (which models are loaded)
can disagree — Ollama may
auto-unload models that nvidia-smi still reports as allocated.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from bastion import audit
from bastion.gpu_profiles import suggested_cushion
from bastion.health import (
    GPU_UNREADABLE_PREFIX,
    GPUUnreadableError,
    blind_override_active,
    get_vram_free_gb,
    gpu_load_refusal,
    query_gpu_status,
    unreadable_cause,
)
from bastion.metrics import (
    know_models,
    record_hardware_gate_blind,
    record_vram_reconcile_import,
    record_vram_reconcile_stale,
    update_vram_used_mb,
)
from bastion.modelname import model_key
from bastion.models import BrokerConfig, GPUConfig, LoadedModel, ModelInfo

logger = logging.getLogger(__name__)

# Conservative default nvidia-smi free-VRAM safety margin (KV/compute/
# fragmentation). The live value is config-driven (``GPUConfig.hardware_margin_gb``,
# F5); this constant is only the fallback when no config is available.
HARDWARE_MARGIN_GB = 2.0

# A per-model booking is rewritten to Ollama's measured size only when the two
# diverge by more than this. Ollama reports a stable ``size_vram`` for the life
# of a load, so this threshold exists to keep rounding noise out of the ledger
# and the audit log — not to tolerate real drift.
VRAM_TRUE_UP_MIN_BYTES = 64 * 1024 * 1024  # 64 MB

# Shortest gap between /api/tags fetches when a model is missing from the
# on-disk size cache, and after a failed fetch. Short enough that a freshly
# pulled model is sized within one retry; long enough that a down Ollama (each
# attempt can take the full API timeout) is not hit on every scheduler tick.
_DISK_SIZE_RETRY_SECONDS = 10.0



# How long nothing may listen on Ollama's address before requests are refused.
OLLAMA_START_SECONDS = 5.0


class NoVRAMFigureError(ValueError):
    """A swap was put off for want of a free-memory figure, not for lack of room."""


# Sentinel reason returned by can_load_model() when residency state is
# unknown. Callers (scheduler eviction loop) compare against this to stop
# retry loops that cannot succeed until Ollama is reachable again.
VRAM_STATE_UNKNOWN_REASON = (
    "Cannot determine VRAM state: Ollama /api/ps unreachable. "
    "Refusing to admit load while broker/Ollama is in transition."
)


async def _hardware_admits(
    vram_bytes: int, margin_gb: float = HARDWARE_MARGIN_GB
) -> tuple[bool, float | None]:
    """Cross-check a prospective allocation against nvidia-smi free VRAM.

    Returns ``(admits, free_gb)``. Fails OPEN: when nvidia-smi gives no reading
    (``free_gb is None``) returns ``(True, None)`` so a transient nvidia-smi
    outage does not block loads — the logical ledger remains the gate.
    """
    free_gb = await get_vram_free_gb()
    if free_gb is None:
        # Operationally significant: the hardware gate is offline and only
        # the logical ledger protects the budget. Warn so an extended
        # nvidia-smi outage is visible in logs, not silent.
        logger.warning(
            "nvidia-smi backstop unavailable (no free-VRAM reading) — "
            "failing open, logical ledger is the only admission gate"
        )
        return True, None
    required_gb = vram_bytes / (1024 ** 3) + margin_gb
    return free_gb >= required_gb, free_gb


def registry_lookup(models: dict[str, ModelInfo], name: str) -> ModelInfo | None:
    """Resolve an Ollama ``/api/ps`` model name against the broker registry.

    ``/api/ps`` reports normalized names (``nomic-embed-text:latest``)
    while ``broker.yaml`` keys are often untagged (``nomic-embed-text``).
    Exact match wins; otherwise two spellings of one model match, by Ollama's
    own rules (:mod:`bastion.modelname`). Returns the registry value or ``None``.
    """
    found = models.get(name)
    if found is not None:
        return found
    wanted = model_key(name)
    for key, info in models.items():
        if model_key(key) == wanted:
            return info
    return None


# The refusal when the sizes are not at hand (see :meth:`VRAMTracker.over_budget`).
NEEDS_MORE_THAN_BUDGET = (
    "model '{model}' needs more VRAM than the whole budget; lower gpu.headroom_gb, or "
    "declare its measured vram_gb"
)


def budget_sum(gpu: GPUConfig) -> str:
    """How ``gpu.max_vram_gb`` comes about, by the names of the settings to change."""
    name = "headroom_gb" if gpu.headroom_gb >= gpu.hardware_margin_gb else "hardware_margin_gb"
    card = "assumed for the card," if gpu.size_is_assumed else "card"
    text = f"{gpu.total_vram_gb:.1f} GB {card} less gpu.{name} {getattr(gpu, name):g}"
    if gpu.non_ollama_reserve_gb:
        text += f" and gpu.non_ollama_reserve_gb {gpu.non_ollama_reserve_gb:g}"
    return text


def what_to_lower(gpu: GPUConfig, need_gb: float) -> str:
    """The settings that leave less than *need_gb* for models, as advice.

    The larger of the two cushions decides alone, so lowering the other one, or only
    one of two that are equal, changes nothing. *need_gb* must be over the budget and
    fit the card itself with a margin, see :func:`how_to_fit`; then lowering what is
    named here is enough.
    """
    left_gb = gpu.total_vram_gb - need_gb
    reserve = []
    if gpu.non_ollama_reserve_gb > left_gb:
        reserve = ["non_ollama_reserve_gb"]
    else:
        left_gb -= gpu.non_ollama_reserve_gb
    cushions = [n for n in ("headroom_gb", "hardware_margin_gb") if getattr(gpu, n) > left_gb]
    if not cushions + reserve:  # over by a rounding error: the larger cushion decides
        cushions = [max(("headroom_gb", "hardware_margin_gb"), key=lambda n: getattr(gpu, n))]
    return "Lower " + " and ".join(f"gpu.{name}" for name in cushions + reserve)


def how_to_fit(gpu: GPUConfig, need_gb: float) -> str:
    """What lets a model over the budget load: settings to lower, or a smaller model.

    A model nearly as large as the card fits only without a margin worth the name.
    The card must have the margin free on top of the model, so lowering it to nothing
    ends in a wait instead of a refusal.
    """
    _, margin_gb = suggested_cushion(gpu.total_vram_gb)
    if need_gb > gpu.total_vram_gb - margin_gb:
        return "Use a smaller model"
    return f"{what_to_lower(gpu, need_gb)} in the config"


def default_num_ctx(config: BrokerConfig, model: str) -> int | None:
    """The ``num_ctx`` the broker sends for ``model`` when the caller set none.

    The model's registry ``default_num_ctx`` wins (tag-aware, so a
    ``:latest``-normalised name still finds an untagged key), else
    ``request_overrides.default_num_ctx``. The proxy and the A2A preload share
    this rule, so a model one of them loaded is not reloaded by the other.
    """
    model_info = registry_lookup(config.models, model)
    if model_info and model_info.default_num_ctx:
        return model_info.default_num_ctx
    return config.request_overrides.default_num_ctx


class ModelNotInstalledError(RuntimeError):
    """Ollama has no model of the name a request gives. Text and status are Ollama's."""

    def __init__(self, words: str, status: int) -> None:
        super().__init__(words)
        self.status = status


class ResidencyCache:
    """TTL cache for loaded model queries to avoid hammering /api/ps.

    Wraps VRAMTracker.get_loaded_models() with a short-lived cache (default 1s).
    Provides fast residency checks for the scheduler to skip cooldowns when
    switching between co-resident models.

    Parameters
    ----------
    vram_tracker : VRAMTracker
        The tracker instance to query when cache expires.
    ttl_seconds : float
        Time-to-live for cached data (default: 1.0).
    """

    def __init__(
        self,
        vram_tracker: VRAMTracker,
        ttl_seconds: float = 1.0,
        max_stale_seconds: float = 30.0,
        declassify_after: int = 2,
    ) -> None:
        self._vram_tracker = vram_tracker
        self._ttl_seconds = ttl_seconds
        self._max_stale_seconds = max_stale_seconds
        self._declassify_after = declassify_after
        self._cache: list[LoadedModel] | None = None
        self._cache_timestamp: float = 0.0
        self._miss_counts: dict[str, int] = {}
        self._accept_next_verbatim = False
        self._lock = asyncio.Lock()
        self._stale_reported = False  # the scheduler asks ten times a second
        # Whether a model has a request running. Set by the scheduler.
        self.is_busy: Callable[[str], bool] | None = None

    async def _refresh_if_needed(self) -> bool:
        """Refresh cache if expired. Returns whether cache holds usable state.

        When the tracker returns ``None`` (Ollama /api/ps unreachable), the
        prior cache (if any) is preserved — a brief Ollama hiccup must not
        promote known-good residency data to "unknown". The next call retries
        immediately because the timestamp is not advanced.

        Returns
        -------
        bool
            True if the cache contains usable state (fresh or stale-OK).
            False only when we have never had a successful read AND the
            current attempt failed — caller should treat as unknown.
        """
        now = time.monotonic()  # a wall clock set back would freeze the list for that long
        invalidated = self._accept_next_verbatim
        if (
            self._cache is None or invalidated
            or (now - self._cache_timestamp) > self._ttl_seconds
        ):
            fresh = await self._vram_tracker.get_loaded_models()
            if fresh is None:
                # Preserve prior cache; do not advance timestamp so the next
                # call retries instead of serving stale-and-stale forever.
                # Stale-OK is BOUNDED: past max_stale_seconds of consecutive
                # failures the cached picture is too old to gate VRAM
                # decisions and we surface "unknown" (fail-closed) instead.
                # An invalidated picture is known to be out of date, however young.
                if self._cache is not None and invalidated:
                    return False
                if (
                    self._cache is not None
                    and (now - self._cache_timestamp) > self._max_stale_seconds
                ):
                    if not self._stale_reported:
                        self._stale_reported = True
                        logger.warning(
                            "Residency cache stale beyond %.0fs grace (tracker "
                            "unreachable) — reporting state unknown",
                            self._max_stale_seconds,
                        )
                    return False
                logger.debug("Residency cache refresh skipped: tracker state unknown")
                return self._cache is not None
            self._cache = self._merge_with_flicker_hold(fresh)
            self._cache_timestamp = now
            self._stale_reported = False
            logger.debug("Residency cache refreshed: %d models loaded", len(self._cache))
        return True

    def _merge_with_flicker_hold(self, fresh: list[LoadedModel]) -> list[LoadedModel]:
        """Debounce residency *declassification* against /api/ps partial views.

        Under concurrent inference Ollama's ``/api/ps`` can omit a busy model
        from a response while it is still resident and serving (observed
        2026-06-12: council models missing from 1-2 consecutive 0.5s polls
        with warm sub-second answers throughout, and a production audit entry
        recording a swap from a model to itself). Treating a single missing
        read as an unload sends resident models down the scheduler's swap
        path — phantom ``total_model_swaps``, spurious 2s cooldowns that
        serialize concurrent dispatch, thrashing-detector noise, and
        reconcile() ledger churn.

        A model previously reported resident is therefore HELD until it is
        missing from ``declassify_after`` consecutive successful refreshes.
        Newly appearing models are accepted immediately. BASTION-initiated
        unloads bypass the hold: :meth:`invalidate` makes the next refresh
        authoritative (``declassify_after=1`` disables holding entirely).

        Only busy models were seen to flicker. Once the scheduler has set
        :attr:`is_busy`, a missing model is therefore held while it has a request
        running, and is gone otherwise: Ollama drops idle models by itself, and in a
        restart it drops them all.
        """
        fresh_names = {m.name for m in fresh}
        if self.is_busy is not None:
            self._accept_next_verbatim = False
            return fresh + [
                m for m in self._cache or [] if m.name not in fresh_names and self.is_busy(m.name)
            ]
        if self._accept_next_verbatim:
            self._accept_next_verbatim = False
            self._miss_counts.clear()
            return fresh
        held: list[LoadedModel] = []
        for prior in self._cache or []:
            if prior.name in fresh_names:
                continue
            misses = self._miss_counts.get(prior.name, 0) + 1
            if misses >= self._declassify_after:
                self._miss_counts.pop(prior.name, None)
                logger.info(
                    "Residency: '%s' missing from %d consecutive /api/ps "
                    "reads — declassified",
                    prior.name, misses,
                )
            else:
                self._miss_counts[prior.name] = misses
                held.append(prior)
                logger.debug(
                    "Residency: holding '%s' through /api/ps flicker "
                    "(miss %d/%d)",
                    prior.name, misses, self._declassify_after,
                )
        # A model that reappeared resets its miss streak.
        for name in list(self._miss_counts):
            if name in fresh_names:
                self._miss_counts.pop(name)
        return fresh + held

    async def get_resident_models(self) -> set[str] | None:
        """Get set of currently resident model names.

        Returns
        -------
        set[str]
            Names of loaded models (fresh or stale-OK from the cache).
        None
            Tracker state is unknown (Ollama unreachable and no prior cache).
            Callers gating VRAM decisions MUST treat this as fail-closed.
        """
        async with self._lock:
            known = await self._refresh_if_needed()
            if not known:
                return None
            return {m.name for m in (self._cache or [])}

    async def get_resident_loaded_models(self) -> list[LoadedModel] | None:
        """Return the cached :class:`LoadedModel` list (fresh or stale-OK).

        Reuses the same TTL cache as :meth:`get_resident_models`, so no extra
        ``/api/ps`` query is issued. Returns ``None`` when tracker state is
        unknown (Ollama unreachable and no prior cache) — callers must treat
        that as "no size information available".
        """
        async with self._lock:
            known = await self._refresh_if_needed()
            if not known:
                return None
            return list(self._cache or [])

    def last_seen(self) -> list[str]:
        """Names from the last good read, however old. For spelling, not for limits."""
        return [m.name for m in self._cache or []]

    async def is_model_resident(self, model_name: str) -> bool:
        """Check if a specific model is currently loaded in VRAM.

        Parameters
        ----------
        model_name : str
            Model name to check.

        Returns
        -------
        bool
            True if model is resident (according to cache), False otherwise.
        """
        resident = await self.get_resident_models()
        if resident is None:
            return False  # state unknown — safer to treat as not-resident
        return model_key(model_name) in {model_key(name) for name in resident}

    def invalidate(self) -> None:
        """Force cache expiry on next query.

        Call this after BASTION-initiated load/unload operations to ensure
        the scheduler sees the updated state immediately. The next refresh is
        taken verbatim — the flicker-hold debounce is bypassed so a genuine
        unload declassifies without waiting out the miss streak.

        Concurrency contract: asyncio-single-loop only. The writes below are
        deliberately outside ``self._lock`` (sync method, asyncio lock):
        safe because CPython attribute writes are atomic and all callers
        share the event-loop thread — a threaded caller would race the
        locked refresh path.
        """
        self._cache_timestamp = 0.0
        self._accept_next_verbatim = True
        logger.debug("Residency cache invalidated")


class VRAMTracker:
    """Tracks VRAM state from Ollama and nvidia-smi.

    Parameters
    ----------
    config : BrokerConfig
        Broker configuration with model VRAM sizes and GPU limits.
    """

    def __init__(self, config: BrokerConfig) -> None:
        self.config = config
        self._http = httpx.AsyncClient(
            trust_env=False, timeout=config.ollama.api_timeout_seconds,
        )
        # Since when /api/ps has failed, and since when nothing even listens there.
        self._ps_failing_since: float | None = None
        self._nobody_there_since: float | None = None
        # Called with every answer. Wired by server.py to the circuit breaker, which
        # would go on refusing requests for an Ollama that is back.
        self.on_ollama_answer: Callable[[], Awaitable[None]] | None = None
        # Initialize residency cache with configured TTL
        cache_ttl = getattr(config.scheduler, "residency_cache_ttl_seconds", 1.0)
        self.residency_cache = ResidencyCache(self, ttl_seconds=cache_ttl)
        # F4: names whose /api/ps ``expires_at`` parses to a time beyond the pin
        # horizon (externally pinned via ``keep_alive=-1``). Rebuilt on every
        # get_loaded_models() call; the scheduler reads it to exclude pinned
        # models from the evictable set.
        self._pinned: set[str] = set()
        # Both by model_key and rebuilt with the pinned set: the models in Ollama's last
        # list, and those among them whose keep_alive has just run out, so that Ollama
        # is dropping them.
        self.listed: set[str] = set()
        self.leaving: set[str] = set()
        # B — on-disk sizes from /api/tags, keyed by model name. Refreshed
        # lazily and rarely (installed models change on `ollama pull`, not per
        # request). Used to size an UNDECLARED model instead of falling back to
        # a flat constant. Empty until the first successful refresh, in which
        # case estimation degrades to the old constant.
        self._disk_size_gb: dict[str, float] = {}
        self._disk_sizes_fetched_at: float | None = None
        # Last failed fetch: each attempt can take the full API timeout, so a
        # down Ollama is retried at most every _DISK_SIZE_RETRY_SECONDS.
        self._disk_sizes_failed_at: float = -math.inf
        # Models in that list that Ollama runs on another machine.
        self._remote: set[str] = set()
        self._list_lock = asyncio.Lock()  # requests that come together read it once
        # Models already warned about being sized by estimate (once per model;
        # the scheduler re-sizes pinned models on every tick).
        self._estimate_warned: set[str] = set()
        # A — models already reported for estimate/measurement drift, so the
        # warning fires once per model rather than on every poll.
        self._drift_reported: set[str] = set()

    async def refresh_disk_sizes(self, *, ttl_seconds: float = 300.0) -> None:
        """Refresh the /api/tags on-disk size map, at most once per TTL.

        Never raises: this is an estimation aid, and a failure must not affect
        admission. On failure the previous map is kept and estimation falls
        back to ``default_vram_estimate_gb``.
        """
        now = time.monotonic()
        if (
            self._disk_sizes_fetched_at is not None
            and (now - self._disk_sizes_fetched_at) < ttl_seconds
        ):
            return
        if (now - self._disk_sizes_failed_at) < _DISK_SIZE_RETRY_SECONDS:
            return
        try:
            resp = await self._http.get(f"{self.config.ollama.base_url}/api/tags")
            resp.raise_for_status()
            sizes: dict[str, float] = {}
            remote: set[str] = set()
            for m in resp.json().get("models", []):
                name = m.get("name")
                size = m.get("size", 0) or 0
                if name and size > 0:
                    sizes[str(name)] = size / (1024**3)
                if name and m.get("remote_host"):
                    remote.add(model_key(str(name)))
            self._remote = remote
            # An empty list is an answer too: nothing is installed.
            self._disk_size_gb = sizes
            know_models(sizes)
            self._disk_sizes_fetched_at = now
        except Exception as exc:  # noqa: BLE001 — advisory only, never fatal
            self._disk_sizes_failed_at = now
            logger.debug("Disk-size refresh failed (estimates degrade): %s", exc)

    async def why_not_installed(self, model_name: str) -> ModelNotInstalledError | None:
        """Ollama's own no for a model it does not have, else ``None``.

        ``None`` also when it can't be told: no list of models could be read, or
        Ollama does not say no. The list is a few seconds old, so Ollama is asked
        about a name that is not in it: the model may have been pulled since.
        """
        async with self._list_lock:
            installed = await self.installed_models()
        # The lookup reads "x:" as "x:latest". Ollama refuses it, and has to be asked.
        empty_tag = model_name.rstrip().endswith(":")
        listed = not empty_tag and self._disk_size_lookup(model_name) is not None
        if installed is None or listed:
            return None
        try:
            resp = await self._http.post(
                f"{self.config.ollama.base_url}/api/show", json={"model": model_name},
            )
            if resp.status_code == 200:
                # Newer than the list. Read it again, or the model is booked at a guess.
                await self.refresh_disk_sizes(ttl_seconds=0)
            # Only Ollama's 404 has an error in it. Any other means that there is
            # no such route, which says nothing about the model.
            words = resp.json()["error"] if resp.status_code in (400, 404) else None
        except Exception as exc:  # noqa: BLE001 — the request itself will show what is wrong
            logger.debug("Could not ask Ollama about '%s': %s", model_name, exc)
            return None
        # A 400 can be about anything. This one is about the name, "llama3 8b" for one.
        about_the_name = resp.status_code == 404 or words == "invalid model name"
        if isinstance(words, str) and about_the_name:
            return ModelNotInstalledError(words, resp.status_code)
        return None

    async def installed_models(self) -> list[str] | None:
        """Names of the installed models, or ``None`` when Ollama has not said.

        Asks again after a few seconds, so a model pulled just now shows up. While
        Ollama is down, the last known list stands.
        """
        await self.refresh_disk_sizes(ttl_seconds=_DISK_SIZE_RETRY_SECONDS)
        if self._disk_sizes_fetched_at is None:
            return None
        return sorted(self._disk_size_gb)

    async def runs_elsewhere(self, model_name: str) -> bool:
        """True for a model that Ollama passes on to another machine, so not to this card.

        Ollama marks those in its list. It also takes cloud models that it does not list,
        and knows them by the end of the name.
        """
        async with self._list_lock:
            await self.refresh_disk_sizes()
        if model_key(model_name) in self._remote:
            return True
        _, colon, tag = model_name.lower().rpartition(":")
        return (
            bool(colon) and (tag == "cloud" or tag.endswith("-cloud"))
            and self._disk_size_lookup(model_name) is None
        )

    def _disk_size_lookup(self, model_name: str) -> float | None:
        """On-disk GB for a model, whichever way its name is spelled."""
        found = self._disk_size_gb.get(model_name)
        if found is not None:
            return found
        wanted = model_key(model_name)
        for key, size in self._disk_size_gb.items():
            if model_key(key) == wanted:
                return size
        return None

    def _least_gb(self, model_name: str) -> float:
        """The least a loaded model is booked at, whatever ``size_vram`` says.

        Ollama adds that figure up from the model server's log. It leaves parts out, and
        with a draft model it has been a few per cent of the truth. So a declared size
        stands. For an undeclared model it is the size of its file, which is the weights
        alone, or half of a mere guess. A file larger than the budget says nothing: such
        a model runs partly from RAM.
        """
        known = registry_lookup(self.config.models, model_name)
        if known is not None:
            return known.vram_gb
        disk_gb = self._disk_size_lookup(model_name)
        if disk_gb is None:
            return self._estimate_vram(model_name) / 2
        return disk_gb if disk_gb <= self.config.gpu.max_vram_gb else 0.0

    def report_drift(self, name: str, measured_gb: float, booked_gb: float) -> None:
        """Warn once when Ollama's figure for a loaded model contradicts the ledger.

        The direction matters and is stated explicitly: booking less than the
        model actually occupies is the failure mode that lets an over-large
        load through, whereas booking more merely wastes budget. Ollama's figure
        can be far too low, so nobody is told to book less because of it.
        """
        if name in self._drift_reported or measured_gb <= 0 or booked_gb <= 0:
            return
        delta = measured_gb - booked_gb
        pct = abs(delta) / booked_gb * 100
        gpu = self.config.gpu
        if pct < gpu.vram_drift_warn_pct or abs(delta) < gpu.vram_drift_warn_min_gb:
            return
        self._drift_reported.add(name)
        if delta < 0:
            logger.warning(
                "Ollama reports %.1fGB for '%s', and %.1fGB is booked for it: over-booked, or "
                "Ollama's figure leaves parts out. Go by nvidia-smi before you declare less",
                measured_gb, name, booked_gb,
            )
            return
        declared = registry_lookup(self.config.models, name) is not None
        logger.warning(
            "VRAM estimate drift for '%s': ledger booked %.1fGB, measured "
            "%.1fGB (UNDER-booked by %.1fGB, %.0f%%). %s",
            name, booked_gb, measured_gb, delta, pct,
            f"Raise models['{name}'].vram_gb in your config to at least {measured_gb:.1f}."
            if declared
            else f"Model is undeclared — add models['{name}'] with vram_gb: {measured_gb:.1f}.",
        )

    @staticmethod
    def _is_pinned(expires_at: Any, now_dt: datetime, horizon_seconds: float) -> bool:
        """Decide whether an ``/api/ps`` ``expires_at`` denotes an external pin.

        Returns ``True`` when ``expires_at`` parses to a wall-clock time beyond
        ``now + horizon_seconds`` (Ollama renders ``keep_alive=-1`` as a
        far-future RFC3339 timestamp). Absent or unparseable values degrade
        gracefully to ``False`` (not pinned) and NEVER raise — the behavioral
        oscillation detector is the version-independent primary signal (F4).
        """
        if not expires_at or not isinstance(expires_at, str):
            return False
        try:
            dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except (ValueError, TypeError, OverflowError):
            return False
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        try:
            return dt > now_dt + timedelta(seconds=horizon_seconds)
        except (OverflowError, ValueError):
            # A timestamp so far out the horizon arithmetic overflows is, by
            # definition, beyond the horizon → pinned.
            return True

    @staticmethod
    def _is_leaving(expires_at: Any, now_dt: datetime) -> bool:
        """True when the keep_alive ran out a moment ago, or does before work can get there.

        Not when that is longer ago: then somebody still uses the model, or the clock
        was set.
        """
        try:
            over = now_dt - datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            return timedelta(seconds=-0.1) <= over < timedelta(seconds=10)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False

    def _note_ps_failure(self, exc: Exception) -> None:
        """Say once that Ollama does not answer; the scheduler asks ten times a second."""
        now = time.monotonic()
        if not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            self._nobody_there_since = None
        elif self._nobody_there_since is None:
            self._nobody_there_since = now
        text = str(exc) or type(exc).__name__
        if self._ps_failing_since is not None:
            logger.debug("Failed to query Ollama /api/ps: %s", text)
            return
        self._ps_failing_since = now
        logger.warning(
            "Ollama does not answer at %s: %s. BASTION keeps asking and says when it does",
            self.config.ollama.base_url, text,
        )

    def _note_ps_answer(self) -> None:
        self._nobody_there_since = None
        if self._ps_failing_since is not None:
            logger.info(
                "Ollama answers again at %s, after %.0f s",
                self.config.ollama.base_url, time.monotonic() - self._ps_failing_since,
            )
            self._ps_failing_since = None

    def ollama_is_gone(self, after: float = OLLAMA_START_SECONDS) -> bool:
        """True once nothing has listened on Ollama's address for ``after`` seconds.

        Only a connection that can't be made counts. An Ollama that is slow to answer
        may be busy with a model, and work can wait for that. The few seconds are for
        an Ollama that starts together with the broker, or restarts.
        """
        since = self._nobody_there_since
        return since is not None and time.monotonic() - since >= after

    async def get_loaded_models(self) -> list[LoadedModel] | None:
        """Query Ollama /api/ps for currently loaded models.

        Returns
        -------
        list[LoadedModel]
            Loaded models on a successful query (may be empty).
        None
            ``/api/ps`` was unreachable or returned an error. Callers that
            gate VRAM admission MUST treat this as "state unknown" and
            refuse to approve new loads — returning ``[]`` would be
            indistinguishable from "no models loaded" and could let the
            scheduler approve a load that exceeds the VRAM budget, which
            BASTION exists to prevent.
        """
        try:
            resp = await self._http.get(f"{self.config.ollama.base_url}/api/ps")
            resp.raise_for_status()
            data = resp.json()
            models = []
            pinned: set[str] = set()
            leaving: set[str] = set()
            now_dt = datetime.now(UTC)
            horizon = getattr(
                getattr(self.config.scheduler, "pin_detection", None),
                "expires_horizon_seconds",
                3600.0,
            )
            for m in data.get("models", []):
                size_bytes = m.get("size", 0) or 0
                size_vram = m.get("size_vram", 0) or 0
                expires_at = m.get("expires_at")
                name = m.get("name", "unknown")
                # What the ledger and every check for room count for this model: what
                # Ollama says is on the card, but no less than it is known to take.
                # Without a figure, the declared size, then Ollama's whole ``size``.
                known = registry_lookup(self.config.models, name)
                if size_vram > 0:
                    if known is None and self._disk_size_lookup(name) is None:
                        await self.refresh_disk_sizes(ttl_seconds=_DISK_SIZE_RETRY_SECONDS)
                    vram_gb = max(size_vram / (1024**3), self._least_gb(name))
                elif known:
                    vram_gb = known.vram_gb
                else:
                    vram_gb = size_bytes / (1024**3)
                if self._is_pinned(expires_at, now_dt, horizon):
                    pinned.add(name)
                if self._is_leaving(expires_at, now_dt):
                    leaving.add(model_key(name))
                # A — this is the only place real VRAM is observed. Compare it
                # against what the ledger would have booked, so a wrong or
                # missing registry entry surfaces instead of silently skewing
                # admission for the lifetime of the process.
                if size_vram > 0:
                    booked = self.estimate_vram_gb(name)
                    self.report_drift(name, size_vram / (1024**3), booked)
                models.append(LoadedModel(
                    name=name,
                    size_bytes=size_bytes,
                    vram_gb=vram_gb,
                    details=m.get("details", {}),
                    expires_at=expires_at,
                    size_vram=m.get("size_vram"),
                    num_ctx=m.get("context_length"),
                    declared_vram_gb=known.vram_gb if known else None,
                ))
            # Rebuild the pinned set every successful poll (F4).
            self._pinned = pinned
            self.listed = {model_key(m.name) for m in models}
            self.leaving = leaving
            self._note_ps_answer()
            if self.on_ollama_answer is not None:
                await self.on_ollama_answer()
            return models
        except Exception as e:
            self._note_ps_failure(e)
            return None

    async def has_to_load(self, model_name: str) -> bool:
        """True unless Ollama's list says that *model_name* is loaded and stays.

        For a batch of an agent, which keeps the model's place in line between two of
        its prompts. The residency cache counts a model as loaded for all that time.
        """
        if await self.get_loaded_models() is None:
            return True
        return model_key(model_name) not in self.listed - self.leaving

    async def get_loaded_vram_gb(self) -> float:
        """Total VRAM used by currently loaded models (from Ollama).

        Emits audit alert if VRAM usage exceeds 85% threshold. Also publishes
        the Vision C ``bastion_vram_used_mb`` gauge (single-GPU label
        ``gpu_index="0"``), reusing the value already computed for the ledger
        so no extra GPU query is issued.

        When ``/api/ps`` is unreachable, returns 0.0 and skips alert + metric
        publication — emitting a "0 MB used" gauge during an Ollama outage
        would mislead operators into thinking VRAM is free.
        """
        models = await self.get_loaded_models()
        if models is None:
            logger.warning("get_loaded_vram_gb: tracker state unknown — skipping alert/metric")
            return 0.0
        total_vram = sum(m.vram_gb for m in models)

        # The gauge and the alert say what is on the card, so a model that runs from RAM
        # counts with its part on the card. The total that is returned keeps its size.
        on_card = sum(m.on_card_gb for m in models)

        # Vision C schema-frozen metric: bastion_vram_used_mb
        # Reuses the figures at hand (no new GPU queries). 1 GB = 1024 MB.
        update_vram_used_mb(gpu_index=str(self.config.gpu.index), mb=on_card * 1024.0)

        # Check for VRAM threshold alerts
        vram_budget = self.config.gpu.max_vram_gb
        usage_pct = (on_card / vram_budget) * 100 if vram_budget > 0 else 0

        if usage_pct > 85.0:
            severity = "critical" if usage_pct > 95.0 else "warning"
            audit.emit(audit.EVENT_VRAM_ALERT, {
                "severity": severity,
                "vram_used_gb": round(on_card, 2),
                "vram_budget_gb": round(vram_budget, 2),
                "usage_percent": round(usage_pct, 1),
                "loaded_models": [m.name for m in models],
            })

        return total_vram

    async def can_load_model(self, model_name: str) -> tuple[bool, str]:
        """Check whether there is room for a model, on a card that can be read.

        Counts the loaded models (Ollama) and the card's own free memory. Heat and
        power are not judged here. A swap asks this again after each unload, and takes
        a "no" for missing room: it would unload the next idle model, which cools
        nothing. The caller asks :func:`bastion.health.gpu_limit_reason`, which judges
        the reading taken here.

        Returns
        -------
        tuple[bool, str]
            (can_load, reason)
        """
        # An unreadable card admits no load at all (ADR-014), so this comes before
        # the always-allowed shortcut, which waives the budget and not the card.
        gpu_status = await query_gpu_status(self.config.gpu.nvidia_smi_timeout_seconds)
        refusal = gpu_load_refusal(self.config.gpu, gpu_status)
        if refusal is not None:
            return False, refusal

        # Check if model is always-allowed (e.g., embeddings). Tag-aware: a
        # registry key of 'nomic-embed-text' must still match the ':latest'
        # form Ollama reports, or an always-allowed model gets VRAM-gated.
        known = registry_lookup(self.config.models, model_name)
        if known and known.always_allowed:
            return True, "Always-allowed model"

        # Check VRAM budget. Fail-closed when Ollama /api/ps is unreachable —
        # approving a load on unknown state can exceed the budget, which BASTION
        # exists to prevent.
        loaded = await self.get_loaded_models()
        if loaded is None:
            await self.log_vram_snapshot("hard_gate_blocked", {
                "model": model_name,
                "reason": "tracker state unknown",
            })
            return False, VRAM_STATE_UNKNOWN_REASON
        # Already loaded? No additional VRAM needed
        if model_key(model_name) in {model_key(m.name) for m in loaded}:
            return True, "Model already loaded"

        # Compute proposed total VRAM. EVERY resident model counts, including
        # always_allowed ones: that flag means "never refuse to load THIS
        # model", not "this model occupies no VRAM". Excluding a resident
        # always_allowed model here under-counted real residency — the
        # over-commit direction BASTION exists to prevent — because the GPU is
        # holding those bytes whether or not the budget admits it.
        loaded_vram = sum(m.vram_gb for m in loaded)
        # B — /api/tags is fetched only for an undeclared model whose size is
        # not cached, so admission latency for declared models is untouched.
        model_vram = await self.fresh_estimate_vram_gb(model_name)
        proposed_total = loaded_vram + model_vram

        if proposed_total > self.config.gpu.max_vram_gb:
            return False, (
                f"Would exceed VRAM budget: {loaded_vram:.1f}GB loaded + "
                f"{model_vram:.1f}GB requested = {proposed_total:.1f}GB > "
                f"{self.config.gpu.max_vram_gb:.1f}GB limit"
            )

        # nvidia-smi hard gate: cross-check actual free VRAM (shared helper).
        # STEADY-STATE read — config-driven margin (F5); fails OPEN on a missing
        # reading (a flaky sensor must not DoS the broker). The cold-swap
        # fail-closed path lives in VRAMManager.reserve(is_swap=True).
        margin_gb = getattr(self.config.gpu, "hardware_margin_gb", HARDWARE_MARGIN_GB)
        hw_ok, free_gb = await _hardware_admits(int(model_vram * (1024 ** 3)), margin_gb)
        if not hw_ok:
            required_free = model_vram + margin_gb
            await self.log_vram_snapshot("hard_gate_blocked", {
                "model": model_name,
                # free_gb is non-None whenever hw_ok is False (fail-open
                # returns True on a missing reading); guard for the type.
                "free_gb": round(free_gb, 2) if free_gb is not None else None,
                "required_free_gb": round(required_free, 2),
            })
            return False, (
                f"nvidia-smi: only {free_gb:.1f}GB free, "
                f"need {required_free:.1f}GB ({model_vram:.1f}GB model "
                f"+ {margin_gb:.1f}GB margin)"
            )

        await self.log_vram_snapshot("model_load_approved", {
            "model": model_name,
            "proposed_total_gb": round(proposed_total, 2),
        })
        return True, f"OK (proposed total: {proposed_total:.1f}GB)"

    async def free_on_card_gb(self) -> float | None:
        """Free memory on the card now, whoever uses the rest; ``None`` if unknown."""
        return await get_vram_free_gb()

    async def unload_model(self, model_name: str) -> bool:
        """Request Ollama to unload a model (keep_alive=0) and confirm removal.

        Sends the unload request, then polls /api/ps to confirm the model has
        actually been freed from VRAM before returning.  Ollama's keep_alive=0
        response is an acknowledgement only — actual VRAM release is async.

        This prevents the race condition where a subsequent preload sees stale
        /api/ps data and gets a 409 VRAM-budget rejection.
        """
        try:
            resp = await self._http.post(
                f"{self.config.ollama.base_url}/api/generate",
                json={"model": model_name, "keep_alive": 0},
                timeout=self.config.ollama.unload_timeout_seconds,
            )
            resp.raise_for_status()

            # Poll /api/ps until model disappears (confirms VRAM freed).
            # When state is unknown (None) we cannot confirm — keep polling
            # until either confirmation or timeout, then surface the failure.
            confirmed = False
            deadline = time.monotonic() + self.config.ollama.unload_timeout_seconds
            while time.monotonic() < deadline:
                loaded = await self.get_loaded_models()
                # By key: Ollama reports 'x:latest' for a model asked for as 'x',
                # and "no such name loaded" must not pass for "unloaded".
                if loaded is not None and model_key(model_name) not in {
                    model_key(m.name) for m in loaded
                }:
                    confirmed = True
                    break
                await asyncio.sleep(0.2)

            if confirmed:
                logger.info("Unloaded model '%s' from VRAM (confirmed)", model_name)
            else:
                logger.warning(
                    "Model '%s' still in /api/ps after %.0fs - Ollama will unload "
                    "it when current inference finishes; treating as not-yet-unloaded "
                    "so the caller does not get a false success",
                    model_name, self.config.ollama.unload_timeout_seconds,
                )

            # Invalidate cache so scheduler sees updated state immediately
            self.residency_cache.invalidate()
            await self.log_vram_snapshot("model_unload", {
                "model": model_name,
                "confirmed": confirmed,
            })
            return confirmed
        except Exception as e:
            logger.warning("Failed to unload model '%s': %s", model_name, e)
            return False

    async def log_vram_snapshot(self, event: str, extra: dict[str, Any] | None = None) -> None:
        """Write VRAM snapshot to the VRAM journal, to look back at after a reboot.

        The journal path is resolved by :func:`bastion.paths.vram_journal_path`
        (default ``~/.local/share/bastion/bastion-vram-journal.jsonl``).

        Parameters
        ----------
        event : str
            Event type (model_load, model_unload, hard_gate_blocked, dispatch, tick).
        extra : dict, optional
            Additional event-specific data.
        """
        try:
            from bastion.paths import open_private, vram_journal_path

            gpu = await query_gpu_status()
            loaded = await self.get_loaded_models()
            if loaded is None:
                # Preserve the journal entry so the outage is visible in
                # the journal rather than silently writing "no models".
                loaded_payload: list[dict[str, Any]] = []
                total_loaded_vram_gb: float | None = None
                tracker_state = "unknown"
            else:
                loaded_payload = [{"name": m.name, "vram_gb": m.vram_gb} for m in loaded]
                total_loaded_vram_gb = round(sum(m.vram_gb for m in loaded), 2)
                tracker_state = "ok"
            snapshot = {
                "timestamp": datetime.now(UTC).isoformat(),
                "event": event,
                "gpu_vram_used_mb": gpu.vram_used_mb,
                "gpu_vram_free_mb": gpu.vram_free_mb,
                "gpu_temp_c": gpu.temperature_c,
                "loaded_models": loaded_payload,
                "total_loaded_vram_gb": total_loaded_vram_gb,
                "tracker_state": tracker_state,
            }
            if extra:
                snapshot.update(extra)
            journal = vram_journal_path()
            with open(journal, "a", opener=open_private) as f:
                f.write(json.dumps(snapshot) + "\n")
        except Exception as e:
            logger.debug("VRAM journal write failed: %s", e)

    def estimate_vram_gb(self, model_name: str) -> float:
        """VRAM to book for a model: its registry entry, else an estimate.

        Every booking path sizes a model through here (admission, the
        scheduler's swap reservation and pinned-set check, the preload
        reservation, drift reporting), so no two gates disagree about the same
        model. Uses only cached on-disk sizes; see :meth:`fresh_estimate_vram_gb`.
        """
        known = registry_lookup(self.config.models, model_name)
        return known.vram_gb if known else self._estimate_vram(model_name)

    async def fresh_estimate_vram_gb(self, model_name: str) -> float:
        """:meth:`estimate_vram_gb`, fetching on-disk sizes first if needed.

        Only an undeclared model whose size is not cached triggers the
        ``/api/tags`` fetch, so declared models never pay for it. The fetch
        uses a short TTL: a model missing from a cache that is still under the
        normal TTL was most likely pulled since. Never raises.
        """
        if (
            registry_lookup(self.config.models, model_name) is None
            and self.config.gpu.estimate_from_disk_size
            and self._disk_size_lookup(model_name) is None
        ):
            await self.refresh_disk_sizes(ttl_seconds=_DISK_SIZE_RETRY_SECONDS)
        return self.estimate_vram_gb(model_name)

    def over_budget(self, model_name: str) -> str | None:
        """Why this model can never load, in words for its user; ``None`` when it can."""
        gpu = self.config.gpu
        need_gb = self.estimate_vram_gb(model_name)
        if need_gb <= gpu.max_vram_gb:
            return None
        if gpu.size_is_assumed:
            change = "Set gpu.total_vram_gb to the size of the card in the config"
        else:
            change = how_to_fit(gpu, need_gb)
        return (
            f"model '{model_name}' needs more VRAM than the whole budget: it is booked at "
            f"{need_gb:.1f} GB, and BASTION has {max(0.0, gpu.max_vram_gb):.1f} GB for models "
            f"({budget_sum(gpu)}). {change}, or declare the model's "
            "measured vram_gb; `bastion --validate` shows what fits"
        )

    def _estimate_vram(self, model_name: str) -> float:
        """Estimate VRAM for models absent from the registry.

        Resolution order:

        1. the model's on-disk size from ``/api/tags`` scaled by
           ``disk_size_vram_factor`` (B),
        2. a name match against a declared model,
        3. the flat ``gpu.default_vram_estimate_gb``.

        Step 1 exists because a single constant is wrong in the dangerous
        direction for large models: a 30b-class model booked at the 10 GB
        default under-books by 7-9 GB, so the ledger can admit a load that
        cannot fit and only the nvidia-smi hardware gate stands in the way.
        It precedes the name match for the same reason: a name match books a
        sibling's size, and a sibling is often smaller (``qwen3:14b-q8_0``
        matching ``qwen3:14b``; a ``-128k`` tag matching its base). The disk
        size is a fact about this exact model.
        """
        gpu = self.config.gpu
        if gpu.estimate_from_disk_size:
            disk_gb = self._disk_size_lookup(model_name)
            if disk_gb is not None:
                estimate = disk_gb * gpu.disk_size_vram_factor
                self._warn_estimate_once(
                    f"{model_name}|disk",
                    "Unknown model '%s' — estimating %.1f GB VRAM from %.1f GB "
                    "on disk (x%.2f). Declare it in models[] for an exact value.",
                    model_name, estimate, disk_gb, gpu.disk_size_vram_factor,
                )
                return estimate

        # The queue writes out ':latest', which names no variant: a plain 'x' is
        # sized as any declared 'x:…', and never as a longer name such as 'x.1:70b'.
        name, _, tag = model_name.rpartition(":")
        if tag == "latest" or not name:
            plain = name or model_name
            for known_name, info in self.config.models.items():
                if known_name.partition(":")[0] == plain:
                    return info.vram_gb
        for known_name, info in self.config.models.items():
            if known_name in model_name or model_name in known_name:
                return info.vram_gb

        default = gpu.default_vram_estimate_gb
        self._warn_estimate_once(
            f"{model_name}|default",
            "Unknown model '%s' — no disk size available, estimating %.1f GB VRAM",
            model_name, default,
        )
        return default

    def _warn_estimate_once(self, key: str, message: str, *args: object) -> None:
        """WARN the first time a model is sized a given way; DEBUG after that."""
        if key in self._estimate_warned:
            logger.debug(message, *args)
            return
        self._estimate_warned.add(key)
        logger.warning(message, *args)

    async def close(self) -> None:
        await self._http.aclose()


class VRAMReservation:
    """Represents a pending VRAM reservation."""

    def __init__(
        self, reservation_id: str, model: str, vram_bytes: int, ttl: float = 120.0,
    ) -> None:
        self.reservation_id = reservation_id
        self.model = model
        self.vram_bytes = vram_bytes
        self.created_at = time.monotonic()
        self.ttl = ttl
        self.committed = False

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created_at > self.ttl


class VRAMManager:
    """VRAM ledger with assume/confirm/forget pattern.

    Eliminates TOCTOU races by atomically reserving VRAM before async model loading.

    Lifecycle:
    1. reserve(model, vram_bytes) -> VRAMReservation  (deducts from available pool)
    2. load model (async, protected by reservation + load semaphore)
    3. commit(reservation) -> None  (move from reserved to allocated)
    4. release(reservation) -> None  (return to available pool on failure/TTL)

    Parameters
    ----------
    vram_tracker : VRAMTracker
        Ground-truth VRAM querier.
    total_vram_bytes : int
        Total GPU VRAM in bytes.
    safety_margin_pct : float
        Percentage of total VRAM to keep as safety margin (default 10%).
    headroom_gb : float
        Configured headroom, folded into the same single cushion. Production
        builds the ledger with :meth:`for_config`, which sets this and drops the
        percentage so the ledger offers exactly ``gpu.max_vram_gb``.
    """

    @classmethod
    def for_config(cls, vram_tracker: VRAMTracker) -> VRAMManager:
        """The ledger the broker runs: its budget is ``config.gpu.max_vram_gb``.

        Cushion = max(``headroom_gb``, ``hardware_margin_gb``) and the
        non-Ollama reserve is subtracted, exactly as ``GPUConfig.max_vram_gb``
        computes it, so the ledger and every other gate share one budget.
        """
        gpu = vram_tracker.config.gpu
        if gpu.max_vram_gb <= 0:
            logger.error(
                "VRAM budget is %.1f GB (total %.1f GB - max(headroom %.1f, "
                "hardware margin %.1f) - non-Ollama reserve %.1f): no model can "
                "load. Set gpu.total_vram_gb, or lower headroom_gb / "
                "non_ollama_reserve_gb.",
                gpu.max_vram_gb, gpu.total_vram_gb, gpu.headroom_gb,
                gpu.hardware_margin_gb, gpu.non_ollama_reserve_gb,
            )
        return cls(
            vram_tracker,
            int(gpu.total_vram_gb * 1024 ** 3),
            safety_margin_pct=0.0,
            headroom_gb=gpu.headroom_gb,
        )

    def __init__(
        self,
        vram_tracker: VRAMTracker,
        total_vram_bytes: int,
        safety_margin_pct: float = 10.0,
        *,
        headroom_gb: float = 0.0,
    ) -> None:
        self._tracker = vram_tracker
        self._total = total_vram_bytes

        # F5 — config-driven gate parameters (sane defaults if no config).
        gpu_cfg = getattr(getattr(vram_tracker, "config", None), "gpu", None)
        self._hardware_margin_gb: float = getattr(
            gpu_cfg, "hardware_margin_gb", HARDWARE_MARGIN_GB
        )
        self._non_ollama_reserve_gb: float = getattr(gpu_cfg, "non_ollama_reserve_gb", 0.0)
        self._fail_mode: str = getattr(gpu_cfg, "hardware_gate_fail_mode", "closed_on_swap")
        self._miss_degrade_after: int = getattr(gpu_cfg, "hardware_gate_miss_degrade_after", 3)

        # UNIFIED margin (F5): the ledger keeps ONE safety cushion — the larger
        # of the percentage margin, the configured headroom and the physical
        # hardware margin — rather than stacking them. The non-Ollama reserve
        # (compositor/framebuffer) is a separate, additive subtraction.
        pct_bytes = int(total_vram_bytes * safety_margin_pct / 100.0)
        hw_bytes = int(self._hardware_margin_gb * (1024 ** 3))
        headroom_bytes = int(headroom_gb * (1024 ** 3))
        self._safety_margin = max(pct_bytes, hw_bytes, headroom_bytes)
        self._non_ollama_reserve_bytes = int(self._non_ollama_reserve_gb * (1024 ** 3))

        # F5 cold-swap fail-mode state (sensor-blindness tracking).
        self._hw_miss_streak: int = 0
        self._hardware_gate_blind: bool = False

        self._allocated: int = 0      # Confirmed (model loaded successfully)
        self._reserved: int = 0       # Pending (loading in progress)
        self._reservations: dict[str, VRAMReservation] = {}
        self._model_allocations: dict[str, int] = {}  # Per-model committed bytes
        self._lock = asyncio.Lock()
        self._load_semaphore = asyncio.Semaphore(1)  # Serialize GPU I/O

        logger.info(
            "VRAMManager initialized: total=%dMB, safety_margin=%dMB "
            "(unified max(%.0f%%, %.1fGB headroom, %.1fGB hw)), non_ollama_reserve=%dMB",
            total_vram_bytes // (1024 * 1024),
            self._safety_margin // (1024 * 1024),
            safety_margin_pct,
            headroom_gb,
            self._hardware_margin_gb,
            self._non_ollama_reserve_bytes // (1024 * 1024),
        )

    def set_total(self, total_vram_bytes: int) -> None:
        """Take over the card's real size, where start-up could only assume one."""
        logger.info(
            "VRAM ledger: the card's size is now known (%d MB, assumed %d MB)",
            total_vram_bytes // (1024 * 1024), self._total // (1024 * 1024),
        )
        self._total = total_vram_bytes

    @property
    def hardware_gate_blind(self) -> bool:
        """Read-only flag: the cold-swap hardware gate has degraded to blind.

        Set ``True`` after ``hardware_gate_miss_degrade_after`` consecutive
        cold-swap nvidia-smi misses (the physical gate has stopped fail-closing
        and handed the floor to the sensor-independent swap-velocity brake).
        Reset to ``False`` the moment a plausible reading returns. The scheduler
        reads this and forwards it to ``SwapBrake.set_hw_degraded`` (later task);
        this module never imports the brake.
        """
        return self._hardware_gate_blind

    @property
    def available_vram(self) -> int:
        """Available VRAM after allocations, reservations, margins, and reserve.

        Single unified margin (no stacking) plus the non-Ollama reserve
        (compositor/framebuffer VRAM held outside Ollama) subtracted from the
        usable budget (F5).
        """
        return max(
            0,
            self._total
            - self._safety_margin
            - self._non_ollama_reserve_bytes
            - self._allocated
            - self._reserved,
        )

    def available_without(self, models: Iterable[str]) -> int:
        """What :attr:`available_vram` would be with these models unloaded.

        Not floored at zero, so that a caller can tell how far over it would be.
        """
        freed = sum(self._model_allocations.get(model, 0) for model in models)
        return (
            self._total - self._safety_margin - self._non_ollama_reserve_bytes
            - self._allocated - self._reserved + freed
        )

    @property
    def allocated_bytes(self) -> int:
        return self._allocated

    @property
    def reserved_bytes(self) -> int:
        return self._reserved

    def _register_cold_swap_reading(self, miss: bool) -> str:
        """Update miss streak + blind flag for a COLD-SWAP reading (sync).

        A miss is no figure at all. A low figure is an answer, not a miss: it may
        lag an unload for a moment, and the next try then reads it again, but
        while it stands there is no room (ADR-014).

        Returns one of:
          ``"ok"``       — a reading (or fail-mode "open"); proceed,
                           hardware verdict applies.
          ``"block"``    — transient miss; fail CLOSED (refuse the swap).
          ``"degraded"`` — K-th consecutive miss; STOP fail-closing, hand the
                           floor to the velocity brake (admit).
        """
        if not miss:
            # Gate recovered: reset streak + blind flag.
            if self._hw_miss_streak or self._hardware_gate_blind:
                logger.info(
                    "hardware VRAM gate recovered after %d miss(es) — resuming "
                    "fail-closed cold-swap protection",
                    self._hw_miss_streak,
                )
            self._hw_miss_streak = 0
            self._hardware_gate_blind = False
            return "ok"

        # Operator opted out of fail-closed behavior entirely.
        if self._fail_mode == "open":
            return "ok"

        self._hw_miss_streak += 1
        if self._hw_miss_streak >= self._miss_degrade_after:
            self._mark_gate_blind(
                f"nvidia-smi gave no free-VRAM figure for {self._hw_miss_streak} "
                "cold swaps in a row"
            )
            return "degraded"
        return "block"

    def _mark_gate_blind(self, why: str) -> None:
        """Hand the floor to the swap-velocity brake, loudly, once per episode."""
        if self._hardware_gate_blind:
            return
        logger.error(
            "================ DEGRADED: hardware VRAM gate blind "
            "================\n"
            "%s — STOPPING fail-closed and handing the floor to the "
            "sensor-independent swap-velocity brake. The physical VRAM gate is "
            "now best-effort only.", why,
        )
        record_hardware_gate_blind()
        self._hardware_gate_blind = True

    def _refuse_or_go_blind(self, model: str) -> bool:
        """Decide a cold swap that got no free-VRAM figure (ADR-014).

        Raises :class:`GPUUnreadableError` when the card can't be read, so the
        caller retries instead of freeing memory. Returns ``True`` when an
        operator chose to run blind: the swap goes ahead at once and the brake is
        told. Returns ``False`` when the reading did not fail (a host that has
        none to give), or the fail mode is ``open``; the miss counter then rules
        as before.
        """
        cause = unreadable_cause()
        if cause is None or self._fail_mode == "open":
            return False
        if not blind_override_active():
            raise GPUUnreadableError(
                f"{GPU_UNREADABLE_PREFIX}: {cause}; not loading '{model}' blind"
            )
        self._mark_gate_blind("An operator resumed scheduling while the GPU can't be read")
        return True

    async def reserve(
        self,
        model: str,
        vram_bytes: int,
        ttl: float = 120.0,
        is_swap: bool = False,
    ) -> VRAMReservation:
        """Atomically reserve VRAM for a pending model load.

        This is the critical section -- NO await points between check and deduction.
        The Lock is defense-in-depth (asyncio cooperative scheduling already makes
        synchronous code between await points atomic).

        The nvidia-smi hardware backstop is queried BEFORE the lock so the await
        never enters the atomic critical section; its verdict is evaluated inside
        the lock.

        Parameters
        ----------
        is_swap : bool
            ``True`` marks the COLD-SWAP path (F5): a transient nvidia-smi miss
            fails CLOSED (blind on the dangerous path = stop), but after
            ``hardware_gate_miss_degrade_after`` consecutive misses the gate
            degrades to blind (``hardware_gate_blind`` set, loud banner, blind
            counter) and admits — handing the floor to the velocity brake so a
            permanent sensor outage cannot become a permanent swap outage.
            Steady-state reserves (``is_swap=False``) fail OPEN as before.

        Raises
        ------
        ValueError
            If insufficient VRAM (logical ledger), nvidia-smi reports
            insufficient free VRAM (hardware backstop), or a cold-swap read is
            blind on a transient miss.
        """
        margin_gb = self._hardware_margin_gb
        hw_ok, free_gb = await _hardware_admits(vram_bytes, margin_gb)
        miss = free_gb is None
        blind = free_gb is None and is_swap and self._refuse_or_go_blind(model)
        async with self._lock:
            # Reclaim runs INSIDE the lock so reclaim+check+deduct
            # is atomic against concurrent reservers. Outside the
            # lock, two coroutines could both observe and free the
            # same expired reservation, double-decrementing
            # self._reserved and inflating available_vram beyond
            # the budget — potentially approving an over-budget
            # load, which BASTION exists to prevent.
            self._reclaim_expired_sync()  # No awaits inside this method.

            if vram_bytes > self.available_vram:
                raise ValueError(
                    f"Insufficient VRAM: need {vram_bytes // (1024*1024)}MB, "
                    f"available {self.available_vram // (1024*1024)}MB "
                    f"(allocated={self._allocated // (1024*1024)}MB, "
                    f"reserved={self._reserved // (1024*1024)}MB)"
                )

            # Hardware backstop — path-split fail mode (F5).
            if is_swap:
                decision = "degraded" if blind else self._register_cold_swap_reading(miss)
                if decision == "block":
                    raise NoVRAMFigureError(
                        f"nvidia-smi backstop BLIND on cold swap (transient miss "
                        f"{self._hw_miss_streak}/{self._miss_degrade_after}) — "
                        f"failing closed for model '{model}'"
                    )
                if not hw_ok:
                    raise ValueError(
                        f"nvidia-smi backstop: only {free_gb:.1f}GB free, need "
                        f"{vram_bytes / (1024 ** 3):.1f}GB + {margin_gb:.1f}GB "
                        f"margin for model '{model}'"
                    )
                # decision == "degraded" → admit (brake owns safety now).
            else:
                # Steady-state reserve: fail OPEN on a miss (hw_ok is then True);
                # only a reading that the backstop rejects blocks the load.
                if not hw_ok:
                    raise ValueError(
                        f"nvidia-smi backstop: only {free_gb:.1f}GB free, need "
                        f"{vram_bytes / (1024 ** 3):.1f}GB + {margin_gb:.1f}GB "
                        f"margin for model '{model}'"
                    )

            reservation = VRAMReservation(
                reservation_id=uuid.uuid4().hex[:12],
                model=model,
                vram_bytes=vram_bytes,
                ttl=ttl,
            )
            self._reserved += vram_bytes
            self._reservations[reservation.reservation_id] = reservation

            logger.info(
                "VRAM reserved: %s model=%s bytes=%dMB (available=%dMB)",
                reservation.reservation_id, model,
                vram_bytes // (1024*1024), self.available_vram // (1024*1024),
            )
            return reservation

    async def commit(self, reservation: VRAMReservation) -> None:
        """Move reservation from pending to allocated (model load succeeded)."""
        # Ollama's list from before the load does not name the model, so the next
        # reconcile() would take the new booking for a leftover and drop it.
        self._tracker.residency_cache.invalidate()
        async with self._lock:
            if reservation.reservation_id not in self._reservations:
                logger.warning("Commit for unknown reservation: %s", reservation.reservation_id)
                return
            self._reserved -= reservation.vram_bytes
            self._allocated += reservation.vram_bytes
            self._model_allocations[reservation.model] = (
                self._model_allocations.get(reservation.model, 0) + reservation.vram_bytes
            )
            reservation.committed = True
            del self._reservations[reservation.reservation_id]
            logger.info(
                "VRAM committed: %s model=%s bytes=%dMB",
                reservation.reservation_id, reservation.model,
                reservation.vram_bytes // (1024*1024),
            )

    async def release(self, reservation: VRAMReservation) -> None:
        """Release a reservation (model load failed or TTL expired)."""
        async with self._lock:
            if reservation.reservation_id not in self._reservations:
                if reservation.committed:
                    # Release committed allocation. Free what this model is
                    # ACTUALLY booked at, not what the reservation originally
                    # asked for: reconcile() may have trued the booking down to
                    # Ollama's measured size since commit, and subtracting the
                    # larger original from the total while the per-model entry
                    # floors at zero would drift _allocated below the truth.
                    model_alloc = self._model_allocations.get(reservation.model, 0)
                    freed_bytes = min(reservation.vram_bytes, model_alloc)
                    self._allocated = max(0, self._allocated - freed_bytes)
                    model_alloc = max(0, model_alloc - freed_bytes)
                    if model_alloc > 0:
                        self._model_allocations[reservation.model] = model_alloc
                    else:
                        self._model_allocations.pop(reservation.model, None)
                    logger.info(
                        "VRAM deallocated: %s model=%s bytes=%dMB",
                        reservation.reservation_id, reservation.model,
                        freed_bytes // (1024*1024),
                    )
                return
            self._reserved -= reservation.vram_bytes
            del self._reservations[reservation.reservation_id]
            logger.info(
                "VRAM released: %s model=%s bytes=%dMB",
                reservation.reservation_id, reservation.model,
                reservation.vram_bytes // (1024*1024),
            )

    def _reclaim_expired_sync(self) -> None:
        """Reclaim expired reservations (synchronous -- no awaits!)."""
        expired = [
            r for r in self._reservations.values() if r.expired
        ]
        for r in expired:
            self._reserved -= r.vram_bytes
            del self._reservations[r.reservation_id]
            logger.warning(
                "VRAM reservation expired: %s model=%s bytes=%dMB (TTL=%.0fs)",
                r.reservation_id, r.model, r.vram_bytes // (1024*1024), r.ttl,
            )

    async def release_model(self, model_name: str) -> int:
        """Release all VRAM allocated to a model (e.g., after explicit unload).

        Parameters
        ----------
        model_name : str
            Name of the model to release.

        Returns
        -------
        int
            Bytes freed.
        """
        async with self._lock:
            freed = self._model_allocations.pop(model_name, 0)
            self._allocated = max(0, self._allocated - freed)
            if freed:
                logger.info(
                    "VRAM deallocated for model '%s': %dMB freed (allocated now %dMB)",
                    model_name, freed // (1024 * 1024),
                    self._allocated // (1024 * 1024),
                )
            return freed

    async def reconcile(self, loaded_model_names: set[str] | None) -> int:
        """Reconcile ledger with actual Ollama state (bidirectional).

        Removes allocations for models Ollama no longer reports (auto-unload,
        failed load) AND imports resident models that entered VRAM without a
        BASTION swap (loaded before startup, or by a direct Ollama client), so
        the ledger stops under-counting actual residency. Per-model sizes for
        import are read from the residency cache (no extra ``/api/ps`` query);
        ``loaded_model_names`` remains the authoritative residency set.

        Parameters
        ----------
        loaded_model_names : set[str] | None
            Model names currently reported by Ollama /api/ps. ``None`` means
            tracker state is unknown (transient backend failure); the ledger
            is left untouched to prevent wiping per-model allocations during
            a brief outage.

        Returns
        -------
        int
            Total bytes freed by stale-removal (``0`` when state is unknown).
            Imports are logged and audited but not included in this count.
        """
        if loaded_model_names is None:
            return 0

        # Sizes for import — only fetched when there could be something to
        # import (an empty residency set can never import, so skip the lookup).
        sizes: dict[str, float] = {}
        if loaded_model_names:
            loaded_list = await self._tracker.residency_cache.get_resident_loaded_models()
            sizes = {m.name: m.vram_gb for m in (loaded_list or [])}

        async with self._lock:
            # Reclaim INSIDE the lock — same discipline as reserve() (C2 fix):
            # an unlocked reclaim can double-free against a concurrent locked
            # reclaimer, double-decrementing _reserved.
            self._reclaim_expired_sync()
            reserved_models = {r.model for r in self._reservations.values()}

            # Removal: drop allocations for models Ollama no longer reports.
            stale = [m for m in self._model_allocations if m not in loaded_model_names]
            freed_total = 0
            for model in stale:
                freed = self._model_allocations.pop(model)
                self._allocated = max(0, self._allocated - freed)
                freed_total += freed
                logger.warning(
                    "VRAM reconciliation: released stale allocation for '%s' "
                    "(%dMB) — model no longer in Ollama /api/ps",
                    model, freed // (1024 * 1024),
                )

            # Import: account for resident models not tracked via a BASTION swap.
            # True-up: correct a tracked model's booking to the size the tracker
            # gives for it now (VRAMTracker.get_loaded_models): Ollama's figure, but
            # never less than what is declared or what its file alone takes.
            imported: list[str] = []
            imported_total = 0
            trued_up: list[dict[str, Any]] = []
            for name in loaded_model_names:
                if name in reserved_models:
                    continue  # mid-reservation — commit() will account for it
                vram_gb = sizes.get(name)
                if vram_gb is None:
                    continue  # no size info — cannot book responsibly
                measured_bytes = int(vram_gb * (1024 ** 3))
                if measured_bytes <= 0:
                    continue

                tracked = self._model_allocations.get(name)
                if tracked is None:
                    # always_allowed models are imported like any other. The
                    # flag governs ADMISSION ("never refuse to load this
                    # model"), not accounting: a resident model holds its bytes
                    # regardless of its flag, and a ledger that omits them
                    # under-counts real residency — the over-commit direction.
                    self._model_allocations[name] = measured_bytes
                    self._allocated += measured_bytes
                    imported.append(name)
                    imported_total += measured_bytes
                    logger.warning(
                        "VRAM reconciliation: imported untracked resident '%s' "
                        "(%dMB) — present in Ollama /api/ps but not in ledger",
                        name, measured_bytes // (1024 * 1024),
                    )
                    continue

                # Tracked already: reconcile the booking against measurement.
                # The swap path books the DECLARED registry size because the
                # model is not resident yet and nothing better exists; once
                # Ollama reports what it really took, that estimate has been
                # superseded and holding onto it just wastes (or under-books)
                # budget for the lifetime of the residency.
                drift = measured_bytes - tracked
                if abs(drift) < VRAM_TRUE_UP_MIN_BYTES:
                    continue
                self._model_allocations[name] = measured_bytes
                self._allocated = max(0, self._allocated + drift)
                trued_up.append({
                    "model": name,
                    "booked_bytes": tracked,
                    "measured_bytes": measured_bytes,
                    "drift_bytes": drift,
                })
                logger.info(
                    "VRAM reconciliation: trued up '%s' %dMB -> %dMB "
                    "(%s by %dMB vs Ollama's measured size)",
                    name, tracked // (1024 * 1024),
                    measured_bytes // (1024 * 1024),
                    "under-booked" if drift > 0 else "over-booked",
                    abs(drift) // (1024 * 1024),
                )

            if freed_total:
                # NET-NEW Prometheus counter (spec 5.4): meter how often the
                # ledger drops a stale allocation. Label-less (model name is
                # unbounded); incremented by the number of models removed.
                record_vram_reconcile_stale(len(stale))
                audit.emit("vram_reconciliation", {
                    "stale_models": stale,
                    "freed_bytes": freed_total,
                    "allocated_after": self._allocated,
                    "loaded_models": list(loaded_model_names),
                })
            if imported_total:
                # NET-NEW Prometheus counter (spec 5.4): meter how often a
                # resident-but-untracked model is imported into the budget.
                record_vram_reconcile_import(len(imported))
                audit.emit("vram_import", {
                    "imported_models": imported,
                    "imported_bytes": imported_total,
                    "allocated_after": self._allocated,
                    "loaded_models": list(loaded_model_names),
                })
            if trued_up:
                # Audit only — the Prometheus metric set is schema-frozen, so a
                # correction this rare rides the audit trail rather than adding
                # a new series.
                audit.emit("vram_trueup", {
                    "models": trued_up,
                    "allocated_after": self._allocated,
                })
            return freed_total

    async def wait_for_vram_convergence(
        self, timeout: float = 5.0, interval: float = 0.25, at_least_gb: float | None = None,
    ) -> bool:
        """Poll VRAM until free memory stabilizes after unload.

        Ollama's scheduler doesn't free VRAM instantly. This polls nvidia-smi
        every ``interval`` seconds until the delta between consecutive reads is
        less than 1MB, or timeout is reached.

        ``at_least_gb`` is the free memory the unload should lead to. Two equal
        readings below it do not count: the figure is also steady before it has
        begun to move, and judging on it would unload a second model for nothing.

        Returns True if converged, False if timed out.
        """
        deadline = time.monotonic() + timeout
        last_free = await get_vram_free_gb()

        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            current_free = await get_vram_free_gb()
            if current_free is None or last_free is None:
                continue
            delta = abs(current_free - last_free)
            if delta < 0.001 and (at_least_gb is None or current_free >= at_least_gb):  # < 1MB
                logger.debug("VRAM converged: %.2fGB free (delta=%.4fGB)", current_free, delta)
                return True
            last_free = current_free

        logger.warning("VRAM convergence timed out after %.1fs", timeout)
        return False

    async def status(self) -> dict:
        """Return ledger status for monitoring."""
        async with self._lock:
            self._reclaim_expired_sync()  # Clean up on every status poll
            return self._status_snapshot_locked()

    def _status_snapshot_locked(self) -> dict:
        """Build the status dict. Caller must hold ``self._lock``."""
        return {
            "total_bytes": self._total,
            "safety_margin_bytes": self._safety_margin,
            "allocated_bytes": self._allocated,
            "reserved_bytes": self._reserved,
            "available_bytes": self.available_vram,
            "active_reservations": len(self._reservations),
            "model_allocations": {
                model: bytes_val
                for model, bytes_val in self._model_allocations.items()
            },
            "reservations": [
                {
                    "id": r.reservation_id,
                    "model": r.model,
                    "vram_bytes": r.vram_bytes,
                    "age_seconds": round(time.monotonic() - r.created_at, 1),
                    "committed": r.committed,
                }
                for r in self._reservations.values()
            ],
        }
