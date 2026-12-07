from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.db import dispose_engine, init_engine
from app.core.errors import register_error_handlers
from app.core.observability import RequestContextMiddleware
from app.core.redis import close_redis, init_redis
from app.routers import agent, agent_admin, auth, fraud, health, metrics, payments, reconciliation, refunds, routing, webhooks


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_engine()
    init_redis()
    yield
    await close_redis()
    await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="NexPay API (FastAPI)", version="0.1.0", lifespan=lifespan)

    if settings.frontend_url:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[settings.frontend_url],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)

    app.include_router(health.router)
    app.include_router(auth.router)
    for r in (payments, refunds, reconciliation, webhooks, metrics):  # Step 4: reads
        app.include_router(r.router)
    app.include_router(agent.router)          # /v1/agent/*: the MCP server's backend (agent keys)
    app.include_router(agent_admin.router)    # keys, refund approvals, audit log (merchant JWT)
    app.include_router(routing.router)        # versioned gateway weights (Alembic 0004)
    app.include_router(fraud.router)          # fraud review queue (flags from FraudRadar, 0005)
    return app


app = create_app()
