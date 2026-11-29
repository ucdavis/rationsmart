"""
Translation workbook export/import (Phase 4) and single-feed CRUD.

Sheet names and column names are STABLE — changing them breaks the round-trip.
"""
import io

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.language_tags import match_language_code
from repositories.feed_repository import FeedRepository, normalize_feed_name
from repositories.translation_repository import TranslationRepository
from repositories.user_repository import UserRepository
from services.text_cleaning import clean_local_name, clean_text

# Sheet names — must stay stable for round-trip import
_SHEET_FEEDS = "Feeds"
_SHEET_TYPES = "Feed Types"
_SHEET_CATS = "Feed Categories"

# Metadata column names (not imported, just informational / lookup keys)
_COL_FEED_ID = "feed_id"
_COL_FD_CODE = "fd_code"
_COL_COUNTRY_NAME = "country_name"
_COL_EN_NAME = "english_name"
_COL_TYPE_SRC = "english_value"
_COL_CAT_SRC = "english_value"

_FEEDS_META = {_COL_FEED_ID, _COL_FD_CODE, _COL_COUNTRY_NAME, _COL_EN_NAME}
_VOCAB_META = {_COL_TYPE_SRC, _COL_COUNTRY_NAME}


def _language_columns(columns, lang_codes, sheet: str, errors: list) -> list[tuple[str, str]]:
    """[(header, stored code)] for headers naming one of the country's languages,
    compared case-insensitively ('PT-br' finds 'pt-BR').

    Two headers naming the same language ('hi' and 'HI') would overwrite each
    other, so both are skipped and reported in `errors`.
    """
    by_code: dict[str, list] = {}
    for header in columns:
        code = match_language_code(str(header), lang_codes)
        if code is not None:
            by_code.setdefault(code, []).append(header)
    pairs = []
    for code, headers in by_code.items():
        if len(headers) > 1:
            names = ", ".join(f"'{h}'" for h in headers)
            errors.append(f"{sheet} sheet: columns {names} are all language '{code}' — skipped")
        else:
            pairs.append((headers[0], code))
    return pairs


# ── Local-name uniqueness (docs/dev_docs/local_name_uniqueness) ───────────────
# A local name is unique per language within a country (D2), checked in code
# only (D1, no index) before every write: feed sync, Translation Workbook and
# the single-row admin save.

class FeedNotFoundError(LookupError):
    """The feed of a single-row save does not exist."""


class LocalNameError(ValueError):
    """A single-row save's name is refused; the message is admin-facing."""


async def local_name_conflict(repo: TranslationRepository, feed_id, country_id, language: str, name: str):
    """Another feed of `country_id` already named `name` in `language`, or None.

    `name` must already be clean (clean_local_name). The feed's own current
    name is never a conflict (D5): re-sending it changes nothing, and an
    existing duplicate stays until an admin renames one of the pair.
    """
    current = await repo.get_feed_translation_name(feed_id, language)
    if current is not None and normalize_feed_name(clean_local_name(current)) == normalize_feed_name(name):
        return None
    return await repo.find_local_name_owner(country_id, language, name, feed_id)


# ── Export ────────────────────────────────────────────────────────────────────

async def export_translation_workbook(
    db: AsyncSession, country_id: str
) -> tuple[bytes, str]:
    """Build a 3-sheet translation workbook for a country and return (bytes, filename)."""
    repo = TranslationRepository(db)

    country = await UserRepository(db).get_country_by_id(country_id)
    country_name = country.name if country else ""

    lang_codes = await repo.get_country_language_codes(country_id)
    feeds = await repo.get_country_feeds(country_id)
    feed_trans_map = await repo.get_feed_translations_map(country_id)
    types = await repo.get_export_types(country_id)
    cats = await repo.get_export_categories(country_id)
    type_trans_map = await repo.get_vocabulary_translations_map(country_id, "feed_type")
    cat_trans_map = await repo.get_vocabulary_translations_map(country_id, "feed_category")

    # Feeds sheet
    feeds_rows = []
    for f in feeds:
        fid = str(f.id)
        row: dict = {
            _COL_FEED_ID: fid,
            _COL_FD_CODE: f.fd_code or "",
            _COL_COUNTRY_NAME: country_name,
            _COL_EN_NAME: f.fd_name or "",
        }
        for lc in lang_codes:
            row[lc] = feed_trans_map.get(fid, {}).get(lc, "")
        feeds_rows.append(row)

    # Feed Types sheet
    types_rows = []
    for src in types:
        row = {_COL_COUNTRY_NAME: country_name, _COL_TYPE_SRC: src}
        for lc in lang_codes:
            row[lc] = type_trans_map.get(src, {}).get(lc, "")
        types_rows.append(row)

    # Feed Categories sheet
    cats_rows = []
    for src in cats:
        row = {_COL_COUNTRY_NAME: country_name, _COL_CAT_SRC: src}
        for lc in lang_codes:
            row[lc] = cat_trans_map.get(src, {}).get(lc, "")
        cats_rows.append(row)

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        pd.DataFrame(feeds_rows).to_excel(writer, sheet_name=_SHEET_FEEDS, index=False)
        pd.DataFrame(types_rows).to_excel(writer, sheet_name=_SHEET_TYPES, index=False)
        pd.DataFrame(cats_rows).to_excel(writer, sheet_name=_SHEET_CATS, index=False)

    cid_short = str(country_id)[:8]
    return buf.getvalue(), f"translations_{cid_short}.xlsx"


