"""Feed-sync report email to the admins.

After every feed sync (scheduled, "Sync now", file upload) each active admin gets
one email: status and counts in the subject, a summary in the body, and two
attachments: a result workbook (summary + skipped rows + skipped local names)
and the imported file itself. On the sync day, a scheduled run that cannot start
sends a short "did not run" email instead.

Plan: docs/dev_docs/feed_sync_alerts/v1_Feed_Sync_Admin_Email_Plan.md (I1-I3).

Rules:
  * Never raises: an email problem must not change a sync result. Every public
    function logs and swallows its own errors.
  * One email per run: a Redis SET NX key per run (per day for "did not run").
    Without Redis the email goes out anyway (a duplicate beats silence, D7).
  * Called only after the run is committed, and only for the final attempt of a
    retried download (feed_sync_tasks decides).
  * settings.feed_sync_email_enabled = False turns all of it off.
"""
import asyncio
import html
import io
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from app.config import settings
from repositories.feed_sync_repository import FeedSyncRepository
from repositories.user_repository import UserRepository
from services.email_service import Attachment, email_service

logger = logging.getLogger(__name__)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLS_MIME = "application/vnd.ms-excel"

SEND_ONCE_TTL_S = 7 * 24 * 3600
REDIS_TIMEOUT_S = 0.5
TOP_REASONS = 5

# (bytes, file name) of the imported file, as the sync / upload hands it over.
SourceFile = Tuple[bytes, str]

_TRIGGER_LABEL = {"scheduled": "scheduled", "manual": "Sync now", "file_upload": "file upload"}

_NOT_STARTED_HINT = {
    "endpoint URL not configured": (
        "Save the CLIMDES address in Admin > Feed Sync > Connection settings, then use 'Sync now'."
    ),
    "another run is already in progress": (
        "Another sync or file upload was running at 00:00 UTC. That run sends its own email; "
        "use 'Sync now' if it did not finish."
    ),
}

# Excel treats a text cell starting with one of these as a formula. Cells hold
# CLIMDES data, so they are always written as plain text.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


# ── Small helpers ─────────────────────────────────────────────────────────────

def env_label() -> str:
    """Server name for the subject: EMAIL_ENV_LABEL, else the API host."""
    label = (settings.email_env_label or "").strip()
    if label:
        return label
    return urlsplit(settings.api_base_url or "").hostname or "RationSmart"


def _fmt_time(value: Optional[datetime]) -> str:
    if value is None:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _fmt_day(value: Optional[datetime]) -> str:
    value = value or datetime.now(timezone.utc)
    return f"{value.day} {value:%b %Y}"


def _n(value) -> int:
    return int(value or 0)


def _top_reasons(items: Optional[Iterable[dict]], limit: int = TOP_REASONS) -> List[Tuple[str, int]]:
    counts = Counter(str((item or {}).get("reason") or "No reason given") for item in (items or []))
    return counts.most_common(limit)


async def _claim_once(key: str) -> bool:
    """True if this email may go out (first claim of `key`). Redis down: True."""
    import redis.asyncio as aioredis

    client = None
    try:
        client = aioredis.from_url(
            settings.redis_url,
            socket_timeout=REDIS_TIMEOUT_S, socket_connect_timeout=REDIS_TIMEOUT_S,
        )
        claimed = await asyncio.wait_for(
            client.set(key, "1", ex=SEND_ONCE_TTL_S, nx=True), REDIS_TIMEOUT_S * 2
        )
        return bool(claimed)
    except Exception:
        logger.warning("Feed sync email: send-once check unavailable (%s); sending anyway", key)
        return True
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


async def _recipients(db) -> List[Tuple[str, str]]:
    admins = await UserRepository(db).list_active_admins()
    return [(a.email_id, a.name or "") for a in admins if a.email_id]


