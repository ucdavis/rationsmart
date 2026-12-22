import logging
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.dependencies import get_db
from app.limiter import limiter
from middleware.logging_config import setup_logging
from middleware.request_context import RequestContextMiddleware

setup_logging(settings.log_level)
logger = logging.getLogger(__name__)

_optimization_pool: Optional[ProcessPoolExecutor] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.feed_cache import init_redis, close_redis

    global _optimization_pool
    # initializer: every worker process writes the same JSON lines (logging plan B1/D8);
    # a worker without a handler printed bare text ("Postcheck warnings: ...").
    _optimization_pool = ProcessPoolExecutor(
        max_workers=settings.optimization_pool_workers,
        initializer=setup_logging,
        initargs=(settings.log_level,),
    )
    app.state.optimization_pool = _optimization_pool

    if settings.redis_url:
        await init_redis(settings.redis_url)

    # Report text (report_text.xlsx): log untranslated rows, broken placeholders and
    # characters no installed font draws. Never blocks startup.
    try:
        from core.z_optimization.report_text import report_text_problems

        for problem in report_text_problems():
            logger.warning("Report text: %s", problem)
    except Exception:
        logger.error("Report text check failed", exc_info=True)

    # In-App Help content (help_content/): load and validate once. A problem only makes
    # /v1/help answer 503; it never blocks startup.
    try:
        from services.help_content import HelpContentError, get_help_content

        help_content = get_help_content()
        logger.info("Help content %s loaded (%s)", help_content.content_version,
                    ", ".join(help_content.languages))
    except HelpContentError as exc:
        logger.error("Help content is invalid; /v1/help will answer 503:\n%s", exc)
    except Exception:
        logger.error("Help content check failed", exc_info=True)

    # Admin Manual (help_content/admin/): same loader, separate content. A problem only makes
    # /v1/admin/help answer 503; the public help and startup are not affected.
    try:
        from services.help_content import HelpContentError, get_admin_help_content

        admin_help = get_admin_help_content()
        logger.info("Admin help content %s loaded", admin_help.content_version)
    except HelpContentError as exc:
        logger.error("Admin help content is invalid; /v1/admin/help will answer 503:\n%s", exc)
    except Exception:
        logger.error("Admin help content check failed", exc_info=True)

    logger.info(
        "RationSmart API starting up (optimization pool: %d workers)",
        settings.optimization_pool_workers,
    )
    yield
    _optimization_pool.shutdown(wait=False)
    await close_redis()
    logger.info("RationSmart API shut down")


app = FastAPI(
    title="RationSmart",
    version="4.0.0",
    description="Dairy cattle least-cost diet optimization API",
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ── CORS ──────────────────────────────────────────────────────────────────────
_allowed_origins = [o.strip() for o in settings.allowed_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
)


# ── Request context: request ID, access line, crash logging ──────────────────
# Added after CORS, so it wraps it: every reply (CORS preflight and 500 included)
# carries X-Request-ID, and every log line of the request carries the same ID.
app.add_middleware(RequestContextMiddleware)


from routers.auth import router as auth_router
from routers.animal import router as animal_router
from routers.admin import router as admin_router
from routers.feed_classification import router as feed_classification_router
from routers.user_feedback import router as user_feedback_router
from routers.help import router as help_router
from routers.admin_help import router as admin_help_router

app.include_router(auth_router, prefix="/v1/auth")
app.include_router(animal_router, prefix="/v1/animal")
app.include_router(admin_router, prefix="/v1/admin")
app.include_router(feed_classification_router, prefix="/v1/feed-classification")
app.include_router(user_feedback_router, prefix="/v1/user-feedback")
app.include_router(help_router, prefix="/v1/help")
app.include_router(admin_help_router, prefix="/v1/admin/help")


@app.get("/health", summary="Service health check")
async def health(db: AsyncSession = Depends(get_db)):
    """
    Check the liveness of the API and its dependencies (PostgreSQL database and Redis cache).

    No authentication required.

    Returns HTTP `200` with `status: healthy` when both dependencies are reachable,
    or HTTP `503` with `status: degraded` when one or more dependencies are unavailable.
    Also reports the running API version.
    """
    from sqlalchemy import text
    from app.feed_cache import _redis

    # A failed check is logged with its reason (logging plan B7): a 503 used to leave
    # no trace of why. Driver messages name the host, never the password.
    db_ok = False
    try:
        await db.execute(text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        logger.warning("Health: database check failed: %s: %s", type(exc).__name__, exc)

    redis_ok = False
    try:
        if _redis:
            await _redis.ping()
            redis_ok = True
        else:
            logger.warning("Health: Redis check failed: no Redis client (not initialised)")
    except Exception as exc:
        logger.warning("Health: Redis check failed: %s: %s", type(exc).__name__, exc)

    healthy = db_ok and redis_ok
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "healthy" if healthy else "degraded",
            "database": "connected" if db_ok else "disconnected",
            "cache": "connected" if redis_ok else "disconnected",
            "version": "4.0.0",
        },
    )


@app.get("/", summary="API root — service info")
async def root():
    """
    Returns the service name, current version, and running status.

    No authentication required. Use `GET /health` for a full dependency health check.
    """
    return {
        "service": "RationSmart",
        "version": "4.0.0",
        "status": "running",
    }
