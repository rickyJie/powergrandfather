from __future__ import annotations

import asyncio

import httpx
from csm.modules.resource_monitor import ResourceMonitorService


def _capacity() -> dict:
    return {
        "success": True,
        "data": {
            "cpu_total": "100",
            "gpu_total": "10",
            "4090_cpu_total": "50",
            "4090_gpu_total": "5",
            "l20_cpu_total": "30",
            "l20_gpu_total": "3",
            "h20_cpu_total": "15",
            "h20_gpu_total": "2",
            "killable_cpu_cpu_total": "5",
        },
        "metadata": {"timestamp": "2026-08-28T00:00:00"},
    }


def _summary() -> dict:
    return {
        "success": True,
        "machine_type_stats": {
            "4090": {
                "cpu_limit_total": 20,
                "cpu_usage_total": 7.5,
                "gpu_limit_total": 3,
                "gpu_usage_total": 2.25,
                "killable_pod_cpu_limit_total": 2,
            },
            "l20": {
                "cpu_limit_total": 10,
                "cpu_usage_total": 4,
                "gpu_limit_total": 1,
                "gpu_usage_total": 0.5,
            },
            "h20": {
                "cpu_limit_total": 5,
                "cpu_usage_total": 1,
                "gpu_limit_total": 1,
                "gpu_usage_total": 0.75,
            },
            "killable_cpu": {
                "cpu_limit_total": 2,
                "cpu_usage_total": 0.5,
            },
        },
        "metadata": {"timestamp": "2026-08-28T00:00:01"},
    }


def _mine() -> dict:
    return {
        "success": True,
        "data": {
            "pod_count": 2,
            "cpu_usage_total": 2.5,
            "cpu_limits_total": 8,
            "gpu_usage_total": 0.75,
            "gpu_limits_total": 1,
            "4090_cpu_usage_total": 2.5,
            "4090_cpu_limits_total": 8,
            "4090_gpu_usage_total": 0.75,
            "4090_gpu_limits_total": 1,
        },
        "metadata": {"timestamp": "2026-08-28T00:00:02"},
    }


async def test_resource_snapshot_is_split_by_pool_and_aggregated():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cluster/capacity"):
            return httpx.Response(200, json=_capacity())
        if request.url.path.endswith("/stats/summary"):
            return httpx.Response(200, json=_summary())
        if request.url.path.endswith("/namespace/ws-test"):
            return httpx.Response(200, json=_mine())
        return httpx.Response(404, json={"success": False})

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        transport=httpx.MockTransport(handler),
    )
    snapshot = await service.current()

    assert snapshot["totals"]["cpu"] == {
        "total": 100.0,
        "allocated": 37.0,
        "unallocated": 63.0,
        "used_now": 13.0,
        "reclaimable": 2.0,
    }
    assert snapshot["totals"]["gpu"]["unallocated"] == 5.0
    assert snapshot["pools"]["4090"]["gpu"]["unallocated"] == 2.0
    assert snapshot["pools"]["l20"]["gpu"]["unallocated"] == 2.0
    assert snapshot["pools"]["h20"]["gpu"]["unallocated"] == 1.0
    assert snapshot["pools"]["killable_cpu"]["gpu"] is None
    assert snapshot["mine"]["totals"]["cpu"] == {
        "used_now": 2.5,
        "allocated": 8.0,
    }
    assert snapshot["mine"]["by_pool"]["4090"]["gpu"] == {
        "used_now": 0.75,
        "allocated": 1.0,
    }


async def test_zeroed_cluster_aggregate_falls_back_to_the_pool_sum():
    """The live monitor returns `cpu_total: "0"` while the pools are populated.

    Verified against production on 2026-09-20: `gpu_total` was correct (408,
    exactly the pool sum) but `cpu_total` was "0" next to per-pool totals of
    5012 / 2896 / 900.  Taken verbatim that made the widget's headline "CPU
    余" chip read 0 while every row under it showed thousands.
    """
    capacity = _capacity()
    capacity["data"]["cpu_total"] = "0"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cluster/capacity"):
            return httpx.Response(200, json=capacity)
        if request.url.path.endswith("/stats/summary"):
            return httpx.Response(200, json=_summary())
        return httpx.Response(200, json=_mine())

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        transport=httpx.MockTransport(handler),
    )
    snapshot = await service.current()

    # 50 + 30 + 15 + 5, i.e. the four pool totals rather than the zero.
    assert snapshot["totals"]["cpu"]["total"] == 100.0
    assert snapshot["totals"]["cpu"]["unallocated"] == 63.0
    # A *larger* aggregate still wins — a cluster may hold machine types
    # outside POOL_KEYS, and those must not be silently dropped.
    assert snapshot["totals"]["gpu"]["total"] == 10.0


