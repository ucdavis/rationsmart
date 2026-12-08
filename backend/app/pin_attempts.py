"""
Per-account lock after too many wrong PINs.

Every endpoint that checks a typed PIN shares one counter per account:
POST /v1/auth/login, /change-pin, /set-new-pin and /user-delete-account. After
MAX_FAILS wrong PINs within LOCK_S seconds the account is locked for LOCK_S seconds
(counted from the last of those misses): every PIN check is refused with 429, the
correct PIN included, until the lock ends or the PIN is reset through the e-mailed link.

Each attempt is counted **before** its PIN is checked (claim_attempt), with one atomic
INCR: requests sent at the same moment each get their own count, so a burst can never
get more than MAX_FAILS PINs checked in one window. A correct PIN then clears the
counter (clear); a wrong one that spends the last allowed try starts the full lock
(record_failure).

Why per account, not per IP: PWA traffic reaches the API through the Next.js proxy,
which does not forward the browser's address, so an IP limit is one bucket for all
users. The key is the SHA-256 of the lower-cased email, so Redis never holds the
address. Unknown emails are counted the same way, so a lock never tells whether an
account exists.

Redis down or slow: each call gives up after REDIS_TIMEOUT_S and the attempt goes ahead
with an error log (fail open), as the token deny-list does. Locking every user out
whenever Redis is unavailable was judged worse; the shared slowapi limits still apply,
and /health reports Redis as down. Only basic commands are used (SET NX EX, INCR, TTL,
GET, EXPIRE, DEL), so any Redis version works.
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


async def _claim(redis, key: str) -> Optional[int]:
    async with redis.pipeline(transaction=True) as pipe:
        pipe.set(key, 0, ex=LOCK_S, nx=True)   # the window starts at the first attempt
        pipe.incr(key)                          # INCR keeps the key's expiry
        pipe.ttl(key)
        _, count, ttl = await pipe.execute()
    if int(count) <= MAX_FAILS:
        return None
    return max(int(ttl), 1) if ttl and ttl > 0 else LOCK_S


async def claim_attempt(email: str) -> Optional[int]:
    """Count one PIN attempt for `email` before checking it.

    Returns the seconds until the lock ends when this attempt must be refused, else None.
    """
    redis = feed_cache._redis
    if redis is None:
        logger.error("PIN lock check skipped: Redis is not configured")
        return None
    try:
        return await asyncio.wait_for(_claim(redis, _key(email)), REDIS_TIMEOUT_S)
    except (RedisError, asyncio.TimeoutError):
        logger.exception("PIN lock check skipped: Redis error or timeout")
        return None


async def _lock_if_spent(redis, key: str) -> Optional[int]:
    count = await redis.get(key)
    if count is not None and int(count) >= MAX_FAILS:
        await redis.expire(key, LOCK_S)        # locked for the full LOCK_S from now
        return LOCK_S
    return None


async def record_failure(email: str) -> Optional[int]:
    """After a wrong PIN: once the last allowed try is spent, lock for LOCK_S from now.

    Returns LOCK_S when the account is now locked, else None.
    """
    redis = feed_cache._redis
    if redis is None:
        return None
    try:
        locked = await asyncio.wait_for(_lock_if_spent(redis, _key(email)), REDIS_TIMEOUT_S)
    except (RedisError, asyncio.TimeoutError):
        logger.exception("Wrong-PIN lock not set: Redis error or timeout")
        return None
    if locked:
        logger.warning("PIN checks locked for %d s after %d wrong PINs (account key %s…)",
                       LOCK_S, MAX_FAILS, _key(email)[len(_KEY_PREFIX):][:12])
    return locked


async def clear(email: str) -> None:
    """Forget `email`'s attempts: after a correct PIN or a PIN reset."""
    redis = feed_cache._redis
    if redis is None:
        return
    try:
        await asyncio.wait_for(redis.delete(_key(email)), REDIS_TIMEOUT_S)
    except (RedisError, asyncio.TimeoutError):
        logger.exception("Wrong-PIN counter not cleared: Redis error or timeout")
