"""CLIMDES feed-library sync service (plan v2 §9 / UC-4).

fetch_feed_library()  — HTTP GET on the configured endpoint (auth header per
                        config) returning the .xlsx bytes, held in memory.
sync_feed_library()   — the full run: due-gate → fetch → parse → per-row
                        upsert into `feeds` (keyed on fd_code, D5; names unique
                        and never renamed, U1-U4) + local-name translations via
                        translation_service (D13/D15) → log.

Transaction note: unlike request-path services (flush-only), this service
COMMITS — it runs on a Celery worker session it owns, and the 'running' log
row must be visible to pollers before the run finishes.

i18n invariants honoured here: I1 (English fd_name overwritten in place, never
translated), I3 (no 'en' translation rows), I4/I5 (languages must be
registered + active + assigned to the feed's country — never auto-created).
"""
import io
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone  # noqa: F401 (date used in annotations)
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, Optional, Tuple

import httpx
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.language_tags import match_language_code, try_canonical_language_tag
from middleware.logging_config import bind_log_context
from repositories.feed_repository import (
    FeedRepository,
    is_feed_name_conflict,
    normalize_feed_name,
)
from repositories.feed_sync_repository import STALE_RUN_AFTER, FeedSyncRepository, hold_sync_lock
from repositories.language_repository import LanguageRepository
from repositories.translation_repository import TranslationRepository
from repositories.user_repository import UserRepository
from services import translation_service
from services.feed_service import (
    _NUMERIC_COLUMNS,
    make_unique_feed_code,
    resolve_taxonomy,
    stable_feed_uuid,
)
from services.text_cleaning import clean_local_name, clean_text

logger = logging.getLogger(__name__)

# File-level mandatory headers (D14): missing any one aborts the whole run.
#
# fd_type/fd_category joined this set after D18 (taxonomy validation) made them
# required per row: every row is skipped without them, so a file omitting the
# columns entirely is a malformed file, not a data-quality problem. Guarding
# them here turns "success, every row skipped, nothing imported" into a failure
# that names the missing column. Cell-level blanks remain a row-level skip
# (D18) — this checks only that the columns exist.
MANDATORY_COLUMNS = {
    "fd_code", "fd_name", "fd_country_name", "fd_language_cd",
    "fd_type", "fd_category",
}

# D24: decimal-comma numerics ("88,8") are a locale artifact, not junk.
_DECIMAL_COMMA_RE = re.compile(r"^\d+,\d+$")

FETCH_TIMEOUT_SECONDS = 120.0

# The feed number columns are NUMERIC(10,2): compare values at that scale.
_TWO_PLACES = Decimal("0.01")


class FeedSyncFetchError(Exception):
    """Endpoint unreachable / non-200 / non-Excel payload."""

    def __init__(self, message: str, http_status: Optional[int] = None):
        super().__init__(message)
        self.http_status = http_status


# ── Fetch ─────────────────────────────────────────────────────────────────────

def _build_auth_headers(config) -> Dict[str, str]:
    if config.auth_type == "bearer" and config.auth_token:
        return {"Authorization": f"Bearer {config.auth_token}"}
    if config.auth_type == "api_key" and config.auth_token:
        return {(config.auth_header_name or "X-API-Key"): config.auth_token}
    return {}


