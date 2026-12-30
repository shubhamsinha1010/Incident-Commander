"""FastAPI application factory.

Uses the factory pattern (create_app) so tests can create isolated app
instances without starting a real server.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from api.middleware.logging import RequestLoggingMiddleware
from api.routes import health, incidents, webhooks
from api.runtime import clear_runtime_graph, set_runtime_graph
from incident_commander.core.config import get_settings
from incident_commander.core.logging import configure_logging, get_logger
from incident_commander.graphs.supervisor import build_graph
from incident_commander.services.checkpointer import (
    get_async_checkpointer,
    get_async_store,
)
from incident_commander.services.memory_store import reset_store, set_store
from incident_commander.services.tracing import configure_tracing

logger = get_logger(__name__)


async def _escalate_stalled_forever() -> None:
    while True:
        try:
            await incidents.escalate_stalled()
        except Exception:
            logger.exception("app.sweep_failed")  # try again next minute
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    configure_tracing()

    async with AsyncExitStack() as stack:
        store = await stack.enter_async_context(get_async_store())
        set_store(store)
        stack.callback(reset_store)
        if settings.postgres_enabled:
            # Compile a second graph against durable storage so paused approvals
            # survive restarts and any replica can resume any incident thread.
            checkpointer = await stack.enter_async_context(get_async_checkpointer())
            set_runtime_graph(build_graph(checkpointer=checkpointer, store=store))
            sweep = asyncio.create_task(_escalate_stalled_forever())
            stack.callback(sweep.cancel)
            logger.info("app.graph_backend", backend="postgres", durable=True)
        else:
            logger.info("app.graph_backend", backend="memory", durable=False)

        logger.info(
            "app.startup",
            environment=settings.environment,
            checkpoint_backend=settings.checkpoint_backend,
            llm_provider=settings.llm_provider,
            tracing=settings.langchain_tracing_v2,
        )
        try:
            yield
        finally:
            clear_runtime_graph()

    logger.info("app.shutdown")


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="Incident Commander",
        description=(
            "SRE multi-agent copilot built on LangGraph, with simulated backends. "
            "Investigates alerts, diagnoses root cause, and executes approved remediations."
        ),
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    # Middleware
    app.add_middleware(RequestLoggingMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if not settings.is_production else [],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Routers
    app.include_router(health.router)
    app.include_router(incidents.router, prefix="/api/v1")
    app.include_router(webhooks.router, prefix="/api/v1")

    # Serve frontend demo at /ui
    frontend_dir = Path(__file__).parent.parent / "frontend"
    if frontend_dir.exists():
        app.mount("/ui", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")

    return app


app = create_app()