async def test_missing_personal_namespace_means_zero_not_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cluster/capacity"):
            return httpx.Response(200, json=_capacity())
        if request.url.path.endswith("/stats/summary"):
            return httpx.Response(200, json=_summary())
        return httpx.Response(404, json={"success": False, "error": "not found"})

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        transport=httpx.MockTransport(handler),
    )
    snapshot = await service.current()

    assert snapshot["mine"]["active"] is False
    assert snapshot["mine"]["pod_count"] == 0
    assert snapshot["mine"]["totals"]["cpu"]["used_now"] == 0
    assert snapshot["mine"]["totals"]["gpu"]["allocated"] == 0


async def test_refresh_failure_serves_last_snapshot_as_stale():
    failing = False

    def handler(request: httpx.Request) -> httpx.Response:
        if failing:
            return httpx.Response(502, json={"error": "upstream down"})
        if request.url.path.endswith("/cluster/capacity"):
            return httpx.Response(200, json=_capacity())
        if request.url.path.endswith("/stats/summary"):
            return httpx.Response(200, json=_summary())
        return httpx.Response(200, json=_mine())

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        cache_ttl_sec=0,
        transport=httpx.MockTransport(handler),
    )
    fresh = await service.current()
    failing = True
    stale = await service.current()

    assert fresh["stale"] is False
    assert stale["stale"] is True
    assert stale["totals"] == fresh["totals"]
    assert "502" in stale["refresh_error"]


async def test_ttl_cache_collapses_repeated_polls():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path.endswith("/cluster/capacity"):
            return httpx.Response(200, json=_capacity())
        if request.url.path.endswith("/stats/summary"):
            return httpx.Response(200, json=_summary())
        return httpx.Response(200, json=_mine())

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        cache_ttl_sec=60,
        transport=httpx.MockTransport(handler),
    )
    await service.current()
    await service.current()

    assert calls == 3


async def test_concurrent_callers_collapse_into_one_refresh_even_at_zero_ttl():
    """Collapsing duplicate work is not the same question as cache freshness.

    Routing the post-lock check through the TTL tied the two together, so at
    `cache_ttl_sec=0` every waiter woke to a cache that is by definition never
    fresh and ran its own refresh — measured at 8 callers → 8 refreshes (24
    upstream requests).  A snapshot fetched *after* a call started is a valid
    answer to it no matter what the TTL says.  This is what makes it safe to
    set the TTL below the clients' poll interval.
    """
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path.endswith("/cluster/capacity"):
            return httpx.Response(200, json=_capacity())
        if request.url.path.endswith("/stats/summary"):
            return httpx.Response(200, json=_summary())
        return httpx.Response(200, json=_mine())

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        cache_ttl_sec=0,
        transport=httpx.MockTransport(handler),
    )
    results = await asyncio.gather(*[service.current() for _ in range(8)])

    # One refresh fans out to the three endpoints, and nothing more.
    assert calls == 3
    assert all(r["totals"] == results[0]["totals"] for r in results)


async def test_failed_refresh_stops_hitting_upstream_for_its_cooldown():
    """An unreachable monitor must not cost a full timeout on every poll.

    Both clients poll `/current` every 15s through the SSH tunnel, where a
    request left waiting holds a connection the rest of the UI needs (see
    CLAUDE.md on keep-alive and parallel polls).  Without the cooldown, a dead
    upstream turns each tick into `timeout_sec` of occupied tunnel.
    """
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("no route to host", request=request)

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        cache_ttl_sec=0,
        failure_cooldown_sec=60,
        transport=httpx.MockTransport(handler),
    )
    for _ in range(3):
        try:
            await service.current()
        except Exception as exc:  # ResourceMonitorError, re-raised each time
            assert "no route to host" in str(exc)
        else:
            raise AssertionError("expected the failure to surface")

    # One attempt fans out to three endpoints; the two polls behind it are
    # answered from the remembered failure without touching the network.
    assert calls == 3


async def test_cooldown_serves_stale_without_a_second_upstream_attempt():
    failing = False
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if failing:
            return httpx.Response(502, json={"error": "upstream down"})
        if request.url.path.endswith("/cluster/capacity"):
            return httpx.Response(200, json=_capacity())
        if request.url.path.endswith("/stats/summary"):
            return httpx.Response(200, json=_summary())
        return httpx.Response(200, json=_mine())

    service = ResourceMonitorService(
        base_url="https://monitor.test/api",
        namespace="ws-test",
        cache_ttl_sec=0,
        failure_cooldown_sec=60,
        transport=httpx.MockTransport(handler),
    )
    await service.current()
    failing = True
    first_stale = await service.current()
    calls_after_failure = calls
    second_stale = await service.current()

    assert first_stale["stale"] is True
    assert second_stale["stale"] is True
    # The still-useful last snapshot keeps being served, but the upstream is
    # left alone until the cooldown expires.
    assert second_stale["totals"] == first_stale["totals"]
    assert calls == calls_after_failure
