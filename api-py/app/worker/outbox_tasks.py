"""
Celery beat task: relay the transactional outbox to Kafka (Phase 4, opt-in).

Scheduled only when OUTBOX_ENABLED (see celery_app.py). The producer is created once per
worker process, lazily, so it is never shared across Celery's fork.
"""
from datetime import timedelta
from functools import lru_cache

from app.core.config import get_settings
from app.core.observability import _now_iso, log_json
from app.services.outbox_relay import KafkaPublisher, relay_once
from app.worker.celery_app import celery_app
from app.worker.db import session_scope


@lru_cache
def _publisher() -> KafkaPublisher:
    return KafkaPublisher(get_settings().kafka_bootstrap_servers)


@celery_app.task(name="outbox.relay")
def relay_outbox() -> dict:
    settings = get_settings()
    with session_scope() as session:
        report = relay_once(session, _publisher(), batch_size=settings.outbox_batch_size,
                            retention=timedelta(hours=settings.outbox_retention_hours))
    if report.failed:
        log_json({"ts": _now_iso(), "level": "warn", "event": "outbox.relay_failed", **report.as_dict()})
    return report.as_dict()
