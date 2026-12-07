"""
Celery beat task for D17: every minute, resolve payment intents stuck in PROCESSING.

The recovery logic is async (services/recovery.py) so it shares the exact outcome writes
the API uses (payments.settle_transaction / settle_intent) instead of a sync copy of them.
Celery tasks are sync, so each run gets its own event loop, a NullPool engine and a Redis
client, all closed at the end: nothing loop-bound outlives the run.

Overlapping runs are harmless: each intent is claimed with a conditional UPDATE that only
one run can win.
"""
import asyncio
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings, to_async_dsn
from app.services.gateway_store import RedisChargeStore
from app.services.recovery import sweep_stuck_intents
from app.worker.celery_app import celery_app


async def run_sweep() -> dict:
    settings = get_settings()
    dsn, connect_args = to_async_dsn(settings.database_url)
    engine = create_async_engine(dsn, connect_args=connect_args, poolclass=NullPool)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            report = await sweep_stuck_intents(session, RedisChargeStore(redis),
                                               older_than=timedelta(seconds=settings.stuck_processing_after_s))
    finally:
        await redis.aclose()
        await engine.dispose()
    return {"scanned": report.scanned, "succeeded": len(report.succeeded), "failed": len(report.failed),
            "skipped": len(report.skipped), "needsReview": len(report.needs_review)}


@celery_app.task(name="payments.recover_stuck")
def recover_stuck_intents() -> dict:
    return asyncio.run(run_sweep())