# ── Import ────────────────────────────────────────────────────────────────────

def _empty_summary() -> dict:
    return {
        "success": True,
        "message": "Import complete",
        "feeds_inserted": 0,
        "feeds_updated": 0,
        "feeds_skipped": 0,
        "types_inserted": 0,
        "types_updated": 0,
        "types_skipped": 0,
        "categories_inserted": 0,
        "categories_updated": 0,
        "categories_skipped": 0,
        "errors": [],
    }


async def import_translation_workbook(
    db: AsyncSession, country_id: str, file_bytes: bytes
) -> dict:
    """Parse an uploaded workbook and UPSERT translations for `country_id`."""
    repo = TranslationRepository(db)
    active_lang_codes = set(await repo.get_country_language_codes(country_id))
    valid_feed_ids = await repo.get_country_feed_ids(country_id)

    summary = _empty_summary()

    try:
        sheets: dict[str, pd.DataFrame] = pd.read_excel(
            io.BytesIO(file_bytes), sheet_name=None, dtype=str
        )
    except Exception as exc:
        return {**summary, "success": False, "message": f"Cannot read Excel file: {exc}"}

    # ── Feeds sheet ────────────────────────────────────────────────────────────
    if _SHEET_FEEDS in sheets:
        df = sheets[_SHEET_FEEDS].fillna("")
        lang_cols = _language_columns(df.columns, active_lang_codes, _SHEET_FEEDS, summary["errors"])
        unknown = [
            c for c in df.columns
            if c not in _FEEDS_META and match_language_code(str(c), active_lang_codes) is None
        ]
        for c in unknown:
            summary["errors"].append(f"Feeds sheet: unknown column '{c}' — skipped")

        for _, row in df.iterrows():
            feed_id = clean_text(str(row.get(_COL_FEED_ID, "")))
            if not feed_id or feed_id not in valid_feed_ids:
                if feed_id:
                    summary["errors"].append(
                        f"Feeds sheet: feed_id '{feed_id}' not found in country — skipped"
                    )
                continue
            for header, lc in lang_cols:
                val = clean_local_name(str(row.get(header, "")))
                if not val:
                    summary["feeds_skipped"] += 1
                    continue
                # Not counted in feeds_skipped: the PWA shows that as "unchanged" (D9).
                owner = await local_name_conflict(repo, feed_id, country_id, lc, val)
                if owner is not None:
                    summary["errors"].append(
                        f"Feeds sheet: feed_id '{feed_id}', {lc}: name '{val}' is already used "
                        f"by feed {owner.fd_code} ('{owner.fd_name}') — skipped"
                    )
                    continue
                action = await repo.upsert_feed_translation(feed_id, lc, val)
                summary[f"feeds_{action}"] += 1

    # ── Feed Types sheet ──────────────────────────────────────────────────────
    if _SHEET_TYPES in sheets:
        df = sheets[_SHEET_TYPES].fillna("")
        lang_cols = _language_columns(df.columns, active_lang_codes, _SHEET_TYPES, summary["errors"])
        if _COL_TYPE_SRC in df.columns:
            for _, row in df.iterrows():
                src = str(row.get(_COL_TYPE_SRC, "")).strip()  # exported key: must match as stored
                if not src:
                    continue
                for header, lc in lang_cols:
                    val = clean_text(str(row.get(header, "")), keep_joiners=True)
                    if not val:
                        summary["types_skipped"] += 1
                        continue
                    action = await repo.upsert_vocabulary_translation(
                        country_id, "feed_type", src, lc, val
                    )
                    summary[f"types_{action}"] += 1

    # ── Feed Categories sheet ─────────────────────────────────────────────────
    if _SHEET_CATS in sheets:
        df = sheets[_SHEET_CATS].fillna("")
        lang_cols = _language_columns(df.columns, active_lang_codes, _SHEET_CATS, summary["errors"])
        if _COL_CAT_SRC in df.columns:
            for _, row in df.iterrows():
                src = str(row.get(_COL_CAT_SRC, "")).strip()  # exported key: must match as stored
                if not src:
                    continue
                for header, lc in lang_cols:
                    val = clean_text(str(row.get(header, "")), keep_joiners=True)
                    if not val:
                        summary["categories_skipped"] += 1
                        continue
                    action = await repo.upsert_vocabulary_translation(
                        country_id, "feed_category", src, lc, val
                    )
                    summary[f"categories_{action}"] += 1

    total_changes = (
        summary["feeds_inserted"] + summary["feeds_updated"]
        + summary["types_inserted"] + summary["types_updated"]
        + summary["categories_inserted"] + summary["categories_updated"]
    )
    summary["message"] = (
        f"Import complete — {total_changes} translation(s) written"
        + (f"; {len(summary['errors'])} warning(s)" if summary["errors"] else "")
    )
    return summary


