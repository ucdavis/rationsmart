"""
Auth service for RationSmart v4.0.

Covers PIN hashing/generation (Tasks 1.5+1.6), business-logic functions
(register, login, forgot_pin, change_pin, deactivate), and JWT helpers
(issue_token, verify_token) added in Task 2.6.
"""
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import bcrypt as _bcrypt
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import UserInformationModel
from repositories.user_repository import UserRepository

logger = logging.getLogger(__name__)


# ── PIN primitives ────────────────────────────────────────────────────────────

def generate_pin() -> str:
    """Cryptographically secure random 6-digit PIN (100000–999999)."""
    return str(secrets.randbelow(900000) + 100000)


def hash_pin(pin: str) -> str:
    """Bcrypt-hash a PIN. Always produces a $2b$ prefixed string."""
    return _bcrypt.hashpw(pin.encode(), _bcrypt.gensalt()).decode()


def verify_pin(pin: str, hashed_pin: str) -> bool:
    """
    Verify a PIN against a stored hash.

    Supports two formats transparently:
    - Bcrypt ($2b$ prefix): new v4.0 hashes for 6-digit PINs.
    - Legacy SHA-256 (32-char hex salt + 64-char hex digest): old 4-digit PINs.
    """
    if hashed_pin.startswith("$2b$"):
        return verify_bcrypt_pin(pin, hashed_pin)
    # Legacy SHA-256 path
    if len(hashed_pin) < 96:
        return False
    salt, stored = hashed_pin[:32], hashed_pin[32:]
    computed = hashlib.sha256(f"{pin}{salt}".encode()).hexdigest()
    return secrets.compare_digest(computed, stored)


def verify_bcrypt_pin(pin: str, hashed_pin: str) -> bool:
    """Bcrypt-only check: False for any other hash format, never the legacy path.

    For callers that must not accept an old 4-digit SHA-256 PIN (the admin
    gate of scripts_2/db_reset.py).
    """
    if not hashed_pin.startswith("$2b$"):
        return False
    return _bcrypt.checkpw(pin.encode(), hashed_pin.encode())


def is_legacy_hash(hashed_pin: str) -> bool:
    """Returns True when the stored hash is the old SHA-256 format."""
    return not hashed_pin.startswith("$2b$")


# One answer for "no such account" and "wrong PIN" (same words the PWA shows for a 401),
# so neither login nor set-new-pin tells which emails are registered.
LOGIN_FAILED = "Email or PIN is incorrect."

# bcrypt hash (default cost 12, like hash_pin) of a random 32-character secret no PIN can
# match. Checked when there is no account, so an unknown email takes as long as a wrong
# PIN. A constant, so importing this module costs no bcrypt round.
_DUMMY_PIN_HASH = "$2b$12$7FhebJ09dMSPzBHvfKvMv.IYnARXR6N3ijO1.ANsgncW86//OM4TC"


def _burn_pin_check(pin: str) -> None:
    """Spend one real bcrypt check on a hash nothing matches (timing only)."""
    verify_bcrypt_pin(pin, _DUMMY_PIN_HASH)


# ── Business logic ────────────────────────────────────────────────────────────

_EMAIL_VERIFY_TOKEN_HOURS = 24


async def _registration_language(db: AsyncSession, language: Optional[str]) -> Optional[str]:
    """The stored code of an active language named by `language`, else None (G4).

    Same rule as the profile update (case-insensitive match against the active
    languages), but a miss is only logged: registration must never fail on it. The
    country lists also offer linked languages that are not active yet.
    """
    if not language or not language.strip():
        return None
    from app.lang import get_active_languages
    from app.language_tags import match_language_code

    code = match_language_code(language.strip(), await get_active_languages(db))
    if code is None:
        logger.warning("Register: language %r is not active; preferred_language left empty", language[:35])
    return code