async def _send_all(recipients: Sequence[Tuple[str, str]], subject: str, text: str, body_html: str,
                    attachments: Optional[Sequence[Attachment]] = None) -> int:
    sent_count = 0
    for email, _name in recipients:
        sent, err = await email_service.send_feed_sync_report(
            to_email=email, subject=subject, text=text, html=body_html, attachments=attachments,
        )
        if sent:
            sent_count += 1
        else:
            logger.warning("Feed sync email to %s failed: %s", email, err)
    return sent_count


# ── Run summary ───────────────────────────────────────────────────────────────

def build_summary(log, translations_unchanged: Optional[int] = None, started_by: str = "") -> dict:
    """Plain figures of one run, used by the subject, the body and the workbook."""
    total, inserted, updated, skipped = (_n(log.total_rows), _n(log.inserted), _n(log.updated), _n(log.skipped))
    success = log.status == "success"
    return {
        "status": log.status,
        "trigger": _TRIGGER_LABEL.get(log.trigger_type, log.trigger_type or "-"),
        "started_by": started_by,
        "started_at": _fmt_time(log.started_at),
        "finished_at": _fmt_time(log.finished_at),
        "day": _fmt_day(log.finished_at or log.started_at),
        "error": (log.error_message or "").strip(),
        "http_status": log.http_status,
        "total": total,
        "inserted": inserted,
        "updated": updated,
        # Not stored: every row is exactly one of added / updated / unchanged / skipped.
        "unchanged": max(total - inserted - updated - skipped, 0) if success else None,
        "skipped": skipped,
        "names_inserted": _n(log.translations_inserted),
        "names_updated": _n(log.translations_updated),
        "names_unchanged": translations_unchanged,
        "names_skipped": _n(log.translations_skipped),
        "top_row_reasons": _top_reasons(log.failed_rows),
        "top_name_reasons": _top_reasons(log.skipped_translations),
        "log_id": str(log.id),
    }


def build_subject(s: dict) -> str:
    prefix = f"[{env_label()}]"
    if s["status"] != "success":
        error = s["error"] or "see Run History"
        if len(error) > 90:
            error = error[:87] + "..."
        return f"{prefix} ❌ RationSmart feed sync failed ({s['trigger']}): {error}"
    icon = "\u26a0\ufe0f" if (s["skipped"] or s["names_skipped"]) else "✅"
    return (
        f"{prefix} {icon} RationSmart feed sync ({s['trigger']}) {s['day']}: "
        f"{s['inserted']} added · {s['updated']} updated · {s['skipped']} skipped"
    )


def _figure_rows(s: dict) -> List[Tuple[str, str]]:
    def opt(value):
        return "-" if value is None else str(value)

    rows = [
        ("Server", env_label()),
        ("Status", s["status"]),
        ("Started by", s["trigger"] + (f" ({s['started_by']})" if s["started_by"] else "")),
        ("Started", s["started_at"]),
        ("Finished", s["finished_at"]),
    ]
    if s["error"]:
        rows.append(("Error", s["error"]))
    rows += [
        ("Rows in the file", str(s["total"])),
        ("Feeds added", str(s["inserted"])),
        ("Feeds updated (a value changed)", str(s["updated"])),
        ("Feeds unchanged", opt(s["unchanged"])),
        ("Rows skipped", str(s["skipped"])),
        ("Local names added", str(s["names_inserted"])),
        ("Local names changed", str(s["names_updated"])),
        ("Local names unchanged", opt(s["names_unchanged"])),
        ("Local names not saved", str(s["names_skipped"])),
        ("Run id", s["log_id"]),
    ]
    return rows


