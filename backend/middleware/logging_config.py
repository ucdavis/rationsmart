"""
Structured JSON logging for RationSmart v4.0.

Every log line is a single JSON object (one per line on stdout), so a log store
can read it without extra parsing rules.

Usage:
    from middleware.logging_config import setup_logging
    setup_logging(settings.log_level)   # app/main.py at import; app/celery_app.py via
                                        # Celery's setup_logging signal; the optimizer
                                        # pool as its initializer

The level comes from LOG_LEVEL (Settings.log_level, default INFO; logging plan B12).
Noisy libraries stay at WARNING whatever the level (B8). uvicorn's own loggers are
routed through the same JSON handler (B9); only the few lines uvicorn's parent
process prints before the app is imported stay plain text.

Request context (plan B1/B2, docs/dev_docs/logging/):
    RequestContextMiddleware (middleware/request_context.py) starts one context per
    request; bind_log_context() adds fields to it (user_id at sign-in, report_id once a
    report row exists). The ContextFilter on the handler copies those fields onto every
    record, library records included, so all lines of one request share one request_id.
"""
import json
import logging
import logging.handlers
import re
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple, Union

# Fields copied from the request context onto every record.
CONTEXT_FIELDS = ("request_id", "user_id", "report_id")

# Optional fields, written only when set: background-job context (B11) and structured
# values a caller passes with extra={...}.
TASK_FIELDS = ("task_name", "task_id", "feed_sync_log_id")
EXTRA_FIELDS = ("method", "route", "status", "duration_ms", "client_ip")

# Libraries that are noisy at INFO: WeasyPrint/fontTools write ~70 lines per PDF,
# SQLAlchemy every statement. Fixed at WARNING, independent of LOG_LEVEL (B8, D10).
QUIET_LOGGERS = ("fontTools", "weasyprint", "weasyprint.progress", "sqlalchemy.engine")

# uvicorn configures these with their own plain-text handlers; ours replaces them (B9).
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

# One dict per request. The dict is shared (not copied) with worker threads and tasks
# started inside the request, so a field bound by a dependency is seen by the
# middleware's access line too.
_log_context: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "rationsmart_log_context", default=None
)

# Safety net (plan B4): an address that still reaches a log line is replaced.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact_emails(text: str) -> str:
    """Replace every email address in `text` with "<email>"."""
    return _EMAIL_RE.sub("<email>", text)


def start_log_context(**fields: Any) -> Token:
    """Begin a fresh context (one per request); undo it with reset_log_context(token)."""
    return _log_context.set({k: v for k, v in fields.items() if v is not None})


def reset_log_context(token: Token) -> None:
    _log_context.reset(token)


def bind_log_context(**fields: Any) -> None:
    """Add fields to the current context; starts one if there is none (e.g. a Celery task)."""
    ctx = _log_context.get()
    if ctx is None:
        ctx = {}
        _log_context.set(ctx)
    ctx.update({k: v for k, v in fields.items() if v is not None})


def clear_log_context() -> None:
    """Drop the current context (end of a Celery task, B11)."""
    _log_context.set(None)


def get_log_context() -> Dict[str, Any]:
    """A copy of the current context, e.g. to hand to a process-pool job."""
    return dict(_log_context.get() or {})


def run_with_log_context(context: Dict[str, Any], fn: Callable[[], Any]) -> Any:
    """Run `fn()` with `context` as the log context (a process-pool job has none of its own)."""
    token = _log_context.set(dict(context or {}))
    try:
        return fn()
    finally:
        _log_context.reset(token)


class ContextFilter(logging.Filter):
    """Copy the request context onto each record; a value passed with extra= wins."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = _log_context.get()
        if ctx:
            for key in CONTEXT_FIELDS + TASK_FIELDS:
                if getattr(record, key, None) is None and ctx.get(key) is not None:
                    setattr(record, key, ctx[key])
        return True


class ScannerNoiseFilter(logging.Filter):
    """Drop uvicorn's "Invalid HTTP request received." (bots probing the port; no request,
    so no request ID) unless the level is DEBUG (B14, D16)."""

    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        if self.level <= logging.DEBUG:
            return True
        return not (
            record.name.startswith("uvicorn")
            and record.getMessage().startswith("Invalid HTTP request received")
        )


class JSONFormatter(logging.Formatter):
    """Emit one JSON object per log record."""

    def format(self, record: logging.LogRecord) -> str:
        log_data = {
            # When the event happened, not when it was formatted (B9).
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_emails(record.getMessage()),
        }
        for key in CONTEXT_FIELDS:
            log_data[key] = getattr(record, key, None)
        for key in TASK_FIELDS + EXTRA_FIELDS:
            value = getattr(record, key, None)
            if value is not None:
                log_data[key] = value
        if record.exc_info:
            log_data["exception"] = redact_emails(self.formatException(record.exc_info))
        return json.dumps(log_data, default=str)


def resolve_level(level: Union[int, str, None]) -> Tuple[int, Optional[str]]:
    """LOG_LEVEL value -> logging level. Unknown or empty -> INFO, plus a warning text."""
    if isinstance(level, int):
        return level, None
    name = (level or "").strip().upper()
    if name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        return getattr(logging, name), None
    return logging.INFO, f"Unknown LOG_LEVEL {level!r}; using INFO"


def setup_logging(level: Union[int, str, None] = logging.INFO) -> None:
    """
    Replace the root-logger configuration with a single JSON stream handler.
    Safe to call multiple times (idempotent: clears existing handlers first).
    Also used as the optimization pool's initializer and by Celery's setup_logging
    signal, so the api, its pool workers, the Celery worker and Beat all write the
    same JSON lines.
    """
    numeric, problem = resolve_level(level)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(numeric)

    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    handler.addFilter(ContextFilter())
    handler.addFilter(ScannerNoiseFilter(numeric))
    root.addHandler(handler)

    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    # uvicorn installs its own plain-text handlers before importing the app; send its
    # lines through ours instead. uvicorn.access stays at WARNING: RequestContextMiddleware
    # writes one "app.access" line per request instead (route template, no query string).
    for name in UVICORN_LOGGERS:
        uv = logging.getLogger(name)
        uv.handlers.clear()
        uv.propagate = True
    logging.getLogger("uvicorn").setLevel(numeric)
    logging.getLogger("uvicorn.error").setLevel(numeric)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    if problem:
        logging.getLogger(__name__).warning(problem)