async def fetch_feed_library(config) -> Tuple[bytes, int]:
    """GET the Feed Library .xlsx from CLIMDES. Returns (bytes, http_status).

    Raises FeedSyncFetchError on network failure, non-200, or a payload that
    is not an .xlsx (guards against HTML error pages served with 200).
    """
    try:
        async with httpx.AsyncClient(
            timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            response = await client.get(
                config.endpoint_url, headers=_build_auth_headers(config)
            )
    except httpx.HTTPError as exc:
        raise FeedSyncFetchError(f"CLIMDES endpoint unreachable: {exc}") from exc

    if response.status_code != 200:
        raise FeedSyncFetchError(
            f"CLIMDES endpoint returned HTTP {response.status_code}",
            http_status=response.status_code,
        )

    content = response.content
    # .xlsx is a ZIP container — must start with the 'PK' magic bytes.
    if not content or not content.startswith(b"PK"):
        raise FeedSyncFetchError(
            "CLIMDES response is not a valid Excel (.xlsx) file",
            http_status=response.status_code,
        )
    return content, response.status_code


# ── Cell helpers ──────────────────────────────────────────────────────────────

def _cell_raw(row, column: str) -> str:
    """Series.get + NaN-safe strip → '' for blank/missing cells (no cleaning)."""
    import pandas as pd

    value = row.get(column)
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _cell_str(row, column: str, keep_joiners: bool = False) -> str:
    """Like _cell_raw, plus invisible-character cleaning.

    Invisible characters are dropped and no-break spaces become spaces
    (services/text_cleaning.py), so names, codes and local names are stored
    as they read. `keep_joiners` is for the local-language name only.

    Values used to look up stored rows (code, country, type/category, name
    collision) are tried cleaned and, when different, as _cell_raw: a row
    stored before cleaning existed may still hold the characters, and must
    keep matching. If the two find different stored rows, the import row
    fails as ambiguous rather than picking one.
    """
    return clean_text(_cell_raw(row, column), keep_joiners=keep_joiners)


def _coerce_numeric(value) -> Tuple[bool, Optional[float]]:
    """(ok, float|None). Blank → (True, None); '88,8' → (True, 88.8) per D24."""
    import pandas as pd

    if value is None or (not isinstance(value, str) and pd.isna(value)) or value == "":
        return True, None
    if isinstance(value, (int, float)):
        return True, float(value)
    text = clean_text(str(value))
    if not text:
        return True, None
    if _DECIMAL_COMMA_RE.match(text):
        text = text.replace(",", ".")
    try:
        return True, float(text)
    except ValueError:
        return False, None


def _db_number(value):
    """`value` as a NUMERIC(10,2) column stores it (Postgres rounds half away
    from zero). Anything that is not a number is returned unchanged, so it
    compares as different from a number."""
    if value is None:
        return None
    try:
        return Decimal(str(value)).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return value


def _stored_number(value):
    """The number an import writes: rounded once to 2 decimals, half away from
    zero, on the value as written in the file (spec rule R11: 1.235 -> 1.24).

    Returned as the float nearest to that 2-decimal value, which Postgres stores
    exactly at NUMERIC(10,2). Rounding here, not in Postgres, matters: the
    driver converts a float exactly (1.005 is 1.00499...), which would store
    1.00, while the comparison in feed_changes must see the same value as the
    write. Non-numbers (NaN, inf) are returned unchanged, as before.
    """
    rounded = _db_number(value)
    return float(rounded) if isinstance(rounded, Decimal) else rounded


def _same_value(old, new) -> bool:
    """Equality for the text, id and number values an import writes. UUIDs are
    compared as text, because one side may arrive as a string."""
    if isinstance(old, uuid.UUID) or isinstance(new, uuid.UUID):
        old = None if old is None else str(old)
        new = None if new is None else str(new)
    return old == new


def feed_changes(feed, data: Dict[str, Any], country_id) -> bool:
    """True if writing `data` (and the country link) would change the stored feed.

    A feed whose values all match is neither written nor counted as updated, so
    "Updated" in Run History means a real change. Numbers are compared at the
    column's scale (88.8 == 88.80); the import already rounded them with
    _stored_number, so the comparison sees exactly what the write stores.
    `None` equals only `None`. When in doubt the answer is "changed", which
    writes the row as before.
    """
    if not _same_value(feed.fd_country_id, country_id):
        return True
    for key, new in data.items():
        old = getattr(feed, key, None)
        if key in _NUMERIC_COLUMNS:
            if _db_number(old) != _db_number(new):
                return True
        elif not _same_value(old, new):
            return True
    return False


def next_scheduled_run(sync_day_of_week: int, today) -> "date":
    """Date of the next 00:00 tick matching the sync day, strictly after today
    (today's own tick has already fired by the time anyone can ask)."""
    days_ahead = (sync_day_of_week - today.weekday()) % 7
    return today + timedelta(days=days_ahead or 7)


def _is_due(config, now: datetime) -> Tuple[bool, str]:
    """Scheduled-run due-gate (D3): enabled AND day matches AND not run today."""
    if not config.scheduler_enabled:
        return False, "scheduler disabled"
    if now.weekday() != config.sync_day_of_week:
        return False, (
            f"today (weekday {now.weekday()}) is not the sync day "
            f"(weekday {config.sync_day_of_week})"
        )
    if config.last_success_at is not None:
        last = config.last_success_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if last.astimezone(timezone.utc).date() == now.date():
            return False, "a successful run already completed today"
    return True, "due"


# ── Sync ──────────────────────────────────────────────────────────────────────

async def sync_feed_library(
    db: AsyncSession,
    force: bool = False,
    log_id=None,
    triggered_by=None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Run one sync. force=True (manual) bypasses the due-gate; log_id, when
    given, is a pre-created 'running' log row (manual flow, UC-3).

    Returns a summary dict: {"ran": bool, "reason"?, "log_id"?, counts...}.
    """
    now = now or datetime.now(timezone.utc)
    if log_id is not None:
        try:
            log_id = uuid.UUID(str(log_id))  # Celery kwargs arrive as str
        except (TypeError, ValueError):
            return {"ran": False, "reason": f"invalid log_id {log_id!r}"}
    sync_repo = FeedSyncRepository(db)

    config = await sync_repo.get_config()
    if config is None:
        logger.error("feed_sync_config singleton row is missing")
        return {"ran": False, "reason": "sync config not found"}

    if not force:
        due, reason = _is_due(config, now)
        if not due:
            logger.info("Feed sync tick: not due (%s)", reason)
            return {"ran": False, "reason": reason}

    # From here on a scheduled run is due today: if it cannot start, the result
    # says so (`not_started`), and the admins are emailed (feed_sync_notify).
    if not (config.endpoint_url or "").strip():
        logger.warning("Feed sync: endpoint URL not configured — skipping")
        return _not_started({"ran": False, "reason": "endpoint URL not configured"}, force)

    # Overlap guard: refuse if another run is in progress (plan §8).
    running = await sync_repo.get_running_log()
    if running is not None and (log_id is None or running.id != log_id):
        logger.warning("Feed sync: another run is already in progress — skipping")
        return _not_started({"ran": False, "reason": "another run is already in progress"}, force)

    # The row check above is for the admin panel; the lock is the guarantee
    # that no other run writes feeds while this one does.
    async with hold_sync_lock(db.bind) as locked:
        if not locked:
            return _not_started(await _refuse_locked(db, log_id), force or log_id is not None)
        return await _sync_locked(db, sync_repo, config, force, log_id, triggered_by)


def _not_started(result: Dict[str, Any], force: bool) -> Dict[str, Any]:
    """Mark a due scheduled run that could not start (the admins get a "did not
    run" email). A manual run is never marked: its admin sees the refusal."""
    if not force:
        result["not_started"] = True
    return result


async def _sync_locked(db, sync_repo, config, force, log_id, triggered_by) -> Dict[str, Any]:
    """The sync itself, run while holding the sync lock."""
    if log_id is not None:
        log = await sync_repo.get_log(log_id)
        if log is None:
            return {"ran": False, "reason": f"log {log_id} not found"}
    else:
        log = await sync_repo.create_log(
            "manual" if force else "scheduled", triggered_by=triggered_by
        )
        await db.commit()  # make the 'running' row visible to pollers

    log_uuid = log.id
    bind_log_context(feed_sync_log_id=str(log_uuid))  # logging plan B11
    source = None  # (bytes, file name) once downloaded, for the admins' email
    try:
        # ── Fetch ────────────────────────────────────────────────────────────
        # Fetch failures are the only retryable kind (D23) — the Celery task
        # retries them with backoff, reusing this run's log row.
        try:
            content, http_status = await fetch_feed_library(config)
        except FeedSyncFetchError as exc:
            await sync_repo.finalize_log(
                log, "failed", error_message=str(exc), http_status=exc.http_status
            )
            await sync_repo.touch_last_run(config, success=False)
            await db.commit()
            logger.error("Feed sync failed: %s", exc)
            return {
                "ran": True, "log_id": str(log.id), "status": "failed",
                "error": str(exc), "retryable": True,
            }

        source = (content, f"climdes-feed-library-{datetime.now(timezone.utc):%Y-%m-%d}.xlsx")
        result = await _run_import_pipeline(db, content, log, http_status=http_status)
        await sync_repo.touch_last_run(config, success=(result.get("status") == "success"))
        await db.commit()
        # The downloaded file goes to the admins' email (feed_sync_tasks pops it:
        # bytes must never reach the Celery result backend).
        result[SOURCE_FILE_KEY] = source
        return result
    except Exception as exc:
        await close_crashed_run(db, log_uuid, exc)
        tag_crashed_run(exc, log_uuid, source)
        raise


async def _refuse_locked(db: AsyncSession, log_id) -> Dict[str, Any]:
    """Another run holds the sync lock. A manual run's row was created by the
    API before dispatch, so close it instead of leaving it 'running'."""
    logger.warning("Feed sync: another run holds the sync lock — skipping")
    if log_id is not None:
        await FeedSyncRepository(db).fail_running_log(
            log_id, "Another sync or upload was running; this run did not start."
        )
        await db.commit()
    return {"ran": False, "reason": "another run is already in progress"}


# Result key holding (bytes, file name) of the downloaded CLIMDES file.
SOURCE_FILE_KEY = "_source_file"


def tag_crashed_run(exc: BaseException, log_id, source=None) -> None:
    """Note on the exception which run it stopped (and the downloaded file, if
    any), so the caller can email the admins about that run. The exception is
    re-raised unchanged; the caller drops `feed_sync_source` after use. Celery
    stores only an exception's type and message, never these attributes."""
    try:
        exc.feed_sync_log_id = log_id
        exc.feed_sync_source = source
    except Exception:  # an exception type that refuses attributes
        pass


# ── Shared import pipeline (bulk_upload_changes plan §8 Phase 2) ──────────────
# Used by both the CLIMDES HTTP-fetch sync above and the file-upload fallback
# below — the only difference between the two callers is where `content`
# (the raw .xlsx bytes) came from.

async def _run_import_pipeline(
    db: AsyncSession,
    content: bytes,
    log,
    http_status: Optional[int] = None,
) -> Dict[str, Any]:
    """Parse `content` as a CLIMDES-contract Excel workbook and run the
    validate -> upsert -> translate pipeline (UC-4), finalizing `log`.

    Does NOT commit and does NOT touch `feed_sync_config` — those are the
    caller's responsibility, since only the CLIMDES HTTP path has a config
    (schedule/last-run tracking) to touch; a file-upload run has none.
    """
    import pandas as pd

    sync_repo = FeedSyncRepository(db)

    async def _fail(message: str, retryable: bool = False) -> Dict[str, Any]:
        await sync_repo.finalize_log(
            log, "failed", error_message=message, http_status=http_status
        )
        logger.error("Feed import failed: %s", message)
        return {
            "ran": True, "log_id": str(log.id), "status": "failed",
            "error": message, "retryable": retryable,
        }

    # ── Parse + file-level pre-checks (D14) ──────────────────────────────────
    try:
        df = pd.read_excel(io.BytesIO(content))
    except Exception as exc:
        return await _fail(f"Failed to parse Excel file: {exc}")

    missing = MANDATORY_COLUMNS - set(df.columns)
    if missing:
        return await _fail(
            f"Mandatory column(s) missing from the Feed Library file: "
            f"{', '.join(sorted(missing))} — nothing imported"
        )

    # ── Reference data, loaded once ──────────────────────────────────────────
    feed_repo = FeedRepository(db)
    user_repo = UserRepository(db)
    translation_repo = TranslationRepository(db)
    language_repo = LanguageRepository(db)

    type_by_name, cat_by_type_and_name = await feed_repo.get_active_taxonomy_maps()
    active_languages = {
        lang.code for lang in await language_repo.get_all() if lang.is_active
    }

    country_cache: Dict[str, Optional[Any]] = {}
    country_lang_cache: Dict[str, set] = {}
    # Feeds inserted by this run -> their row number, so a name clash with an
    # earlier row of the same file can say so (unique-names plan §4.2).
    inserted_rows: Dict[Any, int] = {}

    async def _feed_with_name(name: str, raw_name: str, country_id):
        """Stored feed already using this name in this country (names are unique
        per country), trying the cleaned value, then the raw one when different
        (PR #54 pattern)."""
        existing = await feed_repo.get_by_name(name, country_id)
        if existing is None and raw_name and raw_name != name:
            existing = await feed_repo.get_by_name(raw_name, country_id)
        return existing

    def _name_owner(existing) -> str:
        earlier_row = inserted_rows.get(existing.id)
        if earlier_row is not None:
            return f"row {earlier_row} of this file"
        return f"feed {existing.fd_code}"

    async def _country_for(name: str):
        key = name.lower()
        if key not in country_cache:
            country_cache[key] = await user_repo.get_country_by_name(name)
        return country_cache[key]

    async def _assigned_codes(country_id: str) -> set:
        if country_id not in country_lang_cache:
            country_lang_cache[country_id] = set(
                await translation_repo.get_country_language_codes(country_id)
            )
        return country_lang_cache[country_id]

    # ── Per-row pipeline (UC-4) ──────────────────────────────────────────────
    inserted = updated = unchanged = 0
    translations_inserted = translations_updated = translations_unchanged = 0
    failed_rows = []
    skipped_translations = []
    numeric_columns = [c for c in _NUMERIC_COLUMNS if c in df.columns]

    for idx, row in df.iterrows():
        row_num = int(idx) + 2  # Excel rows are 1-indexed; header is row 1
        fd_code = _cell_str(row, "fd_code")
        raw_fd_code = _cell_raw(row, "fd_code")
        # Each row runs in a savepoint: a database error (e.g. the unique
        # feed-name index) rolls back only this row, and the session stays
        # usable for the next one. The row's counter changes are undone with it.
        before = (
            inserted, updated, unchanged,
            translations_inserted, translations_updated, translations_unchanged,
        )
        skipped_before = len(skipped_translations)
        try:
            async with db.begin_nested():
                fd_name = _cell_str(row, "fd_name")
                if not fd_name:
                    failed_rows.append(
                        {"row": row_num, "fd_code": fd_code or None, "reason": "fd_name (English) is empty"}
                    )
                    continue

                country_name = _cell_str(row, "fd_country_name")
                country = await _country_for(country_name) if country_name else None
                raw_country_name = _cell_raw(row, "fd_country_name")
                if raw_country_name and raw_country_name != country_name:
                    raw_country = await _country_for(raw_country_name)
                    if country is None:
                        country = raw_country
                    elif raw_country is not None and raw_country.id != country.id:
                        failed_rows.append({
                            "row": row_num, "fd_code": fd_code or None,
                            "reason": (
                                f"fd_country_name '{country_name}' matches two countries "
                                "(one with invisible characters in its name)"
                            ),
                        })
                        continue
                if country is None:
                    failed_rows.append({
                        "row": row_num, "fd_code": fd_code or None,
                        "reason": f"unknown country '{country_name}'" if country_name
                        else "fd_country_name is missing",
                    })
                    continue

                numeric_values: Dict[str, Optional[float]] = {}
                bad_numeric = []
                for col in numeric_columns:
                    ok, value = _coerce_numeric(row.get(col))
                    if ok:
                        # Rounded once: the same value is compared and written.
                        numeric_values[col] = _stored_number(value)
                    else:
                        bad_numeric.append(col)
                if bad_numeric:
                    failed_rows.append({
                        "row": row_num, "fd_code": fd_code or None,
                        "reason": f"non-numeric value in: {', '.join(bad_numeric)}",
                    })
                    continue

                # D18 — validate against the active taxonomy (canonical spellings + ids)
                type_cell, cat_cell = _cell_str(row, "fd_type"), _cell_str(row, "fd_category")
                ok, reason, canon_type, canon_cat, type_id, cat_id = resolve_taxonomy(
                    type_by_name, cat_by_type_and_name, type_cell, cat_cell,
                )
                raw_type, raw_cat = _cell_raw(row, "fd_type"), _cell_raw(row, "fd_category")
                if (raw_type, raw_cat) != (type_cell, cat_cell):
                    raw_result = resolve_taxonomy(type_by_name, cat_by_type_and_name, raw_type, raw_cat)
                    if raw_result[0] and not ok:  # if both fail, keep the cleaned attempt's reason
                        ok, reason, canon_type, canon_cat, type_id, cat_id = raw_result
                    elif raw_result[0] and (raw_result[4], raw_result[5]) != (type_id, cat_id):
                        failed_rows.append({
                            "row": row_num, "fd_code": fd_code or None,
                            "reason": (
                                f"fd_type/fd_category '{type_cell}'/'{cat_cell}' matches two "
                                "taxonomy entries (one with invisible characters in its name)"
                            ),
                        })
                        continue
                if not ok:
                    failed_rows.append({"row": row_num, "fd_code": fd_code or None, "reason": reason})
                    continue

                data: Dict[str, Any] = {
                    "fd_name": fd_name,                       # English, as-is (I1)
                    "fd_type": canon_type,
                    "fd_category": canon_cat,
                    "fd_type_id": type_id,
                    "fd_category_id": cat_id,
                    "fd_country_name": country_name,
                    "fd_country_cd": _cell_str(row, "fd_country_cd") or None,
                    **numeric_values,
                }

                # ── fd_code resolution (bulk_upload_changes plan, D5) ────────────
                # Present -> upsert-by-code, identical to a genuine CLIMDES row.
                # Blank -> a RationSmart-native feed (a real CLIMDES row always
                # populates fd_code, so this branch is effectively file-upload-
                # only): guard against an admin who left it blank meaning "update
                # by name" by checking for a name collision first, else
                # auto-generate a unique RS-code the same way the single
                # "Add Feed" screen already does.
                # Names (docs/dev_docs/climdes/unique_feed_names_IMPLEMENTATION_PLAN.md):
                # an insert may not reuse a name stored in the same country (U2;
                # unique per country since docs/dev_docs/feed_name_per_country/),
                # and an update may not change the name (U3; a case/spacing-only
                # difference is not a change, U4). The unique index on (country,
                # normalized name) backs both.
                raw_fd_name = _cell_raw(row, "fd_name")
                if fd_code:
                    data["fd_code"] = fd_code
                    feed = await feed_repo.get_by_code(fd_code)
                    matched_raw_code = False
                    if raw_fd_code != fd_code:
                        # A feed stored before cleaning existed may hold the characters
                        # in its code. If only it matches, update it and store the clean
                        # code (safe for uq_feeds_fd_code: no feed holds the clean code).
                        # If both codes match, they are two feeds: fail, don't pick one.
                        raw_feed = await feed_repo.get_by_code(raw_fd_code)
                        if raw_feed is not None and feed is None:
                            feed = raw_feed
                            matched_raw_code = True
                        elif raw_feed is not None and raw_feed.id != feed.id:
                            failed_rows.append({
                                "row": row_num, "fd_code": fd_code,
                                "reason": (
                                    f"fd_code '{fd_code}' matches two stored feeds (one with "
                                    "invisible characters in its code); resolve the duplicate first"
                                ),
                            })
                            continue
                    if feed is not None:
                        # U3: the import never renames a feed. Checked before any
                        # change to `feed` (incl. the code rename below), so a
                        # declined row leaves the stored feed untouched.
                        stored_name = clean_text(feed.fd_name or "")
                        if normalize_feed_name(stored_name) != normalize_feed_name(fd_name):
                            failed_rows.append({
                                "row": row_num, "fd_code": fd_code,
                                "reason": (
                                    f"fd_name differs from the stored name '{stored_name}' "
                                    f"(incoming '{fd_name}'); renames are not accepted through "
                                    "the sync. Rename the feed in RationSmart (Admin > Edit Feed) "
                                    "and re-sync."
                                ),
                            })
                            continue
                        # A row may move the feed to another country; its name must
                        # be free there (names are unique per country).
                        if feed.fd_country_id != country.id:
                            taken_by = await _feed_with_name(stored_name, raw_fd_name, country.id)
                            if taken_by is not None and taken_by.id != feed.id:
                                failed_rows.append({
                                    "row": row_num, "fd_code": fd_code,
                                    "reason": (
                                        f"can't move feed {fd_code} to {country.name}: its name "
                                        f"'{stored_name}' is already used there by "
                                        f"{_name_owner(taken_by)}"
                                    ),
                                })
                                continue
                        # U4: a case/spacing-only difference is not a rename; keep
                        # the stored spelling (minus invisible characters).
                        data["fd_name"] = stored_name
                        if matched_raw_code:
                            logger.info(
                                "Feed import: row %s matched stored code %r; renamed to %r",
                                row_num, raw_fd_code, fd_code,
                            )
                            feed.fd_code = fd_code  # update() whitelist omits fd_code
                        # Only a real change is written and counted as updated; the
                        # code clean-up above is a change of its own.
                        if matched_raw_code or feed_changes(
                            feed, {k: v for k, v in data.items() if k != "fd_code"}, country.id
                        ):
                            await feed_repo.update(feed, data)
                            feed.fd_country_id = country.id  # update() whitelist omits the FK
                            updated += 1
                        else:
                            unchanged += 1
                    else:
                        # U2: a new code may not reuse a name already used in its country.
                        existing_by_name = await _feed_with_name(fd_name, raw_fd_name, country.id)
                        if existing_by_name is not None:
                            failed_rows.append({
                                "row": row_num, "fd_code": fd_code,
                                "reason": (
                                    f"fd_name '{fd_name}' is already used in {country.name} by "
                                    f"{_name_owner(existing_by_name)}; not imported. Make the "
                                    "name unique within the country in CLIMDES (or the "
                                    "uploaded file)."
                                ),
                            })
                            continue
                        data["id"] = stable_feed_uuid(fd_code)
                        feed = await feed_repo.create(data, country_id=str(country.id))
                        inserted_rows[feed.id] = row_num
                        inserted += 1
                elif raw_fd_code:
                    # The code cell held only invisible characters: not a real code,
                    # and not a deliberate blank (which mints an RS code below).
                    failed_rows.append({
                        "row": row_num, "fd_code": None,
                        "reason": "fd_code contains only invisible characters",
                    })
                    continue
                else:
                    existing_by_name = await _feed_with_name(fd_name, raw_fd_name, country.id)
                    if existing_by_name is not None:
                        failed_rows.append({
                            "row": row_num, "fd_code": None,
                            "reason": (
                                f"fd_code is missing and fd_name '{fd_name}' is already used in "
                                f"{country.name} by "
                                f"{_name_owner(existing_by_name)} — supply that feed's fd_code "
                                "to update it"
                            ),
                        })
                        continue
                    fd_code = await make_unique_feed_code(feed_repo, fd_name)
                    data["fd_code"] = fd_code
                    data["id"] = stable_feed_uuid(fd_code)
                    feed = await feed_repo.create(data, country_id=str(country.id))
                    inserted_rows[feed.id] = row_num
                    inserted += 1

                # Local-name translation branch (D13/D14/D15/D17)
                local_name = clean_local_name(_cell_raw(row, "fd_name_local_language"))
                if not local_name:
                    continue  # English-only row — nothing to translate

                # D17 (revised 2026-10-24): any BCP 47 code; was 2-letter ISO 639-1
                # only. A registered code matches as stored (any case, also a
                # pre-BCP 47 row like 'tl'), else its standard form ('BEN' -> 'bn').
                raw_code = _cell_str(row, "fd_language_cd")
                code = (match_language_code(raw_code, active_languages)
                        or try_canonical_language_tag(raw_code))
                if not code:
                    skipped_translations.append({
                        "fd_code": fd_code, "language": raw_code or None,
                        "reason": "blank/invalid fd_language_cd",
                    })
                    continue
                if code == "en":
                    skipped_translations.append({
                        "fd_code": fd_code, "language": "en",
                        "reason": "language is 'en' — English is the baseline (I3)",
                    })
                    continue
                if code not in active_languages:
                    skipped_translations.append({
                        "fd_code": fd_code, "language": code,
                        "reason": f"'{code}' is not a registered active language",
                    })
                    continue
                if code not in await _assigned_codes(str(country.id)):
                    skipped_translations.append({
                        "fd_code": fd_code, "language": code,
                        "reason": f"'{code}' not assigned to {country.name}",
                    })
                    continue
                # Unique per language within the country: drop only the local
                # name; the feed itself is already imported (docs/dev_docs/
                # local_name_uniqueness, D4).
                owner = await translation_service.local_name_conflict(
                    translation_repo, feed.id, country.id, code, local_name
                )
                if owner is not None:
                    skipped_translations.append({
                        "fd_code": fd_code, "language": code,
                        "reason": (
                            f"local name '{local_name}' ({code}) is already used by "
                            f"feed {owner.fd_code} in {country.name}"
                        ),
                    })
                    continue

                translation_result = await translation_service.upsert_feed_translation(
                    db, str(feed.id), code, local_name, skip_if_same=True
                )
                action = translation_result.get("action")
                if action == "unchanged":
                    translations_unchanged += 1
                elif action == "updated":
                    translations_updated += 1
                else:
                    translations_inserted += 1

        except Exception as exc:  # never let one bad row kill the run (UC-7)
            (
                inserted, updated, unchanged,
                translations_inserted, translations_updated, translations_unchanged,
            ) = before
            del skipped_translations[skipped_before:]
            for feed_id in [k for k, v in inserted_rows.items() if v == row_num]:
                del inserted_rows[feed_id]
            if is_feed_name_conflict(exc):
                reason = (
                    f"fd_name '{_cell_str(row, 'fd_name')}' is already used by another feed "
                    "in the same country (rejected by the database); not imported"
                )
            elif isinstance(exc, DBAPIError) and exc.orig is not None:
                # The driver's first line, not str(exc): that carries the SQL
                # statement and every bound value into the admin-visible log.
                reason = str(exc.orig).splitlines()[0]
            else:
                reason = str(exc)
            failed_rows.append({"row": row_num, "fd_code": fd_code or None, "reason": reason})

    # ── Finalize ─────────────────────────────────────────────────────────────
    counts = {
        "total_rows": len(df),
        "inserted": inserted,
        "updated": updated,
        "skipped": len(failed_rows),
        "translations_inserted": translations_inserted,
        "translations_updated": translations_updated,
        "translations_skipped": len(skipped_translations),
    }
    await sync_repo.finalize_log(
        log, "success",
        http_status=http_status,
        failed_rows=failed_rows,
        skipped_translations=skipped_translations,
        **counts,
    )

    logger.info(
        "Feed import succeeded: %s rows — %s inserted, %s updated, %s unchanged, %s skipped, "
        "%s/%s translations written, %s unchanged, %s translation skips",
        counts["total_rows"], inserted, updated, unchanged, counts["skipped"],
        translations_inserted, translations_updated, translations_unchanged,
        counts["translations_skipped"],
    )
    # The two "unchanged" counts are not stored (no column): feeds' can be worked
    # out from the stored counts; local names' is reported in the admins' email.
    return {
        "ran": True, "log_id": str(log.id), "status": "success", **counts,
        "unchanged": unchanged, "translations_unchanged": translations_unchanged,
    }


# ── File-upload fallback (bulk_upload_changes plan) ───────────────────────────

async def run_file_upload_import(
    db: AsyncSession, content: bytes, triggered_by=None
) -> Dict[str, Any]:
    """Run the exact same validate -> upsert -> translate -> log pipeline as
    a CLIMDES sync, but against an admin-uploaded Excel file instead of an
    HTTP fetch — the fallback path for when the CLIMDES server is down.

    Always synchronous (D7 — there is no external network call to decouple
    from) and always an explicit, forced action: there is no schedule/
    due-gate concept for a file upload, and `feed_sync_config` (which only
    tracks the CLIMDES fetch schedule) is never read or touched here.
    """
    sync_repo = FeedSyncRepository(db)

    running = await sync_repo.get_running_log()
    if running is not None:
        logger.warning("File-upload import: another run is already in progress — refused")
        return {"ran": False, "reason": "another run is already in progress"}

    async with hold_sync_lock(db.bind) as locked:
        if not locked:
            logger.warning("File-upload import: another run holds the sync lock — refused")
            return {"ran": False, "reason": "another run is already in progress"}

        log = await sync_repo.create_log("file_upload", triggered_by=triggered_by)
        await db.commit()  # make the 'running' row visible to pollers/other callers

        log_uuid = log.id
        bind_log_context(feed_sync_log_id=str(log_uuid))  # logging plan B11
        try:
            result = await _run_import_pipeline(db, content, log, http_status=None)
            await db.commit()
            return result
        except Exception as exc:
            await close_crashed_run(db, log_uuid, exc)
            tag_crashed_run(exc, log_uuid)
            raise


async def close_crashed_run(db: AsyncSession, log_id, exc: BaseException) -> None:
    """Roll back a run that raised, and mark its log row failed so it doesn't
    stay 'running'. Best effort: if the database itself is the problem this
    fails too, and the row is closed later by
    FeedSyncRepository.fail_stale_runs. The exception text stays in the log
    file; the row (shown in the admin panel) only gets its type.
    """
    logger.exception("Feed sync run %s crashed", log_id)
    message = f"Run stopped by an unexpected error ({type(exc).__name__}). See the worker log."
    try:
        await db.rollback()
        await FeedSyncRepository(db).fail_running_log(log_id, message)
        await db.commit()
    except Exception:
        logger.exception(
            "Could not close crashed feed sync run %s; it is closed as stale after %s",
            log_id, STALE_RUN_AFTER,
        )