async def register(
    db: AsyncSession,
    name: str,
    email: str,
    pin: str,
    country_id: str,
    language: Optional[str] = None,
) -> Tuple[Optional[UserInformationModel], Optional[str], Optional[str]]:
    """
    Create a new (unverified) user account and return a verification token.

    `language` (G4) becomes the user's preferred_language when it names an active
    language; anything else is ignored and logged, so a bad code never blocks an account.

    Returns (user, None, verify_token) on success or (None, error_message, None) on failure.
    Caller must commit the session after sending the verification email.
    """
    repo = UserRepository(db)

    existing = await repo.get_by_email(email)
    # A user who deleted their own account may come back by registering again
    # (F60). Any other existing account - active, pending verification, or
    # disabled by an admin - still blocks the address.
    if existing and existing.deactivated_by != "self":
        return None, "Email address already registered", None

    if not await repo.get_country_by_id(country_id):
        return None, "Invalid country selected", None

    preferred_language = await _registration_language(db, language)

    if existing:
        # Same account, so the user's saved reports and custom feeds come back.
        # It stays inactive until the new verification link is used.
        user = existing
        await repo.reregister_self_deleted(
            user, name=name, pin_hash=hash_pin(pin), country_id=country_id,
            preferred_language=preferred_language,
        )
    else:
        user = await repo.create(
            name=name,
            email=email,
            pin_hash=hash_pin(pin),
            country_id=country_id,
            is_active=False,
            is_email_verified=False,
            preferred_language=preferred_language,
        )

    verify_token = secrets.token_urlsafe(48)
    expiry = datetime.now(timezone.utc) + timedelta(hours=_EMAIL_VERIFY_TOKEN_HOURS)
    await repo.set_email_verification_token(user, verify_token, expiry)

    logger.info(
        "User %s (unverified): %s (id=%s)",
        "re-registered" if existing else "registered", email, user.id,
    )
    return user, None, verify_token


async def login(
    db: AsyncSession,
    email: str,
    pin: str,
) -> Tuple[Optional[UserInformationModel], Optional[str], bool]:
    """
    Authenticate a user.

    Returns (user, None, requires_pin_reset) on success,
            (None, error_message, False) on failure.

    requires_pin_reset=True when the user authenticated with a legacy 4-digit
    SHA-256 hash — the router must force them through SetNewPin before issuing
    a JWT (Task 2.7 migration gate).
    """
    repo = UserRepository(db)
    user = await repo.get_by_email(email)

    if not user or not user.pin_hash:
        _burn_pin_check(pin)
        return None, LOGIN_FAILED, False

    # PIN before account state (F27): only someone who knows the PIN learns that
    # the account is unverified, deleted or disabled; a wrong PIN looks the same for all.
    if not verify_pin(pin, user.pin_hash):
        return None, LOGIN_FAILED, False

    # An admin block wins over "verify your email": its link is refused anyway.
    if user.deactivated_by == "admin":
        return None, "ACCOUNT_DISABLED", False

    if not user.is_email_verified:
        return None, "EMAIL_NOT_VERIFIED", False

    if not user.is_active:
        return None, ("ACCOUNT_DELETED" if user.deactivated_by == "self" else "ACCOUNT_DISABLED"), False

    needs_reset = is_legacy_hash(user.pin_hash)
    return user, None, needs_reset


# ── Forgot PIN: one-time reset link (O14) ─────────────────────────────────────
#
# Forgot PIN used to set a random PIN at once and e-mail it in plain text. Now it
# e-mails a link to a backend page where the user chooses the new PIN; nothing
# changes until then. The link carries a signed token (no DB column, no migration):
#   - signed with a key derived from jwt_secret_key, so it can never pass as a login
#     token (and a login token can never pass as a reset token);
#   - `pfp` = fingerprint of the PIN hash it was issued for: once the PIN changes,
#     every older link is dead, which makes each link single-use;
#   - expires after PIN_RESET_LINK_MINUTES.

PIN_RESET_LINK_MINUTES = 30
_PIN_RESET_PURPOSE = "pin_reset"
_PIN_RESET_ALG = "HS256"
PIN_RESET_LINK_INVALID = "This link has expired or was already used. Open RationSmart and tap 'Forgot PIN' again."


def _pin_reset_key() -> str:
    from app.config import settings
    return hmac.new(settings.jwt_secret_key.encode(), b"rationsmart/pin-reset/v1", hashlib.sha256).hexdigest()


def _pin_fingerprint(pin_hash: Optional[str]) -> str:
    return hashlib.sha256((pin_hash or "").encode()).hexdigest()[:16]


def can_reset_pin(user: UserInformationModel) -> bool:
    """Accounts that can log in once they have a new PIN: active ones and ones still
    waiting for e-mail verification. Not admin-disabled or self-deleted accounts
    (their login is refused whatever the PIN), nor older inactive rows without a reason."""
    if user.deactivated_by is not None:
        return False
    return bool(user.is_active) or not bool(user.is_email_verified)


