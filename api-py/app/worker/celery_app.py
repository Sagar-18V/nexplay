"""
Celery application: replaces the BullMQ workers, one queue at a time.

Broker = the same Redis Express already uses. Celery's keys (`celery`, `webhooks`,
`_kombu.*`, `unacked*`) don't collide with BullMQ's (`bull:*`), so both systems run
side by side during the drain-and-switch.

Run:  celery -A app.worker.celery_app worker -Q webhooks,refunds,recon -c 10 -l INFO
      celery -A app.worker.celery_app beat -l INFO          # exactly ONE beat process
"""
import ssl

from celery import Celery
from celery.schedules import crontab

from app.core.config import get_settings


def _broker_url(url: str) -> str:
    # kombu refuses rediss:// without an explicit cert policy (Upstash is rediss://).
    if url.startswith("rediss://") and "ssl_cert_reqs" not in url:
        url += ("&" if "?" in url else "?") + "ssl_cert_reqs=required"
    return url


celery_app = Celery("nexpay", broker=_broker_url(get_settings().redis_url), include=["app.worker.tasks", "app.worker.refund_tasks", "app.worker.recon_tasks", "app.worker.recovery_tasks", "app.worker.outbox_tasks"])

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,          # BullMQ results were never read either
    # At-least-once, like BullMQ: ack only after the task finishes, and re-queue if the
    # worker process dies mid-task. Tasks must therefore be idempotent (they are: see tasks.py).
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,     # don't let one worker hoard slow webhook jobs
    task_default_queue="webhooks",
    task_routes={
        "webhooks.deliver": {"queue": "webhooks"},
        "refunds.process": {"queue": "refunds"},
        "recon.gateway": {"queue": "recon"},
        "recon.daily": {"queue": "recon"},
        # Ops queue: recovery is reconciliation against the gateway, just per intent.
        "payments.recover_stuck": {"queue": "recon"},
        "outbox.relay": {"queue": "recon"},
    },
    # Replaces the BullMQ repeatable job '0 2 * * *' that was never registered (D18).
    timezone="UTC",
    beat_schedule={
        "daily-reconciliation": {"task": "recon.daily", "schedule": crontab(hour=2, minute=0)},
        # D17: intents stranded in PROCESSING by a crash. Runs often so customers aren't left
        # waiting; expires so a backed-up queue doesn't pile up redundant sweeps.
        "recover-stuck-payments": {"task": "payments.recover_stuck", "schedule": 60.0,
                                   "options": {"expires": 55}},
    },
    # Redis broker redelivers un-acked tasks after this; keep it far above the longest
    # task (5 s HTTP timeout) and retry countdowns (<= 10 s), or tasks run twice.
    broker_transport_options={"visibility_timeout": 3600},
    broker_connection_retry_on_startup=True,
)

# Phase 4 (opt-in): relay the transactional outbox to Kafka every couple of seconds. Only
# scheduled when the outbox is on, so a deployment without Kafka never tries to reach one.
# Overlapping runs are harmless: the relay holds an advisory lock and a second run exits.
if get_settings().outbox_enabled:
    _every = get_settings().outbox_relay_interval_s
    celery_app.conf.beat_schedule["relay-outbox"] = {
        "task": "outbox.relay", "schedule": _every, "options": {"expires": max(_every * 5, 10)}}

if get_settings().redis_url.startswith("rediss://"):
    celery_app.conf.broker_use_ssl = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