# ── Single-feed CRUD ──────────────────────────────────────────────────────────

async def upsert_feed_translation(
    db: AsyncSession, feed_id: str, language: str, name: str, skip_if_same: bool = False
) -> dict:
    """UPSERT a single feed translation and return the persisted record.

    skip_if_same=True (feed sync): an equal stored name is not re-written and
    the action is 'unchanged'.
    """
    repo = TranslationRepository(db)
    action = await repo.upsert_feed_translation(feed_id, language, name, skip_if_same=skip_if_same)
    if action == "unchanged":
        return {"feed_id": feed_id, "language": language, "name": name, "action": action}
    translations = await repo.get_feed_translations(feed_id)
    for t in translations:
        if t.language == language:
            return {
                "feed_id": str(t.feed_id),
                "language": t.language,
                "name": t.name,
                "action": action,
                "created_at": t.created_at,
                "updated_at": t.updated_at,
            }
    return {"feed_id": feed_id, "language": language, "name": name, "action": action}


async def save_feed_translation(
    db: AsyncSession, feed_id: str, language: str, name: str
) -> dict:
    """Single-row admin save: clean the name, check it, then upsert.

    Raises FeedNotFoundError for an unknown feed, LocalNameError for a name
    that is empty once cleaned or already used by another feed of the same
    country in the same language.
    """
    feed = await FeedRepository(db).get_by_id(feed_id)
    if feed is None:
        raise FeedNotFoundError(f"Feed '{feed_id}' not found")
    clean_name = clean_local_name(name)
    if not clean_name:
        raise LocalNameError("The name is empty once invisible characters are removed.")
    owner = await local_name_conflict(
        TranslationRepository(db), feed.id, feed.fd_country_id, language, clean_name
    )
    if owner is not None:
        raise LocalNameError(
            f"The {language} name '{clean_name}' is already used by feed '{owner.fd_name}' "
            f"({owner.fd_code}) in {owner.fd_country_name}. Choose a different name."
        )
    return await upsert_feed_translation(db, str(feed.id), language, clean_name)


async def get_feed_translations(db: AsyncSession, feed_id: str) -> list[dict]:
    """Return all translations for a feed as a list of dicts."""
    repo = TranslationRepository(db)
    return [
        {
            "feed_id": str(t.feed_id),
            "language": t.language,
            "name": t.name,
            "created_at": t.created_at,
            "updated_at": t.updated_at,
        }
        for t in await repo.get_feed_translations(feed_id)
    ]


async def delete_feed_translation(
    db: AsyncSession, feed_id: str, language: str
) -> bool:
    """Delete a single feed translation. Returns True if deleted, False if not found."""
    repo = TranslationRepository(db)
    return await repo.delete_feed_translation(feed_id, language)


async def get_translation_coverage(
    db: AsyncSession, country_id: str, lang: str
) -> dict:
    """Return coverage counts for a country+language combination."""
    repo = TranslationRepository(db)
    return await repo.get_coverage(country_id, lang)
