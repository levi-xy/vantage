"""HTTP API v1 (AGENTS.md Contract 3)."""

from fastapi import APIRouter

from app.api import (
    about,
    alerts,
    api_tokens,
    audit,
    auth,
    channels,
    dashboards,
    discovery,
    external,
    instances,
    integrations,
    maps,
    network_settings,
    prometheus_settings,
    query,
    settings,
    users,
    ws,
)

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(about.router)
api_router.include_router(alerts.router)
api_router.include_router(api_tokens.router)
api_router.include_router(auth.router)
api_router.include_router(audit.router)
api_router.include_router(channels.router)
api_router.include_router(dashboards.router)
api_router.include_router(discovery.router)
api_router.include_router(external.router)
api_router.include_router(integrations.router)
api_router.include_router(instances.router)
api_router.include_router(maps.router)
api_router.include_router(network_settings.router)
api_router.include_router(prometheus_settings.router)
api_router.include_router(query.router)
api_router.include_router(settings.router)
api_router.include_router(users.router)
api_router.include_router(ws.router)

__all__ = ["api_router"]
