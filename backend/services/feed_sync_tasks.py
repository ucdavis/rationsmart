"""Celery task for the CLIMDES feed-library sync (plan v2 §9.6, D23).

This is the first registered Celery task in the codebase (the legacy
`send_task("generate_pdf_report")` dispatch has no implementation). The worker
is synchronous, so the task bridges into the async service via `asyncio.run`,
opening its own session — `Depends(get_db)` does not exist here.

Each run gets its own engine (`create_task_engine`, no pool) and disposes of it
before its event loop closes. The app's shared pooled engine must not be used
here: a pooled asyncpg connection belongs to the loop that opened it, so the
second run in the same worker process failed with "Event loop is closed" and
left its log row 'running' (Test, 2026-10-16).

Retry policy (D23): only FETCH failures (endpoint unreachable / non-200 /
non-Excel payload) are retried — max 3 attempts, exponential backoff
(60s, 120s, 240s), all within the same day. Retries reuse the original run's
log row via log_id, so one run keeps one log whose final status is the last
attempt's outcome. Content/row problems are never retried.

Admin email (feed_sync_notify, plan docs/dev_docs/feed_sync_alerts/): sent here,
after the run is committed and only when no retry follows, so one run sends one
email. The downloaded file travels in the service result under SOURCE_FILE_KEY
and is popped before the result is returned: the Celery result backend stores
JSON, and bytes must never reach it.
"""
import asyncio
import logging

from celery.exceptions import MaxRetriesExceededError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.celery_app import celery_app
from app.config import settings
from app.db.session import create_task_engine
from services import feed_sync_notify, feed_sync_service

logger = logging.getLogger(__name__)

RETRY_MAX = 3
RETRY_BACKOFF_SECONDS = 60


def _will_retry(result, attempt) -> bool:
    """Same rule as _task_body: a retryable failure is retried while attempts remain."""
    return (
        result.get("status") == "failed" and bool(result.get("retryable"))
        and attempt < RETRY_MAX
    )


async def _notify(sessions, result, log_id, source, attempt):
    """Email the admins about this attempt's outcome, unless a retry follows.
    feed_sync_notify never raises; the guard here is for the session itself."""
    if not settings.feed_sync_email_enabled:
        return
    try:
        async with sessions() as db:
            if result.get("ran"):
                if not _will_retry(result, attempt) and result.get("log_id"):
                    await feed_sync_notify.notify_run_finished(
                        db, result["log_id"], source, result.get("translations_unchanged"),
                    )
            elif result.get("not_started"):
                await feed_sync_notify.notify_not_started(db, result.get("reason") or "unknown reason")
            elif log_id is not None:
                # A crashed run, or a manual run that did not run (its row may have
                # been closed as failed: another run held the lock). notify skips a
                # row that is still running.
                await feed_sync_notify.notify_run_finished(db, log_id, source)
    except Exception:
        logger.exception("Feed sync email step failed (log %s)", result.get("log_id") or log_id)


async def _run_async(force, log_id, triggered_by, attempt=0):
    engine = create_task_engine()
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        try:
            async with sessions() as db:
                result = await feed_sync_service.sync_feed_library(
                    db, force=force, log_id=log_id, triggered_by=triggered_by
                )
        except Exception as exc:
            if log_id is not None:
                # A manual run's row is created by the API before dispatch; if the
                # run failed before the service could close it, close it here
                # (a no-op when the service already did). Best effort: a failure
                # here must not replace the run's own exception.
                try:
                    async with sessions() as db:
                        await feed_sync_service.close_crashed_run(db, log_id, exc)
                except Exception:
                    logger.exception("Could not close feed sync run %s after it failed", log_id)
            crashed_log = getattr(exc, "feed_sync_log_id", None) or log_id
            crashed_source = getattr(exc, "feed_sync_source", None)
            try:
                exc.feed_sync_source = None  # the file bytes leave with the email only
            except Exception:
                # Best-effort clean-up: an exception type that refuses attributes
                # never got the bytes either, so there is nothing to drop.
                logger.debug("Could not clear feed_sync_source on %r", exc, exc_info=True)
            if crashed_log is not None:
                await _notify(sessions, {"ran": False}, crashed_log, crashed_source, attempt)
            raise
        source = result.pop(feed_sync_service.SOURCE_FILE_KEY, None)
        await _notify(sessions, result, log_id, source, attempt)
        return result
    finally:
        await engine.dispose()


def _execute(force, log_id, triggered_by, attempt=0):
    """Fresh event loop per run — safe and simple for a weekly job."""
    return asyncio.run(_run_async(force, log_id, triggered_by, attempt))


def _task_body(task, force, log_id, triggered_by):
    result = _execute(force, log_id, triggered_by, attempt=task.request.retries)

    if result.get("status") == "failed" and result.get("retryable"):
        countdown = RETRY_BACKOFF_SECONDS * (2 ** task.request.retries)
        try:
            raise task.retry(
                countdown=countdown,
                kwargs={
                    "force": force,
                    "log_id": result.get("log_id"),  # reuse the same log row
                    "triggered_by": triggered_by,
                },
            )
        except MaxRetriesExceededError:
            logger.error(
                "Feed sync fetch failed after %s retries — giving up until "
                "the next scheduled day (log %s)", RETRY_MAX, result.get("log_id"),
            )
            return result
    return result


@celery_app.task(name="sync_feed_library", bind=True, max_retries=RETRY_MAX)
def sync_feed_library_task(self, force=False, log_id=None, triggered_by=None):
    return _task_body(self, force, log_id, triggered_by)
