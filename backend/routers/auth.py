import logging
import math
from collections import defaultdict
from html import escape as html_escape
from typing import List, Literal, Optional

import jwt
from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CountryLanguage, UserInformationModel
from app.dependencies import get_current_user, get_db, require_admin_user
from app.schemas.auth import (
    AuthenticationResponse,
    ChangePinRequest,
    ChangePinResponse,
    Country,
    ForgotPinRequest,
    ForgotPinResponse,
    LoginResponse,
    LogoutResponse,
    ResendVerificationRequest,
    SetNewPinRequest,
    TokenResponse,
    UserDeleteAccountResponse,
    UserRegistration,
    UserLogin,
    UserResponse,
    UserUpdateRequest,
    VerifyEmailRequest,
)
from app import pin_attempts, pin_reset_cooldown
from app.limiter import limiter
from app.token_revocation import revoke_token
from repositories.user_repository import UserRepository
from services import auth_service
from services.email_service import email_service

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Authentication"])
_bearer = HTTPBearer(auto_error=False)


def _country_schema(country, supported_languages: list = None) -> Country:
    return Country(
        id=str(country.id),
        name=country.name or "",
        country_code=country.country_code or "",
        currency=country.currency or "",
        is_active=country.is_active,
        supported_languages=supported_languages or [],
        created_at=country.created_at,
        updated_at=country.updated_at,
    )


async def _user_response(user: UserInformationModel, db: AsyncSession) -> UserResponse:
    country = None
    if user.country_id:
        c = await UserRepository(db).get_country_by_id(str(user.country_id))
        if c:
            country = _country_schema(c)
    return UserResponse(
        id=str(user.id),
        name=user.name or "",
        email_id=user.email_id or "",
        country_id=str(user.country_id) if user.country_id else None,
        country=country,
        is_admin=user.is_admin,
        preferred_language=getattr(user, "preferred_language", None) or "en",
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


@router.post("/register", response_model=AuthenticationResponse, status_code=status.HTTP_201_CREATED,
             summary="Register a new user account")
async def register(body: UserRegistration, db: AsyncSession = Depends(get_db)):
    """
    Create a new RationSmart user account and send an email verification link.

    **Mandatory fields:** `name`, `email_id`, `pin` (6-digit), `country_id` (UUID — any country from `GET /v1/auth/countries?scope=all`; it need not be enabled).

    **Optional:** `language` — saved as the user's `preferred_language` when it is an active language
    (case-insensitive); an unknown or inactive code is ignored (the user starts in English).

    The account remains inactive until the user clicks the verification link sent to their email.
    Login returns `403` until email is confirmed.

    An email whose account was deleted by its own user can register again: that account is reused
    (new name, PIN and country; saved reports and custom feeds kept) and becomes active once the
    new link is clicked. Any other existing account → `400` "Email address already registered".
    """
    user, error, verify_token = await auth_service.register(
        db, name=body.name, email=body.email_id, pin=body.pin, country_id=body.country_id,
        language=body.language,
    )
    if not user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)

    sent, send_err = await email_service.send_verification_email(
        to_email=user.email_id, user_name=user.name, token=verify_token
    )
    if not sent:
        logger.error("Verification email failed for user id=%s: %s", user.id, send_err)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Registration succeeded but verification email could not be sent. Please try again.",
        )

    await db.commit()
    return AuthenticationResponse(
        success=True,
        message="Registration successful. Please check your email to verify your account.",
        user=await _user_response(user, db),
    )


# Login outcomes for a correct PIN that still can't sign in (auth_service.login).
_LOGIN_FORBIDDEN = {
    "EMAIL_NOT_VERIFIED": "Please verify your email address before logging in. Check your inbox for a verification link.",
    "ACCOUNT_DELETED": "This account was deleted. To use RationSmart again, register again with this email address.",
    "ACCOUNT_DISABLED": "This account is disabled. Please contact the administrator.",
}


def _log_login_success(request: Request, user, needs_reset: bool) -> None:
    """One INFO line per successful login: who (user id, never the email), from where, with what.

    Without it a flood of correct logins can't be traced to an account (2026-12-08). The client
    IP is the PWA proxy's until the proxy forwards the visitor's address.
    """
    client_ip = request.client.host if request.client else "unknown"
    agent = (request.headers.get("user-agent") or "unknown")[:80]
    logger.info(
        "Login succeeded%s (client %s, agent %s)",
        " (PIN reset required)" if needs_reset else "", client_ip, agent,
        extra={"user_id": str(user.id)},
    )