def build_body(s: dict, attached: Sequence[str]) -> Tuple[str, str]:
    """(text, html) of the run email. Every value is escaped in the HTML part."""
    rows = _figure_rows(s)
    reasons = [("Skipped rows", s["top_row_reasons"]), ("Local names not saved", s["top_name_reasons"])]

    text_lines = ["RationSmart feed sync result", ""]
    text_lines += [f"{k}: {v}" for k, v in rows]
    for title, items in reasons:
        if items:
            text_lines += ["", f"Top reasons, {title.lower()}:"]
            text_lines += [f"  {count} x {reason}" for reason, count in items]
    if attached:
        text_lines += ["", "Attached: " + ", ".join(attached)]
    text_lines += ["", "Details: Admin > Feed Sync > Run History.", "", "-- RationSmart"]

    esc = html.escape
    table = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;color:#555">{esc(k)}</td>'
        f'<td style="padding:4px 0"><b>{esc(v)}</b></td></tr>'
        for k, v in rows
    )
    reason_html = ""
    for title, items in reasons:
        if items:
            lis = "".join(f"<li>{count} &times; {esc(reason)}</li>" for reason, count in items)
            reason_html += f'<h3 style="color:#2c5aa0;margin:18px 0 6px">Top reasons: {esc(title.lower())}</h3><ul>{lis}</ul>'
    attached_html = (
        f'<p style="color:#555">Attached: {esc(", ".join(attached))}</p>' if attached else ""
    )
    body_html = f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:680px;margin:0 auto">
<div style="background:#fff;border-radius:8px;padding:24px;box-shadow:0 2px 6px rgba(0,0,0,.1)">
  <h2 style="color:#2c5aa0;margin-top:0">RationSmart feed sync result</h2>
  <table style="border-collapse:collapse;font-size:14px">{table}</table>
  {reason_html}
  {attached_html}
  <p style="color:#555">Details: Admin &gt; Feed Sync &gt; Run History.</p>
