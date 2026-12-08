"""
Per-account lock after too many wrong PINs.

Every endpoint that checks a typed PIN shares one counter per account:
POST /v1/auth/login, /change-pin, /set-new-pin and /user-delete-account. After
MAX_FAILS wrong PINs within LOCK_S seconds the account is locked for LOCK_S seconds
(counted from the last of those misses): every PIN check is refused with 429, the
correct PIN included, until the lock ends or the PIN is reset through the e-mailed link.

Why per account, not per IP: PWA traffic reaches the API through the Next.js proxy,
which does not forward the browser's address, so an IP limit is one bucket for all
users. The key is the SHA-256 of the lower-cased email, so Redis never holds the
address. Unknown emails are counted the same way, so a lock never tells whether an
account exists.

Redis down or slow: each call gives up after REDIS_TIMEOUT_S and the check lets the
request through with an error log (fail open), as the token deny-list does. Locking
every user out whenever Redis is unavailable was judged worse; the shared slowapi
limits still apply, and /health reports Redis as down.
"""
import asyncio
import hashlib
import logging
from typing import Optional

from redis.exceptions import RedisError

from app import feed_cache

logger = logging.getLogger(__name__)

MAX_FAILS = 5
LOCK_S = 15 * 60
REDIS_TIMEOUT_S = 0.5

_KEY_PREFIX = "pin_fail:"


def _key(email: str) -> str:
    return _KEY_PREFIX + hashlib.sha256((email or "").strip().lower().encode()).hexdigest()


async def _locked_for(redis, key: str) -> Optional[int]:
    async with redis.pipeline(transaction=True) as pipe:
        pipe.get(key)
        pipe.ttl(key)
        count, ttl = await pipe.execute()
    if count is None or int(count) < MAX_FAILS:
        return None
    if ttl is None or ttl < 0:
        # -1: no expiry (should never happen); -2: gone since the GET.
        if ttl == -1:
            await redis.expire(key, LOCK_S)
            return LOCK_S
        return None
    return max(int(ttl), 1)


async def locked_for(email: str) -> Optional[int]:
    """Seconds until `email`'s lock ends, or None when it may try a PIN now."""
    redis = feed_cache._redis
    if redis is None:
        logger.error("PIN lock check skipped: Redis is not configured")
        return None
    try:
        return await asyncio.wait_for(_locked_for(redis, _key(email)), REDIS_TIMEOUT_S)
    except (RedisError, asyncio.TimeoutError):
        logger.exception("PIN lock check skipped: Redis error or timeout")
        return None


async def _record_failure(redis, key: str) -> Optional[int]:
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, LOCK_S, nx=True)   # the window starts at the first miss
        count, _ = await pipe.execute()
    if int(count) >= MAX_FAILS:
        await redis.expire(key, LOCK_S)     # locked for the full LOCK_S from now
        return LOCK_S
    return None


async def record_failure(email: str) -> Optional[int]:
    """Count one wrong PIN for `email`. Returns LOCK_S once this miss locks it, else None."""
    redis = feed_cache._redis
    if redis is None:
        logger.error("Wrong PIN not counted: Redis is not configured")
        return None
    try:
        locked = await asyncio.wait_for(_record_failure(redis, _key(email)), REDIS_TIMEOUT_S)
    except (RedisError, asyncio.TimeoutError):
        logger.exception("Wrong PIN not counted: Redis error or timeout")
        return None
    if locked:
        logger.warning("PIN checks locked for %d s after %d wrong PINs (account key %s…)",
                       LOCK_S, MAX_FAILS, _key(email)[len(_KEY_PREFIX):][:12])
    return locked


async def clear(email: str) -> None:
    """Forget `email`'s wrong PINs: after a correct PIN or a PIN reset."""
    redis = feed_cache._redis
    if redis is None:
        return
    try:
        await asyncio.wait_for(redis.delete(_key(email)), REDIS_TIMEOUT_S)
    except (RedisError, asyncio.TimeoutError):
        logger.exception("Wrong-PIN counter not cleared: Redis error or timeout")