def issue_pin_reset_token(user: UserInformationModel) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user.id),
        "purpose": _PIN_RESET_PURPOSE,
        "pfp": _pin_fingerprint(user.pin_hash),
        "iat": now,
        "exp": now + timedelta(minutes=PIN_RESET_LINK_MINUTES),
    }
    import jwt
    return jwt.encode(payload, _pin_reset_key(), algorithm=_PIN_RESET_ALG)


async def forgot_pin(
    db: AsyncSession,
    email: str,
) -> Tuple[Optional[UserInformationModel], Optional[str]]:
    """
    Make a PIN reset link token for `email` (O14). Changes nothing in the database.

    Returns (user, token), or (None, None) when there is no account for the address or
    the account can't log in (admin-disabled, self-deleted). The caller replies with the
    same neutral message either way.
    """
    user = await UserRepository(db).get_by_email(email)
    if not user or not can_reset_pin(user):
        return None, None
    return user, issue_pin_reset_token(user)


async def check_pin_reset_token(
    db: AsyncSession, token: Optional[str], for_update: bool = False
) -> Tuple[Optional[UserInformationModel], Optional[str]]:
    """The account a reset link belongs to, or (None, PIN_RESET_LINK_INVALID).

    Refuses a bad signature, another kind of token, an expired link, a link whose PIN
    has changed since (already used), and an account that can no longer log in.
    """
    import jwt
    if not token or len(token) > 2048:
        return None, PIN_RESET_LINK_INVALID
    try:
        claims = jwt.decode(token, _pin_reset_key(), algorithms=[_PIN_RESET_ALG],
                            options={"require": ["exp", "sub", "purpose", "pfp"]})
    except jwt.PyJWTError:
        return None, PIN_RESET_LINK_INVALID
    if claims.get("purpose") != _PIN_RESET_PURPOSE:
        return None, PIN_RESET_LINK_INVALID
    user = await UserRepository(db).get_by_id(str(claims["sub"]), for_update=for_update)
    if (not user or not can_reset_pin(user)
            or not hmac.compare_digest(str(claims["pfp"]), _pin_fingerprint(user.pin_hash))):
        return None, PIN_RESET_LINK_INVALID
    return user, None


async def reset_pin_with_token(
    db: AsyncSession, token: Optional[str], new_pin: Optional[str], confirm_pin: Optional[str]
) -> Tuple[Optional[UserInformationModel], Optional[str], bool]:
    """Set the PIN chosen on the reset page. Returns (user, error, link_ok).

    link_ok is False when the link itself is bad (show the expired page), True when only
    the PINs need fixing (show the form again). On success the PIN changes, the legacy
    reset flag clears and every earlier login ends. Caller must commit.
    """
    user, error = await check_pin_reset_token(db, token, for_update=True)
    if not user:
        return None, error, False
    if not new_pin or not new_pin.isascii() or not new_pin.isdigit() or len(new_pin) != 6:
        return None, "Your PIN must be exactly 6 digits.", True
    if new_pin != confirm_pin:
        return None, "The two PINs do not match.", True
    await UserRepository(db).set_pin_after_reset(user, hash_pin(new_pin))
    logger.info("PIN reset through the e-mail link for user id=%s", user.id)
    return user, None, True


async def change_pin(
    db: AsyncSession,
    user: UserInformationModel,
    current_pin: str,
    new_pin: str,
) -> Tuple[bool, str]:
    """
    Change the signed-in user's PIN after checking the current one.

    `user` comes from the caller's JWT. The account used to be looked up by the email in
    the request body with no login at all, so anyone could guess any account's PIN here
    and replace it.

    Returns (True, message) on success, (False, error) on a wrong current PIN.
    Caller must commit.
    """
    if not user.pin_hash or not verify_pin(current_pin, user.pin_hash):
        return False, "Current PIN is incorrect."

    repo = UserRepository(db)
    await repo.update_pin_hash(user, hash_pin(new_pin))
    return True, "PIN changed successfully"


