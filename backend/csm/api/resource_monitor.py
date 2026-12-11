"""Compact, read-only cluster resource endpoint for PGF clients."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from csm.config import settings
from csm.modules.resource_monitor import ResourceMonitorError, ResourceMonitorService

router = APIRouter(prefix="/api/resource-monitor", tags=["resource-monitor"])


def _service(request: Request) -> ResourceMonitorService:
    # Tests and specialised deployments may inject their own service.  Normal
    # production requests lazily create exactly one process-local cached
    # service; no background task or shutdown hook is required because each
    # refresh owns and closes its short-lived httpx client.
    service = getattr(request.app.state, "resource_monitor_service", None)
    if service is None:
        service = ResourceMonitorService(
            base_url=settings.resource_monitor_url,
            namespace=settings.resource_monitor_namespace,
            cache_ttl_sec=settings.resource_monitor_cache_sec,
            timeout_sec=settings.resource_monitor_timeout_sec,
        )
        request.app.state.resource_monitor_service = service
    return service


@router.get("/current")
async def get_current_resources(request: Request) -> dict:
    try:
        return await _service(request).current()
    except ResourceMonitorError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
