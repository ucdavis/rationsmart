"""
Celery application for RationSmart v4.0.

Tasks:
    sync_feed_library (services/feed_sync_tasks.py) — CLIMDES feed-library
    sync; fired daily at 00:00 by Beat, gated by the Admin-controlled
    scheduler flag + sync day inside the task (plan v2 D20 — the weekday is
    deliberately NOT in the crontab, so changing it needs no Beat restart).

Worker start:
    celery -A app.celery_app worker --loglevel=info --concurrency=4
Beat start:
    celery -A app.celery_app beat --loglevel=info

Logging (plan docs/dev_docs/logging/, B9/B11): the worker and Beat write the same JSON
lines as the api, at LOG_LEVEL (the --loglevel flag no longer applies: Celery hands
logging over to setup_logging below). Each task's lines carry task_name and task_id.
"""
from celery import Celery, signals
from celery.schedules import crontab

from app.config import settings
from middleware.logging_config import bind_log_context, clear_log_context, setup_logging

celery_app = Celery(
    "rationsmart",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["services.feed_sync_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    result_expires=3600,
    task_track_started=True,
)

celery_app.conf.beat_schedule = {
    "feed-library-daily-tick": {
        "task": "sync_feed_library",
        "schedule": crontab(hour=0, minute=0),  # daily; day-of-week gate is in the task
        "kwargs": {"force": False},
    },
}


# ── Logging ───────────────────────────────────────────────────────────────────
# Connecting this signal tells Celery not to install its own handlers (worker and Beat).


@signals.setup_logging.connect
def _setup_json_logging(**_kwargs):
    setup_logging(settings.log_level)


@signals.task_prerun.connect
def _bind_task_context(task_id=None, task=None, **_kwargs):
    clear_log_context()
    bind_log_context(task_name=getattr(task, "name", None), task_id=task_id)


@signals.task_postrun.connect
def _clear_task_context(**_kwargs):
    clear_log_context()
