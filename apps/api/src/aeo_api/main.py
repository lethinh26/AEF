from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aeo_platform.config import get_settings
from aeo_platform.db import get_session_factory
from aeo_platform.logging import configure_logging
from aeo_platform.provider_secrets import build_mounted_probe_runner
from aeo_platform.world_event_installation import load_world_ingress
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from aeo_api.routes.goals import router as goals_router
from aeo_api.routes.governance import router as governance_router
from aeo_api.routes.health import router as health_router
from aeo_api.routes.missions import router as missions_router
from aeo_api.routes.opportunities import router as opportunities_router
from aeo_api.routes.overview import router as overview_router
from aeo_api.routes.portfolio import router as portfolio_router
from aeo_api.routes.providers import router as providers_router
from aeo_api.routes.sources import router as sources_router
from aeo_api.routes.world import router as world_router
from aeo_api.routes.world_events import router as world_events_router


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    if settings.provider_manifest_name:
        application.state.provider_probe_runner = build_mounted_probe_runner(
            get_session_factory(), settings.provider_manifest_name
        )
    if settings.world_event_manifest_name:
        application.state.world_event_ingress_registry = load_world_ingress(
            settings.world_event_manifest_name
        )
    try:
        yield
    finally:
        application.state.world_event_ingress_registry = None


def create_app() -> FastAPI:
    settings = get_settings()
    application = FastAPI(
        title="AEO API",
        summary="Control and intelligence API for the Autonomous Engineering Organization.",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "If-Match",
            "X-AEO-Tenant",
        ],
        expose_headers=["ETag", "Idempotency-Replayed"],
    )
    application.include_router(health_router)
    application.include_router(overview_router)
    application.include_router(sources_router)
    application.include_router(opportunities_router)
    application.include_router(world_router)
    application.include_router(world_events_router)
    application.include_router(goals_router)
    application.include_router(missions_router)
    application.include_router(governance_router)
    application.include_router(portfolio_router)
    application.include_router(providers_router)
    return application


app = create_app()