def _too_many_pin_tries(wait_s: int) -> HTTPException:
    """429 for a locked account (app/pin_attempts.py); Retry-After lets the PWA show the wait."""
    minutes = max(1, math.ceil(wait_s / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many wrong PIN attempts. Try again in {minutes} {unit}, or use Forgot PIN.",
        headers={"Retry-After": str(wait_s)},
    )


async def _claim_pin_attempt(email: str) -> None:
    """Count this PIN attempt before checking it; refuse it (the correct PIN included) while
    the account is locked. Counting first means parallel requests can't slip past the lock."""
    wait_s = await pin_attempts.claim_attempt(email)
    if wait_s:
        raise _too_many_pin_tries(wait_s)


@router.post("/login", response_model=LoginResponse, summary="Authenticate and receive a JWT token")
@limiter.limit("120/minute")
async def login(request: Request, body: UserLogin, db: AsyncSession = Depends(get_db)):
    """
    Authenticate with email and PIN; returns a bearer JWT for use in `Authorization: Bearer <token>` headers.

    **Mandatory fields:** `email_id`, `pin`.

    **Rate limits:** 120 requests / minute per client IP, a safety net only: PWA traffic all
    arrives from its proxy's one IP, so this is shared by every PWA user. The real guard
    against guessing is the per-account lock below.

    - `401` — wrong credentials.
    - `403` — email address not yet verified; call `POST /v1/auth/resend-verification` to get a fresh link.
    - `403` — correct PIN, but the account was deleted by its user (they may register again with
      the same email) or disabled by an admin. A wrong PIN is always `401`, whatever the account state.
    - If `requires_pin_reset: true` is returned, call `POST /v1/auth/set-new-pin` before continuing (legacy 4-digit PIN upgrade).
    - `429` + `Retry-After` (seconds) — 5 wrong PINs within 15 minutes lock the account's PIN checks
      (here, change-pin, set-new-pin, user-delete-account) for 15 minutes, the correct PIN included.
      A PIN reset through the Forgot PIN link ends the lock.
    """
    await _claim_pin_attempt(body.email_id)
    user, error, needs_reset = await auth_service.login(db, body.email_id, body.pin)
    if user or error in _LOGIN_FORBIDDEN:
        await pin_attempts.clear(body.email_id)            # the PIN was right
    else:
        await pin_attempts.record_failure(body.email_id)   # wrong PIN or unknown email
    if not user:
        if error in _LOGIN_FORBIDDEN:
            # 403, not 401: the PWA shows a 403's detail as-is, while it turns every
            # login 401 into the generic "Email or PIN is incorrect" (F27).
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_LOGIN_FORBIDDEN[error])
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=error)

    _log_login_success(request, user, needs_reset)
    if needs_reset:
        return LoginResponse(
            success=True,
            message="Please set a new 6-digit PIN before continuing.",
            requires_pin_reset=True,
        )

    # Silently upgrade legacy SHA-256 hash to bcrypt
    if auth_service.is_legacy_hash(user.pin_hash):
        user.pin_hash = auth_service.hash_pin(body.pin)

    await db.commit()
    token_info = auth_service.issue_token(user)
    return LoginResponse(
        success=True,
        message="Login successful",
        requires_pin_reset=False,
        user=await _user_response(user, db),
        token=TokenResponse(**token_info),
    )


