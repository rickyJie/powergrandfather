"""Fetch and compact the current cluster resource snapshot.

Only three fixed, read-only endpoints are called.  The service deliberately
does not expose a generic upstream proxy: PGF clients receive aggregate
cluster capacity plus the configured user's own namespace data, never the
full namespace / pod list.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

POOL_KEYS = ("4090", "l20", "h20", "killable_cpu")
GPU_POOL_KEYS = ("4090", "l20", "h20")


class ResourceMonitorError(RuntimeError):
    """The upstream monitor could not produce an initial snapshot."""


def _number(value: Any) -> float:
    """Tolerantly convert the monitor's mixed numeric/string fields."""
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ResourceMonitorError(f"resource monitor returned invalid {label}")
    return value


def _cluster_metric(
    *,
    total: float,
    allocated: float,
    used_now: float,
    reclaimable: float = 0.0,
) -> dict[str, float]:
    return {
        "total": total,
        "allocated": allocated,
        # Upstream calls `limit_total` the requested/allocated amount.  This
        # is schedulable headroom, unlike `usage_total` (GPU usage is a
        # fractional utilisation-equivalent value, not a free-card count).
        "unallocated": max(0.0, total - allocated),
        "used_now": used_now,
        "reclaimable": reclaimable,
    }


def _mine_metric(*, used_now: float, allocated: float) -> dict[str, float]:
    return {"used_now": used_now, "allocated": allocated}


