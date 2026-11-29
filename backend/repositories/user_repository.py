import uuid
from datetime import datetime
from typing import Any, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CountryModel, UserInformationModel


class UserRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ── Lookup ────────────────────────────────────────────────────────────────

    async def get_by_email(self, email: str) -> Optional[UserInformationModel]:
        result = await self.db.execute(
            select(UserInformationModel).where(
                UserInformationModel.email_id == email.lower().strip(),
                UserInformationModel.email_id.isnot(None),
            )
        )
        return result.scalars().first()

    async def get_by_id(self, user_id: str, for_update: bool = False) -> Optional[UserInformationModel]:
        """for_update: lock the row until commit and re-read it (account state changes)."""
        try:
            uid = uuid.UUID(str(user_id))
        except ValueError:
            return None
        q = select(UserInformationModel).where(UserInformationModel.id == uid)
        if for_update:
            q = q.with_for_update().execution_options(populate_existing=True)
        result = await self.db.execute(q)
        return result.scalars().first()

    async def get_admin_by_id(self, user_id: str) -> Optional[UserInformationModel]:
        """Returns user only if they have admin privileges."""
        try:
            uid = uuid.UUID(str(user_id))
        except ValueError:
            return None
        result = await self.db.execute(
            select(UserInformationModel).where(
                UserInformationModel.id == uid,
                UserInformationModel.is_admin == True,  # noqa: E712
            )
        )
        return result.scalars().first()

    async def is_admin(self, user_id: str) -> bool:
        user = await self.get_by_id(user_id)
        return bool(user and user.is_admin)

    # ── Create ────────────────────────────────────────────────────────────────

    async def create(
        self,
        name: str,
        email: str,
        pin_hash: str,
        country_id: str,
        is_active: bool = False,
        is_email_verified: bool = False,
        preferred_language: Optional[str] = None,
    ) -> UserInformationModel:
        user = UserInformationModel(
            name=name.strip(),
            email_id=email.lower().strip(),
            pin_hash=pin_hash,
            country_id=country_id,
            is_active=is_active,
            is_email_verified=is_email_verified,
            preferred_language=preferred_language,
        )
        self.db.add(user)
        await self.db.flush()
        return user

    # ── Email verification ────────────────────────────────────────────────────

    async def get_by_email_verify_token(self, token: str) -> Optional[UserInformationModel]:
        """Locks the row until commit: verifying activates the account, and an admin
        disable running at the same moment must not be overwritten (or overwrite it)
        from a stale read. The admin toggle locks the same row."""
        result = await self.db.execute(
            select(UserInformationModel)
            .where(UserInformationModel.email_verify_token == token)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalars().first()

    async def set_email_verification_token(
        self,
        user: UserInformationModel,
        token: str,
        expiry: Any,
    ) -> None:
        user.email_verify_token = token
        user.email_verify_token_exp = expiry
        await self.db.flush()

    async def mark_email_verified(self, user: UserInformationModel) -> None:
        user.is_email_verified = True
        user.is_active = True
        # A returning self-deleted user (F60) is active again: clear the history.
        user.deactivated_by = None
        user.deactivated_at = None
        user.email_verify_token = None
        user.email_verify_token_exp = None
        user.updated_at = datetime.utcnow()
        await self.db.flush()

    # ── Update ────────────────────────────────────────────────────────────────

    async def update_pin_hash(self, user: UserInformationModel, new_hash: str) -> None:
        user.pin_hash = new_hash
        user.updated_at = datetime.utcnow()
        await self.db.flush()

    async def set_pin_after_reset(self, user: UserInformationModel, new_hash: str) -> None:
        """New PIN from the e-mailed reset link (O14): clears the legacy-upgrade flag and
        ends every login made before now (the link may have been used by someone else)."""
        now = datetime.utcnow()
        user.pin_hash = new_hash
        user.requires_pin_reset = False
        user.sessions_valid_after = now
        user.updated_at = now
        await self.db.flush()

    async def update_profile(
        self,
        user: UserInformationModel,
        name: Optional[str] = None,
        country_id: Optional[str] = None,
        preferred_language: Optional[str] = None,
    ) -> UserInformationModel:
        if name is not None:
            user.name = name.strip()
        if country_id is not None:
            user.country_id = country_id
        if preferred_language is not None:
            user.preferred_language = preferred_language
        user.updated_at = datetime.utcnow()
        await self.db.flush()
        return user

    async def deactivate(self, user: UserInformationModel) -> None:
        """The user deleted their own account (F60: they may come back)."""
        now = datetime.utcnow()
        user.is_active = False
        user.deactivated_by = "self"
        user.deactivated_at = now
        # Every login made so far stays dead, even after the user comes back.
        user.sessions_valid_after = now
        user.updated_at = now
        await self.db.flush()

    async def toggle_status(self, user: UserInformationModel, active: bool) -> None:
        """Admin enable / disable. Disabling records 'admin', which keeps the user out."""
        now = datetime.utcnow()
        user.is_active = active
        user.deactivated_by = None if active else "admin"
        user.deactivated_at = None if active else now
        if not active:
            # End all logins, and cancel a pending verification link: using it
            # would otherwise re-activate the account behind the admin's back.
            user.sessions_valid_after = now
            user.email_verify_token = None
            user.email_verify_token_exp = None
        user.updated_at = now
        await self.db.flush()

    async def reregister_self_deleted(
        self, user: UserInformationModel, name: str, pin_hash: str, country_id: str,
        preferred_language: Optional[str] = None,
    ) -> None:
        """Reuse a self-deleted account for a new registration (F60).

        Takes the new name / PIN / country and needs the email verified again;
        the account stays inactive (deactivated_by 'self') until the link is used,
        so only the owner of the address can bring it back. A valid language picked
        on Register replaces the old one (G4); none keeps the old one.
        """
        user.name = name.strip()
        user.pin_hash = pin_hash
        user.country_id = country_id
        if preferred_language is not None:
            user.preferred_language = preferred_language
        user.is_email_verified = False
        user.requires_pin_reset = False
        user.updated_at = datetime.utcnow()
        await self.db.flush()

    async def toggle_admin(self, user: UserInformationModel, is_admin: bool) -> None:
        user.is_admin = is_admin
        user.updated_at = datetime.utcnow()
        await self.db.flush()

    async def list_admins(self) -> List[UserInformationModel]:
        """All users currently flagged as admin. Used to fan out the admin-grant notification."""
        result = await self.db.execute(
            select(UserInformationModel).where(UserInformationModel.is_admin == True)  # noqa: E712
        )
        return result.scalars().all()

    async def list_active_admins(self) -> List[UserInformationModel]:
        """Admins who can receive mail: enabled, email verified, not deactivated
        (by themselves or by an admin). Used for the feed-sync report email."""
        result = await self.db.execute(
            select(UserInformationModel).where(
                UserInformationModel.is_admin == True,  # noqa: E712
                UserInformationModel.is_active == True,  # noqa: E712
                UserInformationModel.is_email_verified == True,  # noqa: E712
                UserInformationModel.deactivated_by.is_(None),
            )
        )
        return result.scalars().all()

    # ── List (admin) ──────────────────────────────────────────────────────────

    async def list_all(
        self,
        skip: int = 0,
        limit: int = 20,
        country_filter: Optional[str] = None,
        status_filter: Optional[str] = None,
        search: Optional[str] = None,
    ) -> Tuple[List, int]:
        """Returns (rows, total_count). Each row has UserInformationModel + country_name label."""
        q = (
            select(UserInformationModel, CountryModel.name.label("country_name"))
            .join(CountryModel, UserInformationModel.country_id == CountryModel.id)
        )

        if country_filter:
            q = q.where(CountryModel.name.ilike(f"%{country_filter}%"))
        if status_filter == "active":
            q = q.where(UserInformationModel.is_active == True)  # noqa: E712
        elif status_filter == "inactive":
            q = q.where(UserInformationModel.is_active == False)  # noqa: E712
        if search:
            q = q.where(
                UserInformationModel.name.ilike(f"%{search}%")
                | UserInformationModel.email_id.ilike(f"%{search}%")
            )

        count_result = await self.db.execute(
            select(func.count()).select_from(q.subquery())
        )
        total = count_result.scalar_one()

        rows_result = await self.db.execute(q.offset(skip).limit(limit))
        rows = rows_result.all()
        return rows, total

    # ── Countries ─────────────────────────────────────────────────────────────

    async def get_all_countries(self) -> List[CountryModel]:
        result = await self.db.execute(
            select(CountryModel)
            .where(CountryModel.is_active == True)  # noqa: E712
            .order_by(CountryModel.name)
        )
        return result.scalars().all()

    async def get_all_countries_unfiltered(self) -> List[CountryModel]:
        """All countries regardless of is_active status (admin listing)."""
        result = await self.db.execute(
            select(CountryModel).order_by(CountryModel.name)
        )
        return result.scalars().all()

    async def get_country_by_id(self, country_id: str) -> Optional[CountryModel]:
        result = await self.db.execute(
            select(CountryModel).where(CountryModel.id == country_id)
        )
        return result.scalars().first()

    async def get_country_by_name(self, name: str) -> Optional[CountryModel]:
        result = await self.db.execute(
            select(CountryModel).where(CountryModel.name.ilike(name))
        )
        return result.scalars().first()

    async def toggle_country_status(self, country: CountryModel, active: bool) -> None:
        country.is_active = active
        country.updated_at = datetime.utcnow()
        await self.db.flush()