@router.post("/logout", response_model=LogoutResponse, summary="Revoke the current JWT")
async def logout(credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer)):
    """
    Revoke the Bearer token sent with this request, so it can no longer be used.

    **Requires:** Bearer JWT in `Authorization` header (the token to revoke).

    Repeating the call is harmless. An expired token needs no revoking and also returns `200`.

    - `401` — no token, or a token that is not a valid RationSmart JWT.
    - `503` — the revocation could not be recorded (Redis unavailable); the token stays valid.
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated. Provide a Bearer token.")
    token = credentials.credentials
    try:
        payload = auth_service.decode_token(token)
    except jwt.ExpiredSignatureError:
        return LogoutResponse(success=True, message="Token already expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    if not await revoke_token(token, payload["exp"]):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logout could not be recorded; please try again.",
        )
    return LogoutResponse(success=True, message="Logged out")


def _countries_limit_exempt(request: Request) -> bool:
    # Only the full list is limited: the enabled list is fetched on every Cattle Info,
    # login and Feed Selection visit, and all PWA traffic reaches us from the proxy's
    # one IP, so a limit on it would throttle every user together.
    return request.query_params.get("scope") != "all"


@router.get("/countries", response_model=List[Country], summary="List countries (enabled, or all)")
@limiter.limit("30/minute", exempt_when=_countries_limit_exempt)
async def get_countries(
    request: Request,
    scope: Literal["enabled", "all"] = Query(
        "enabled",
        description="`enabled` (default): countries open for simulations (Cattle Info). "
                    "`all`: every country, for registration and the profile.",
    ),
    db: AsyncSession = Depends(get_db),
):
    """
    List countries. By default only the **enabled** ones (`is_active`), which are the
    countries a simulation can run for. `scope=all` lists every country, so a user from
    a country that isn't enabled (e.g. a researcher) can register with it.

    Use the returned `id` (UUID) as `country_id` when registering a user or filtering feeds.
    Each country includes `supported_languages` — the language codes available in that country
    (usually empty for a country that isn't enabled, which leaves English).
    No authentication required. `scope=all` is limited to 30 requests per minute per IP (429 above).
    """
    repo = UserRepository(db)
    countries = await (repo.get_all_countries_unfiltered() if scope == "all" else repo.get_all_countries())

    # Batch-load country↔language assignments to avoid N+1 queries
    cl_rows = (await db.execute(select(CountryLanguage))).scalars().all()
    lang_map = defaultdict(list)
    for cl in cl_rows:
        lang_map[str(cl.country_id)].append(cl.language_code)

    return [_country_schema(c, lang_map.get(str(c.id), [])) for c in countries]


def _is_own_email(email_id: str, user: UserInformationModel) -> bool:
    # Stored emails are lower-case (UserRepository.get_by_email compares that way).
    return email_id.lower().strip() == (user.email_id or "").lower()


async def _update_own_profile(
    user: UserInformationModel, body: UserUpdateRequest, db: AsyncSession
) -> UserResponse:
    """Shared by PUT /me and the deprecated PUT /user/{email_id}: one copy of the rules."""
    repo = UserRepository(db)

    if body.country_id is not None and not await repo.get_country_by_id(body.country_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid country selected")

    preferred_language = body.preferred_language
    if preferred_language is not None:
        from app.lang import get_active_languages
        from app.language_tags import match_language_code
        active = await get_active_languages(db)
        # Case-insensitive ('HI' -> 'hi'); the stored spelling is saved.
        preferred_language = match_language_code(preferred_language, active)
        if preferred_language is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Language '{body.preferred_language}' is not available",
            )

    await repo.update_profile(
        user, name=body.name, country_id=body.country_id, preferred_language=preferred_language
    )
    await db.commit()
    return await _user_response(user, db)


@router.get("/me", response_model=UserResponse, summary="Get my profile")
async def get_my_profile(
    current_user: UserInformationModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Return the signed-in user's profile.

    **Requires:** Bearer JWT. The user comes from the token, so no email travels in the URL
    (where it would end up in proxy logs and browser history). Replaces
    `GET /v1/auth/user/{email_id}`.
    """
    return await _user_response(current_user, db)


@router.put("/me", response_model=UserResponse, summary="Update my profile")
async def update_my_profile(
    body: UserUpdateRequest,
    current_user: UserInformationModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Update the signed-in user's name, country and/or preferred language.

    **Requires:** Bearer JWT (the user comes from the token). Replaces
    `PUT /v1/auth/user/{email_id}`.

    **Optional body fields:** `name` (string), `country_id` (UUID from `GET /v1/auth/countries?scope=all`; any country),
    `preferred_language` (BCP 47 code from `GET /v1/auth/countries`).
    Omit a field to leave it unchanged.

    Returns `400` if `country_id` or `preferred_language` is invalid.
    """
    return await _update_own_profile(current_user, body, db)


@router.get("/user/{email_id}", response_model=UserResponse, summary="Get user profile by email",
            deprecated=True)
async def get_user(
    email_id: str,
    current_user: UserInformationModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    **Deprecated:** use `GET /v1/auth/me`. This path puts the email in the URL and will be
    removed once the app has switched.

    Fetch a user's profile by email address.

    **Requires:** Bearer JWT. Users may read only their own profile; admins may read any.

    **Path parameter:** `email_id` — the user's registered email address (URL-encoded if it contains `+` or special characters).

    Returns `403` for another user's email (checked before the lookup, so it does not reveal
    whether that account exists); `404` if an admin asks for an email with no account.
    """
    if _is_own_email(email_id, current_user):
        return await _user_response(current_user, db)
    if not current_user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to read this profile")
    user = await UserRepository(db).get_by_email(email_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return await _user_response(user, db)


@router.put("/user/{email_id}", response_model=UserResponse, summary="Update user profile",
            deprecated=True)
async def update_user(
    email_id: str,
    body: UserUpdateRequest,
    current_user: UserInformationModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    **Deprecated:** use `PUT /v1/auth/me`. This path puts the email in the URL and will be
    removed once the app has switched.

    Update the name, country, and/or preferred language of the calling user.

    **Requires:** Bearer JWT. Users may change only their own profile (admins included).

    **Path parameter:** `email_id` — the caller's own email address.

    **Optional body fields:** `name` (string), `country_id` (UUID from `GET /v1/auth/countries?scope=all`; any country),
    `preferred_language` (BCP 47 code from `GET /v1/auth/countries`).
    Omit a field to leave it unchanged.

    Returns `403` for another user's email; `400` if `country_id` or `preferred_language` is invalid.
    """
    if not _is_own_email(email_id, current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to change this profile")
    return await _update_own_profile(current_user, body, db)


FORGOT_PIN_SENT_MESSAGE = "If an account exists for this email, a link to reset your PIN has been sent to it."


@router.post("/forgot-pin", response_model=ForgotPinResponse, summary="Request a PIN reset link via email")
@limiter.limit("30/minute")
async def forgot_pin(request: Request, body: ForgotPinRequest, background_tasks: BackgroundTasks):
    """
    Email a one-time link to choose a new PIN (O14). The PIN does **not** change here:
    the old PIN keeps working until the user sets a new one on the linked page.

    **Mandatory field:** `email_id`.

    Always answers `200` with the same message, whether or not an account exists, and
    also when the reset is refused or the email can't be sent, so the endpoint can't be
    used to find out which emails are registered. The account lookup and the email run
    after the reply has gone out, so the response time doesn't tell them apart either.
    One email per address per minute (`pin_reset_cooldown`); the per-IP limit is only a
    flood guard, since PWA traffic arrives from the proxy's address. The link works once,
    for 30 minutes, and only for accounts that can log in (not admin-disabled or deleted).
    """
    neutral = ForgotPinResponse(success=True, message=FORGOT_PIN_SENT_MESSAGE)
    if not email_service.is_configured:
        logger.warning("Forgot PIN: SMTP is not configured; no reset link sent")
        return neutral
    if await pin_reset_cooldown.claim(body.email_id):
        background_tasks.add_task(send_pin_reset_link, body.email_id)
    return neutral


async def send_pin_reset_link(email_id: str) -> None:
    """Background part of POST /forgot-pin, after the reply has been sent.

    Uses its own session (the request's is closed by now) and writes nothing: the
    link's token is signed, not stored. Unknown or locked account: nothing happens.
    """
    from app.db.session import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            user, token = await auth_service.forgot_pin(db, email_id)
            if not user:
                return
            sent, send_err = await email_service.send_pin_reset_link_email(
                to_email=user.email_id, user_name=user.name, token=token,
                minutes=auth_service.PIN_RESET_LINK_MINUTES,
            )
            if not sent:
                logger.error("Forgot PIN: reset link email failed for user id=%s (%s)", user.id, send_err)
    except Exception:
        logger.exception("Forgot PIN: background task failed")


# ── PIN reset page (the link in the email, O14) ──────────────────────────────
# Plain HTML from the API, like the e-mail verification page: no PWA screen needed.
# GET only shows the form (mail scanners open links in advance); POST uses the link.

_RESET_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",          # the token is in the URL
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
}


def _reset_page(title: str, body: str, status_code: int = 200, tone: str = "info") -> HTMLResponse:
    bg, fg = {"ok": ("#d1e7dd", "#0f5132"), "warn": ("#fff3cd", "#856404")}.get(tone, ("#ffffff", "#1d2420"))
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>RationSmart · {html_escape(title)}</title></head>
<body style="font-family:Arial,sans-serif;max-width:460px;margin:40px auto;padding:0 16px">
<div style="background:{bg};border-radius:10px;padding:28px;box-shadow:0 2px 8px rgba(0,0,0,.1)">
<h2 style="color:{fg};margin-top:0">{html_escape(title)}</h2>{body}</div></body></html>"""
    return HTMLResponse(content=page, status_code=status_code, headers=_RESET_PAGE_HEADERS)


def _reset_form(token: str, error: Optional[str] = None, status_code: int = 200) -> HTMLResponse:
    field = ('style="width:100%;box-sizing:border-box;font-size:22px;letter-spacing:6px;padding:10px;'
             'margin:4px 0 14px;border:1px solid #bbb;border-radius:6px" type="password" '
             'inputmode="numeric" pattern="[0-9]{6}" maxlength="6" minlength="6" required autocomplete="new-password"')
    err = (f'<p style="color:#b3261e;background:#fbe9e7;padding:10px;border-radius:6px">{html_escape(error)}</p>'
           if error else "")
    body = f"""{err}<p style="color:#555">Choose a new 6-digit PIN. Your current PIN works until you save.</p>
<form method="post" action="reset-pin-link">
<input type="hidden" name="token" value="{html_escape(token, quote=True)}">
<label for="new_pin">New PIN</label><input id="new_pin" name="new_pin" {field}>
<label for="confirm_pin">Confirm PIN</label><input id="confirm_pin" name="confirm_pin" {field}>
<button type="submit" style="width:100%;background:#2c5aa0;color:#fff;border:0;border-radius:6px;padding:14px;font-size:16px;font-weight:bold">Save new PIN</button>
</form>"""
    return _reset_page("Set a new PIN", body, status_code)


def _reset_link_invalid(message: str) -> HTMLResponse:
    return _reset_page("Link expired", f'<p style="color:#555">{html_escape(message)}</p>', 400, "warn")


@router.get("/reset-pin-link", response_class=HTMLResponse,
            summary="PIN reset page (the link in the Forgot PIN email)")
async def reset_pin_link_page(token: str = Query("", max_length=2048), db: AsyncSession = Depends(get_db)):
    """
    Show the form to choose a new PIN. Changes nothing (mail scanners open links in
    advance); an expired, used or invalid link shows an error page (`400`).
    """
    user, error = await auth_service.check_pin_reset_token(db, token)
    if not user:
        return _reset_link_invalid(error)
    return _reset_form(token)


@router.post("/reset-pin-link", response_class=HTMLResponse,
             summary="Save the new PIN from the reset page")
@limiter.limit("10/minute")
async def reset_pin_link_submit(
    request: Request,
    token: str = Form("", max_length=2048),
    new_pin: str = Form("", max_length=12),
    confirm_pin: str = Form("", max_length=12),
    db: AsyncSession = Depends(get_db),
):
    """
    Set the new PIN (6 digits, typed twice). The link then stops working, the old PIN is
    refused and every earlier login ends. Bad PINs show the form again (`400`); a bad
    link shows the expired page (`400`).
    """
    user, error, link_ok = await auth_service.reset_pin_with_token(db, token, new_pin, confirm_pin)
    if not user:
        return _reset_form(token, error, 400) if link_ok else _reset_link_invalid(error)
    await db.commit()
    await pin_attempts.clear(user.email_id)   # a reset ends any wrong-PIN lock
    return _reset_page(
        "PIN changed",
        '<p>Your PIN has been changed. Open RationSmart and log in with your new PIN.</p>',
        200, "ok",
    )


@router.post("/change-pin", response_model=ChangePinResponse, summary="Change the current PIN")
@limiter.limit("60/minute")
async def change_pin(
    request: Request,
    body: ChangePinRequest,
    current_user: UserInformationModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Change the signed-in user's PIN by supplying the current PIN and a new 6-digit PIN.

    **Requires:** Bearer JWT in `Authorization` header (`401` without one).

    **Mandatory fields:** `email_id` (must be the signed-in user's own address, else `403`),
    `current_pin`, `new_pin` (6 digits, must differ from `current_pin`).

    Returns `400` if the current PIN is wrong or the new PIN matches the old one. A wrong
    current PIN is `400`, not `401`: clients read 401 as "session expired".
    `429` + `Retry-After` while the account is locked after too many wrong PINs (see login).
    """
    # The account always comes from the token; the body's email is only cross-checked.
    if body.email_id != (current_user.email_id or "").strip().lower():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only change your own PIN.")
    if body.current_pin == body.new_pin:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="New PIN must differ from current PIN")
    await _claim_pin_attempt(current_user.email_id)
    success, message = await auth_service.change_pin(db, current_user, body.current_pin, body.new_pin)
    if not success:
        await pin_attempts.record_failure(current_user.email_id)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)
    await pin_attempts.clear(current_user.email_id)
    await db.commit()
    return ChangePinResponse(success=True, message=message)


@router.post("/set-new-pin", summary="Upgrade legacy 4-digit PIN to a 6-digit PIN")
@limiter.limit("60/minute")
async def set_new_pin(request: Request, body: SetNewPinRequest, db: AsyncSession = Depends(get_db)):
    """
    One-time PIN migration: upgrade a legacy 4-digit PIN to a new 6-digit bcrypt-hashed PIN.

    **Mandatory fields:** `email_id`, `old_pin` (the existing 4-digit PIN), `new_pin` (6 digits).

    Only needed when `POST /v1/auth/login` returns `requires_pin_reset: true`.
    Returns `400` if the old PIN is incorrect or the new PIN format is invalid.
    `429` + `Retry-After` while the account is locked after too many wrong PINs (see login).
    """
    await _claim_pin_attempt(body.email_id)
    success, message = await auth_service.set_new_pin(db, body.email_id, body.old_pin, body.new_pin)
    if not success:
        await pin_attempts.record_failure(body.email_id)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)
    await pin_attempts.clear(body.email_id)
    await db.commit()
    return {"success": True, "message": message}


@router.get("/verify-email-link", response_class=HTMLResponse,
            summary="One-click email verification (used by the Verify Email button in the registration email)")
async def verify_email_link(token: str, db: AsyncSession = Depends(get_db)):
    """
    Activate a user account by clicking the link in the registration email. No app interaction required.

    **Query parameter:** `token` — the verification token embedded in the email link.

    On success: returns an HTML page confirming the account is active. The user can now open the app and log in.
    On failure: returns an HTML page explaining the error (invalid or expired token).
    """
    user, error = await auth_service.verify_email_token(db, token)
    if not user:
        html = f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:500px;margin:60px auto;text-align:center">
<div style="background:#fff3cd;border-radius:8px;padding:40px;box-shadow:0 2px 8px rgba(0,0,0,.1)">
  <h2 style="color:#856404">Verification Failed</h2>
  <p style="color:#555">{error or 'The verification link is invalid or has expired.'}</p>
  <p style="color:#555;font-size:13px">Please open the RationSmart app and request a new verification email.</p>
</div>
</body></html>"""
        return HTMLResponse(content=html, status_code=400)

    await db.commit()
    html = """<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:500px;margin:60px auto;text-align:center">
<div style="background:#d1e7dd;border-radius:8px;padding:40px;box-shadow:0 2px 8px rgba(0,0,0,.1)">
  <h2 style="color:#0f5132">&#10003; Email Verified!</h2>
  <p style="color:#155724">Your RationSmart account is now active.</p>
  <p style="color:#155724">You can close this page and log in to the app.</p>
</div>
</body></html>"""
    return HTMLResponse(content=html, status_code=200)


@router.post("/verify-email", summary="Verify email address and activate account")
async def verify_email(body: VerifyEmailRequest, db: AsyncSession = Depends(get_db)):
    """
    Consume the one-time token emailed after registration to activate the account and receive a JWT.

    **Mandatory field:** `token` — copied from the verification link sent to the user's email.

    Returns `400` if the token is invalid or already used.
    On success, returns the user profile and a valid JWT (same shape as `POST /v1/auth/login`).
    """
    user, error = await auth_service.verify_email_token(db, body.token)
    if not user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    await db.commit()
    token_info = auth_service.issue_token(user)
    return {
        "success": True,
        "message": "Email verified. Your account is now active.",
        "user": (await _user_response(user, db)).model_dump(),
        "token": token_info,
    }


RESEND_VERIFICATION_SENT_MESSAGE = (
    "If this email is registered and not yet verified, a new verification link has been sent to it."
)


@router.post("/resend-verification", summary="Resend the email verification link")
async def resend_verification(body: ResendVerificationRequest, background_tasks: BackgroundTasks):
    """
    Issue a new one-time verification token and resend the activation email.

    **Mandatory field:** `email_id`.

    Use when the original verification email expired or was not received.
    Always answers `200` with the same message — for an unknown address, an account
    that is already verified, during the cooldown, and when the email can't be sent — so
    the endpoint can't be used to find out which emails are registered. The account
    lookup and the email run after the reply has gone out, so the response time doesn't
    tell them apart either. The new link replaces the old one only once its email has gone out.
    One email per address per minute (`pin_reset_cooldown`, scope `verify_resend`). There
    is deliberately no per-IP limit: PWA traffic arrives from the proxy's one address, so
    one caller could use it up and block resends for every PWA user.
    """
    neutral = {"success": True, "message": RESEND_VERIFICATION_SENT_MESSAGE}
    if not email_service.is_configured:
        # Email would only be simulated: a new token now would silently void the old link.
        logger.warning("Resend verification: SMTP is not configured; link left unchanged")
        return neutral
    if await pin_reset_cooldown.claim(body.email_id, scope=pin_reset_cooldown.VERIFY_RESEND):
        background_tasks.add_task(send_verification_resend, body.email_id)
    return neutral


async def send_verification_resend(email_id: str) -> None:
    """Background part of POST /resend-verification, after the reply has been sent.

    Uses its own session: the request's session is closed by now (same pattern as
    report_service.generate_and_upload_pdf). Unknown or verified address: nothing happens.
    The new token is committed only after its email went out; on a failed send it is
    rolled back, so the previous link keeps working.
    """
    from app.db.session import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            new_token, _error = await auth_service.resend_verification(db, email_id)
            if not new_token:
                return
            user = await UserRepository(db).get_by_email(email_id)
            sent, send_err = await email_service.send_verification_email(
                to_email=user.email_id, user_name=user.name, token=new_token
            )
            if not sent:
                logger.error("Resend verification: email failed (%s); new link undone", send_err)
                await db.rollback()
                return
            await db.commit()
    except Exception:
        logger.exception("Resend verification: background job failed")


@router.get("/email-config", summary="Check email service configuration (admin diagnostic)")
async def email_config(_admin: UserInformationModel = Depends(require_admin_user)):
    """
    Admin-only diagnostic: SMTP settings and a live login test, without sending an email.

    Each call logs in to the mail server, so it must not be open to anonymous callers
    (repeated logins can get the mail account rate-limited). A failed login answers with
    a generic message; the real error goes to the server log. Not for client use.
    """
    return email_service.get_email_config()


from pydantic import BaseModel as _BM


class _PinBody(_BM):
    pin: str


@router.post("/user-delete-account", response_model=UserDeleteAccountResponse,
             summary="Deactivate the authenticated user's own account")
@limiter.limit("60/minute")
async def delete_account(
    request: Request,
    body: _PinBody,
    current_user: UserInformationModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Soft-delete the currently authenticated user's account. The account is deactivated, not permanently erased
    (`deactivated_by = "self"`): the user can come back by registering again with the same email address.

    **Requires:** Bearer JWT in `Authorization` header.

    **Mandatory body field:** `pin` — the user's current 6-digit PIN (confirms intent to delete).

    Returns `400` if the PIN is wrong (the caller is signed in; only the typed PIN is bad —
    same as `POST /v1/auth/change-pin`). `401` is only for a missing or invalid token.
    `429` + `Retry-After` while the account is locked after too many wrong PINs (see login).
    Returns the deactivated user's details on success.
    """
    from datetime import datetime

    await _claim_pin_attempt(current_user.email_id)
    success, message = await auth_service.deactivate_account(db, str(current_user.id), body.pin)
    if not success:
        await pin_attempts.record_failure(current_user.email_id)
        # Not 401: clients read 401 as "session expired" and sign the user out, so a
        # mistyped PIN used to log them out and wipe their in-app work (F25).
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)
    await db.commit()
    await pin_attempts.clear(current_user.email_id)
    return UserDeleteAccountResponse(
        success=True,
        message=message,
        user_id=str(current_user.id),
        user_name=current_user.name or "",
        user_email=current_user.email_id or "",
        deactivated_at=datetime.utcnow(),
    )
