import logging
from datetime import timezone
from typing import AsyncGenerator, Optional

import jwt as _jwt
from fastapi import Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.db.models import UserInformationModel
from middleware.logging_config import bind_log_context

logger = logging.getLogger(__name__)

_bearer = HTTPBearer(auto_error=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def _user_from_jwt(token: str, db: AsyncSession) -> UserInformationModel:
    """Decode JWT and return the active user. Raises HTTPException on any failure."""
    from services.auth_service import decode_token
    from repositories.user_repository import UserRepository
    from app.token_revocation import is_token_revoked

    try:
        payload = decode_token(token)
        user_id: str = payload.get("sub", "")
    except _jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    if await is_token_revoked(token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token revoked")

    user =await UserRepository(db).get_by_id(user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    # A login from before Delete account / an admin disable never comes back to
    # life, even once the account is active again. iat is whole seconds, so a
    # token from the same second as the cut-off is refused too (log in again).
    valid_after = user.sessions_valid_after
    if valid_after is not None and payload.get("iat", 0) < valid_after.replace(tzinfo=timezone.utc).timestamp():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token revoked")
    # Every later log line of this request carries the caller (logging plan B2).
    bind_log_context(user_id=str(user.id))
    return user


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
) -> UserInformationModel:
    """
    Resolve the calling user from a Bearer JWT; anything else is a 401.

    A user_id / email_id in the request body is never trusted: the old
    fallback that accepted one let anyone act as any user, admins included.
    """
    if credentials and credentials.credentials:
        return await _user_from_jwt(credentials.credentials, db)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated. Provide a Bearer token.",
    )


async def require_admin_user(
    current_user: UserInformationModel = Depends(get_current_user),
) -> UserInformationModel:
    """Gate that ensures the calling user has admin privileges."""
    if not current_user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privileges required")
    return current_user


async def get_optional_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
) -> Optional[UserInformationModel]:
    """Like get_current_user but returns None instead of raising 401.

    Used by get_language so unauthenticated endpoints (e.g. feed listing) can
    still resolve a language from ?lang= without requiring a Bearer token.
    """
    try:
        return await get_current_user(credentials, db)
    except HTTPException:
        return None


async def get_language(
    lang: Optional[str] = Query(default=None, description="BCP 47 language code, e.g. 'hi', 'vi'"),
    current_user: Optional[UserInformationModel] = Depends(get_optional_current_user),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Resolve the effective language for a request (i18n V2 Phase 2).

    Priority: ?lang= query param > user.preferred_language > 'en'.
    Validates the candidate against the DB-backed, Redis-cached active-language
    set so only real languages are accepted (I4). Falls back to 'en' (I3).

    Inject with `lang: str = Depends(get_language)` on any feed-returning endpoint.
    """
    from app.lang import get_active_languages, resolve_language

    user_pref = getattr(current_user, "preferred_language", None)
    active = await get_active_languages(db)
    return resolve_language(lang, user_pref, active)


async def get_language_authenticated(
    lang: Optional[str] = Query(default=None, description="BCP 47 language code, e.g. 'hi', 'vi'"),
    current_user: UserInformationModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Like get_language but requires authentication (uses get_current_user, not optional).

    For endpoints that already require a Bearer JWT. FastAPI caches get_current_user per
    request, so pairing this with Depends(get_current_user) in the same endpoint does not
    result in two DB lookups.
    """
    from app.lang import get_active_languages, resolve_language

    user_pref = getattr(current_user, "preferred_language", None)
    active = await get_active_languages(db)
    return resolve_language(lang, user_pref, active)