class ResourceMonitorService:
    """Small in-memory TTL cache around the monitor read APIs.

    A single lock collapses simultaneous desktop/mobile polls into one
    upstream refresh — see `current()`, where that collapse is deliberately
    independent of the TTL, which is what lets the TTL be set well below the
    clients' poll interval.  (It has to be: at equal periods a poll lands at a
    random phase inside the cache window and eats half of it, which measured
    as ~7.5s of the end-to-end latency for nothing.)  If a refresh fails after
    at least one success, callers receive the last snapshot with
    ``stale=true`` instead of losing the whole PGF header.  The monitor is on
    the internal network, so ``trust_env=False`` intentionally prevents a
    user's Claude/Codex localhost proxy from hijacking these requests.

    A failed refresh also starts a cooldown during which no upstream call is
    attempted at all.  Without it an unreachable monitor costs a full
    ``timeout_sec`` on *every* poll, and both clients poll this endpoint every
    15s from behind the SSH tunnel — where a request that sits waiting is a
    request holding a connection the rest of the UI needs.  See the
    keep-alive / parallel-poll notes in CLAUDE.md.
    """

    def __init__(
        self,
        *,
        base_url: str,
        namespace: str,
        cache_ttl_sec: float = 15.0,
        timeout_sec: float = 8.0,
        failure_cooldown_sec: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._namespace = namespace.strip()
        self._cache_ttl_sec = max(0.0, cache_ttl_sec)
        self._timeout_sec = max(0.1, timeout_sec)
        # Long enough that a 15s poll cannot retry every tick, short enough
        # that the widget recovers on its own once the monitor comes back.
        self._failure_cooldown_sec = (
            max(self._cache_ttl_sec, 30.0)
            if failure_cooldown_sec is None
            else max(0.0, failure_cooldown_sec)
        )
        self._transport = transport
        self._lock = asyncio.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_at_monotonic = 0.0
        self._last_failure: Exception | None = None
        self._failed_at_monotonic = 0.0

    def _fresh_cached(self) -> dict[str, Any] | None:
        if self._cached is None:
            return None
        if time.monotonic() - self._cached_at_monotonic >= self._cache_ttl_sec:
            return None
        return copy.deepcopy(self._cached)

    def _cooling_down(self) -> Exception | None:
        """The remembered failure while its cooldown is still running."""
        if self._last_failure is None:
            return None
        if time.monotonic() - self._failed_at_monotonic >= self._failure_cooldown_sec:
            return None
        return self._last_failure

    def _after_failure(self, exc: Exception, *, attempted: bool) -> dict[str, Any]:
        """Serve the last good snapshot, or raise if there never was one."""
        if self._cached is not None:
            stale = copy.deepcopy(self._cached)
            stale["stale"] = True
            stale["refresh_error"] = str(exc)
            if attempted:
                log.warning(
                    "resource monitor refresh failed; serving stale snapshot: %s", exc
                )
            return stale
        if isinstance(exc, ResourceMonitorError):
            raise exc
        raise ResourceMonitorError(f"resource monitor unavailable: {exc}") from exc

    async def current(self) -> dict[str, Any]:
        cached = self._fresh_cached()
        if cached is not None:
            return cached

        entered_at = time.monotonic()
        async with self._lock:
            # Single-flight, and deliberately NOT expressed as a TTL check.
            # Caching asks "are these numbers still new enough"; collapsing
            # asks "did someone already do my work" — and a snapshot fetched
            # AFTER this call started is a valid answer to it whatever the TTL
            # says. Routing this through `_fresh_cached()` tied the two
            # together, so at `cache_ttl_sec=0` every waiter woke up, saw a
            # cache that is by definition never fresh, and ran its own
            # refresh: 8 concurrent callers measured 8 upstream refreshes.
            if self._cached is not None and self._cached_at_monotonic >= entered_at:
                return copy.deepcopy(self._cached)
            cached = self._fresh_cached()
            if cached is not None:
                return cached
            cooling = self._cooling_down()
            if cooling is not None:
                return self._after_failure(cooling, attempted=False)
            try:
                snapshot = await self._refresh()
            except Exception as exc:
                self._last_failure = exc
                self._failed_at_monotonic = time.monotonic()
                return self._after_failure(exc, attempted=True)

            self._last_failure = None
            self._cached = snapshot
            self._cached_at_monotonic = time.monotonic()
            return copy.deepcopy(snapshot)

    async def _refresh(self) -> dict[str, Any]:
        if not self._base_url:
            raise ResourceMonitorError("resource monitor URL is not configured")
        if not self._namespace:
            raise ResourceMonitorError("resource monitor namespace is not configured")

        timeout = httpx.Timeout(self._timeout_sec, connect=min(4.0, self._timeout_sec))
        async with httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            follow_redirects=True,
            trust_env=False,
            transport=self._transport,
        ) as client:
            capacity_response, summary_response, mine_response = await asyncio.gather(
                client.get("/cluster/capacity"),
                client.get("/stats/summary"),
                client.get(f"/namespace/{quote(self._namespace, safe='')}"),
            )

        capacity_response.raise_for_status()
        summary_response.raise_for_status()
        if mine_response.status_code != 404:
            mine_response.raise_for_status()

        capacity_body = _mapping(capacity_response.json(), "capacity response")
        summary_body = _mapping(summary_response.json(), "summary response")
        capacity = _mapping(capacity_body.get("data"), "capacity data")
        stats = _mapping(summary_body.get("machine_type_stats"), "summary data")

        mine_active = mine_response.status_code == 200
        mine_body = _mapping(mine_response.json(), "namespace response")
        mine = (
            _mapping(mine_body.get("data"), "namespace data")
            if mine_active
            else {}
        )

        pools: dict[str, dict[str, Any]] = {}
        mine_by_pool: dict[str, dict[str, Any]] = {}
        for key in POOL_KEYS:
            pool_stats = _mapping(stats.get(key, {}), f"{key} summary")
            cpu = _cluster_metric(
                total=_number(capacity.get(f"{key}_cpu_total")),
                allocated=_number(pool_stats.get("cpu_limit_total")),
                used_now=_number(pool_stats.get("cpu_usage_total")),
                reclaimable=_number(pool_stats.get("killable_pod_cpu_limit_total")),
            )
            gpu: dict[str, float] | None = None
            if key in GPU_POOL_KEYS:
                gpu = _cluster_metric(
                    total=_number(capacity.get(f"{key}_gpu_total")),
                    allocated=_number(pool_stats.get("gpu_limit_total")),
                    used_now=_number(pool_stats.get("gpu_usage_total")),
                    reclaimable=_number(pool_stats.get("killable_pod_gpu_limit_total")),
                )
            pools[key] = {"cpu": cpu, "gpu": gpu}

            mine_cpu = _mine_metric(
                used_now=_number(mine.get(f"{key}_cpu_usage_total")),
                allocated=_number(mine.get(f"{key}_cpu_limits_total")),
            )
            mine_gpu = None
            if key in GPU_POOL_KEYS:
                mine_gpu = _mine_metric(
                    used_now=_number(mine.get(f"{key}_gpu_usage_total")),
                    allocated=_number(mine.get(f"{key}_gpu_limits_total")),
                )
            mine_by_pool[key] = {"cpu": mine_cpu, "gpu": mine_gpu}

        # The cluster-wide aggregates are not reliably populated upstream: on
        # 2026-09-20 `cpu_total` came back "0" while the four per-pool totals
        # summed to 8808, which would have made the widget's headline "CPU 余"
        # chip read 0 next to per-pool rows in the thousands.  (`gpu_total`
        # was correct that same call — 408, exactly the pool sum.)  Pools are
        # subsets of the cluster, so the aggregate can never legitimately be
        # smaller than their sum: take whichever is larger, which falls back
        # to the pools when the aggregate is zeroed and still reports the true
        # size of a cluster holding machine types outside POOL_KEYS.
        cpu_pool_total = sum(pool["cpu"]["total"] for pool in pools.values())
        gpu_pool_total = sum(
            pool["gpu"]["total"] for pool in pools.values() if pool["gpu"] is not None
        )
        cpu_total = max(_number(capacity.get("cpu_total")), cpu_pool_total)
        gpu_total = max(_number(capacity.get("gpu_total")), gpu_pool_total)
        cpu_allocated = sum(pool["cpu"]["allocated"] for pool in pools.values())
        cpu_used = sum(pool["cpu"]["used_now"] for pool in pools.values())
        cpu_reclaimable = sum(pool["cpu"]["reclaimable"] for pool in pools.values())
        gpu_allocated = sum(
            pool["gpu"]["allocated"] for pool in pools.values() if pool["gpu"] is not None
        )
        gpu_used = sum(
            pool["gpu"]["used_now"] for pool in pools.values() if pool["gpu"] is not None
        )
        gpu_reclaimable = sum(
            pool["gpu"]["reclaimable"] for pool in pools.values() if pool["gpu"] is not None
        )

        capacity_meta = _mapping(capacity_body.get("metadata", {}), "capacity metadata")
        summary_meta = _mapping(summary_body.get("metadata", {}), "summary metadata")
        mine_meta = _mapping(mine_body.get("metadata", {}), "namespace metadata")

        return {
            "totals": {
                "cpu": _cluster_metric(
                    total=cpu_total,
                    allocated=cpu_allocated,
                    used_now=cpu_used,
                    reclaimable=cpu_reclaimable,
                ),
                "gpu": _cluster_metric(
                    total=gpu_total,
                    allocated=gpu_allocated,
                    used_now=gpu_used,
                    reclaimable=gpu_reclaimable,
                ),
            },
            "pools": pools,
            "mine": {
                "namespace": self._namespace,
                "active": mine_active,
                "pod_count": int(_number(mine.get("pod_count"))),
                "totals": {
                    "cpu": _mine_metric(
                        used_now=_number(mine.get("cpu_usage_total")),
                        allocated=_number(mine.get("cpu_limits_total")),
                    ),
                    "gpu": _mine_metric(
                        used_now=_number(mine.get("gpu_usage_total")),
                        allocated=_number(mine.get("gpu_limits_total")),
                    ),
                },
                "by_pool": mine_by_pool,
            },
            "source_timestamps": {
                "capacity": capacity_meta.get("timestamp"),
                "summary": summary_meta.get("timestamp"),
                "mine": mine_meta.get("timestamp"),
            },
            "fetched_at": datetime.now(UTC).isoformat(),
            "stale": False,
            "refresh_error": None,
        }