async def set_new_pin(
    db: AsyncSession,
    email: str,
    old_pin: str,
    new_pin: str,
) -> Tuple[bool, str]:
    """
    PIN migration gate (Task 2.7): verify legacy 4-digit PIN and upgrade to
    a 6-digit bcrypt hash.

    Returns (True, message) on success, (False, error) on failure.
    Caller must commit.
    """
    # Unknown email, an already upgraded PIN and a wrong old PIN all get LOGIN_FAILED, so
    # this anonymous endpoint tells nothing about which emails are registered.
    repo = UserRepository(db)
    user = await repo.get_by_email(email)
    if not user or not user.pin_hash or not is_legacy_hash(user.pin_hash):
        _burn_pin_check(old_pin)
        return False, LOGIN_FAILED

    if not verify_pin(old_pin, user.pin_hash):
        return False, LOGIN_FAILED

    await repo.update_pin_hash(user, hash_pin(new_pin))
    return True, "PIN upgraded successfully"


async def deactivate_account(
    db: AsyncSession,
    user_id: str,
    pin: str,
) -> Tuple[bool, str]:
    """
    Deactivate a user account after PIN verification.

    Returns (True, message) on success, (False, error) on failure.
    Caller must commit.
    """
    repo = UserRepository(db)
    user = await repo.get_by_id(user_id)
    if not user:
        return False, "User not found."

    if not verify_pin(pin, user.pin_hash):
        return False, "Invalid PIN."

    if not user.is_active:
        return True, "Account is already inactive."

    await repo.deactivate(user)
    logger.info("Account deactivated: %s", user_id)
    return True, "Account deactivated successfully"


async def is_admin(db: AsyncSession, user_id: str) -> bool:
    return await UserRepository(db).is_admin(user_id)


# ── Email verification (Task 2.7) ─────────────────────────────────────────────

async def verify_email_token(
    db: AsyncSession,
    token: str,
) -> Tuple[Optional[UserInformationModel], Optional[str]]:
    """
    Consume an email-verification token and activate the user.

    Returns (user, None) on success, (None, error_message) on failure.
    Caller must commit.
    """
    repo = UserRepository(db)
    user = await repo.get_by_email_verify_token(token)

    if not user:
        return None, "Verification link is invalid or has already been used."

    # Admin disable cancels pending links; this also guards a link issued
    # around that moment. Verifying must never undo an admin's block.
    if user.deactivated_by == "admin":
        return None, "This account is disabled. Please contact the administrator."

    expiry = user.email_verify_token_exp
    if expiry is None or datetime.now(timezone.utc) > expiry:
        return None, "Verification link has expired. Please request a new one."

    await repo.mark_email_verified(user)
    logger.info("Email verified: %s (id=%s)", user.email_id, user.id)
    return user, None


async def resend_verification(
    db: AsyncSession,
    email: str,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Generate a fresh verification token for an unverified user.

    Returns (new_token, None) on success, (None, error_message) on failure.
    Caller must commit after sending the email.
    """
    repo = UserRepository(db)
    user = await repo.get_by_email(email)

    if not user:
        # Deliberate vague response — don't reveal whether the email is registered
        return None, "If that email is registered and unverified, a new link has been sent."

    if user.is_email_verified:
        return None, "This account is already verified. Please log in."

    new_token = secrets.token_urlsafe(48)
    expiry = datetime.now(timezone.utc) + timedelta(hours=_EMAIL_VERIFY_TOKEN_HOURS)
    await repo.set_email_verification_token(user, new_token, expiry)

    logger.info("Resent verification email: %s (id=%s)", email, user.id)
    return new_token, None


# ── JWT helpers (Task 2.6) ────────────────────────────────────────────────────

def issue_token(user: UserInformationModel) -> Dict[str, Any]:
    """Issue a JWT for an authenticated user. Returns token info dict."""
    from app.config import settings
    import jwt

    now = datetime.now(timezone.utc)
    expire_minutes = settings.jwt_access_token_expire_minutes
    payload = {
        "sub": str(user.id),
        "email": user.email_id,
        "is_admin": user.is_admin,
        "iat": now,
        "exp": now + timedelta(minutes=expire_minutes),
        # Unique per token: without it two logins in the same second get the same
        # token, so logging one out (app/token_revocation.py) revoked the other.
        "jti": secrets.token_hex(16),
    }
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expire_minutes * 60,
    }


def decode_token(token: str) -> Dict[str, Any]:
    """Decode and validate a JWT. Raises jwt.InvalidTokenError on failure."""
    from app.config import settings
    import jwt

    return jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