</div>
</body></html>"""
    return "\n".join(text_lines), body_html


# ── Result workbook ───────────────────────────────────────────────────────────

def _text_cell(ws, row: int, col: int, value) -> None:
    cell = ws.cell(row=row, column=col)
    if value is None:
        return
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        cell.value = value
        return
    cell.value = str(value)
    cell.data_type = "s"  # never a formula, whatever the text starts with


def _sheet(wb, title: str, headers: Sequence[str], rows: Iterable[Sequence], widths: Sequence[int]):
    from openpyxl.styles import Font

    ws = wb.create_sheet(title)
    for col, header in enumerate(headers, start=1):
        ws.cell(row=1, column=col, value=header).font = Font(bold=True)
    for r, values in enumerate(rows, start=2):
        for col, value in enumerate(values, start=1):
            _text_cell(ws, r, col, value)
    for col, width in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + col)].width = width
    ws.freeze_panes = "A2"
    return ws


def build_workbook(log, s: dict) -> bytes:
    """Summary, Skipped rows, Skipped local names (today's reason text)."""
    from openpyxl import Workbook

    wb = Workbook()
    wb.remove(wb.active)
    _sheet(wb, "Summary", ["Item", "Value"], _figure_rows(s), [34, 70])
    _sheet(
        wb, "Skipped rows", ["Row", "Feed code", "Reason"],
        ((r.get("row"), r.get("fd_code"), r.get("reason")) for r in (log.failed_rows or [])),
        [8, 16, 110],
    )
    _sheet(
        wb, "Skipped local names", ["Feed code", "Language", "Reason"],
        ((t.get("fd_code"), t.get("language"), t.get("reason")) for t in (log.skipped_translations or [])),
        [16, 10, 110],
    )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _source_attachment(source: Optional[SourceFile]) -> Optional[Attachment]:
    if not source:
        return None
    content, name = source
    if not content:
        return None
    name = (name or "feed-library.xlsx").replace("/", "_").replace("\\", "_")
    mime = XLS_MIME if name.lower().endswith(".xls") else XLSX_MIME
    return (name, content, mime)


# ── Public entry points (never raise) ─────────────────────────────────────────

async def notify_run_finished(
    db, log_id, source: Optional[SourceFile] = None, translations_unchanged: Optional[int] = None,
) -> int:
    """Email every active admin about a finished run. Returns the number of emails sent."""
    if not settings.feed_sync_email_enabled:
        logger.info("Feed sync email off (FEED_SYNC_EMAIL_ENABLED=false); run %s not reported", log_id)
        return 0
    try:
        log = await FeedSyncRepository(db).get_log(log_id)
        if log is None or log.status == "running":
            return 0  # not finished (or unknown): nothing to report
        recipients = await _recipients(db)
        if not recipients:
            logger.warning("Feed sync email: no active admin to send run %s to", log_id)
            return 0
        started_by = ""
        if log.triggered_by is not None:
            user = await UserRepository(db).get_by_id(str(log.triggered_by))
            started_by = (user.name or user.email_id) if user else ""
        s = build_summary(log, translations_unchanged, started_by)
        date_part = (log.finished_at or log.started_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
        attachments: List[Attachment] = [
            (f"feed-sync-{date_part}-{str(log.id)[:8]}-result.xlsx", build_workbook(log, s), XLSX_MIME),
        ]
        source_att = _source_attachment(source)
        if source_att:
            attachments.append(source_att)
        if not await _claim_once(f"feed_sync_email:run:{log.id}"):
            logger.info("Feed sync email for run %s already sent", log.id)
            return 0
        text, body_html = build_body(s, [a[0] for a in attachments])
        sent = await _send_all(recipients, build_subject(s), text, body_html, attachments)
        logger.info("Feed sync email for run %s sent to %s of %s admins", log.id, sent, len(recipients))
        return sent
    except Exception:
        logger.exception("Feed sync email for run %s failed", log_id)
        return 0


async def notify_not_started(db, reason: str, now: Optional[datetime] = None) -> int:
    """Sync day, scheduler on, but the scheduled run could not start."""
    if not settings.feed_sync_email_enabled:
        logger.info("Feed sync email off; 'did not run' (%s) not reported", reason)
        return 0
    try:
        now = now or datetime.now(timezone.utc)
        recipients = await _recipients(db)
        if not recipients:
            logger.warning("Feed sync email: no active admin for 'did not run' (%s)", reason)
            return 0
        if not await _claim_once(f"feed_sync_email:not_started:{now:%Y-%m-%d}"):
            return 0
        hint = _NOT_STARTED_HINT.get(reason, "Open Admin > Feed Sync to check the settings.")
        subject = f"[{env_label()}] ❌ RationSmart feed sync did not run ({_fmt_day(now)}): {reason}"
        text = (
            "RationSmart feed sync did not run\n\n"
            f"Server: {env_label()}\nDate: {_fmt_time(now)}\nReason: {reason}\n\n"
            f"Today is the sync day, but the scheduled sync could not start.\n{hint}\n\n-- RationSmart"
        )
        esc = html.escape
        body_html = f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:680px;margin:0 auto">
<div style="background:#fff;border-radius:8px;padding:24px;box-shadow:0 2px 6px rgba(0,0,0,.1)">
  <h2 style="color:#b42318;margin-top:0">RationSmart feed sync did not run</h2>
  <p>Server: <b>{esc(env_label())}</b><br/>Date: <b>{esc(_fmt_time(now))}</b><br/>Reason: <b>{esc(reason)}</b></p>
  <p>Today is the sync day, but the scheduled sync could not start.</p>
  <p>{esc(hint)}</p>
</div>
</body></html>"""
        sent = await _send_all(recipients, subject, text, body_html)
        logger.info("Feed sync 'did not run' email (%s) sent to %s of %s admins", reason, sent, len(recipients))
        return sent
    except Exception:
        logger.exception("Feed sync 'did not run' email (%s) failed", reason)
        return 0


async def notify_run_finished_new_session(
    log_id, source: Optional[SourceFile] = None, translations_unchanged: Optional[int] = None,
) -> int:
    """notify_run_finished with its own session (API background task: the
    request's session is closed by then)."""
    if not settings.feed_sync_email_enabled:
        return 0
    from app.db.session import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            return await notify_run_finished(db, log_id, source, translations_unchanged)
    except Exception:
        logger.exception("Feed sync email for run %s failed (session)", log_id)
        return 0
