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
        "Save the CLIMDES address in Admin \u203a Feed Sync \u203a Connection settings, then use 'Sync now'."
    ),
    "another run is already in progress": (
        "Another sync or file upload was running at 00:00 UTC. That run sends its own email; "
        "use 'Sync now' if it did not finish."
    ),
}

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
    for number, (email, _name) in enumerate(recipients, start=1):
        sent, err = await email_service.send_feed_sync_report(
            to_email=email, subject=subject, text=text, html=body_html, attachments=attachments,
        )
        if sent:
            sent_count += 1
        else:
            logger.warning("Feed sync email to admin %d of %d failed: %s", number, len(recipients), err)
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


# ── Email design ──────────────────────────────────────────────────────────────
# Email clients ignore <style> blocks, web fonts and SVG, so the layout is
# nested tables with inline styles. Colours follow the report PDF's bottle-green
# theme (core/z_optimization/report_layout.py). Every value is escaped.

_C = {
    "green": "#1f4a33", "green2": "#2e6e4c", "gold": "#e2c26a", "label": "#4b5a52",
    "tile": "#f4f9f6", "line": "#d6e6de", "page": "#eef3f0", "ink": "#1d2a23",
    "soft": "#5f6f66", "mint": "#cfe3d7",
}
_TONES = {
    "ok": {"bg": "#e7f4ec", "line": "#2e6e4c", "ink": "#1f4a33", "icon": "✅"},
    "warn": {"bg": "#fff5dc", "line": "#d9a92e", "ink": "#6b4a00", "icon": "\u26a0\ufe0f"},
    "fail": {"bg": "#fdeceb", "line": "#c94a42", "ink": "#7f1d1a", "icon": "❌"},
}
_FONT = "Arial,Helvetica,sans-serif"
_WHERE = "Admin › Feed Sync › Run History"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _status_of(s: dict) -> Tuple[str, str, str]:
    """(tone, title, one line) for the banner."""
    if s["status"] != "success":
        return "fail", "Sync failed", s["error"] or "The run stopped before it finished."
    if s["skipped"] or s["names_skipped"]:
        parts = []
        if s["skipped"]:
            parts.append(_plural(s["skipped"], "row") + " skipped")
        if s["names_skipped"]:
            parts.append(_plural(s["names_skipped"], "local name") + " not saved")
        return "warn", "Sync finished with skipped rows", (
            " and ".join(parts) + ". The reasons are below and in the attached workbook."
        )
    return "ok", "Sync finished", f"All {_plural(s['total'], 'row')} processed. Nothing was skipped."


def _failure_hint(s: dict) -> str:
    error = (s.get("error") or "").lower()
    if s.get("http_status") in (401, 403):
        return ("CLIMDES refused our access token. Update it in Admin › Feed Sync › "
                "Connection settings, then use 'Sync now'.")
    if "dispatch" in error:
        return "The background worker or Redis was not available. Check the server, then use 'Sync now'."
    if "unreachable" in error or "returned http" in error:
        return ("CLIMDES could not be reached or answered with an error, also after the automatic retries. "
                "Try 'Sync now' later, or upload the CLIMDES file by hand.")
    if "mandatory column" in error:
        return "The file is missing a required column. Ask CLIMDES to send a complete file."
    if "not a valid excel" in error or "parse excel" in error:
        return "The file could not be read as Excel. Ask CLIMDES to check the export."
    if "another sync" in error:
        return "Another sync or upload was running. Use 'Sync now' again once it has finished."
    return f"Open {_WHERE} for details, or ask the developer to check the worker log."


def _page(preheader: str, inner: str) -> str:
    c, esc = _C, html.escape
    env = esc(env_label())
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>RationSmart feed sync</title></head>
<body style="margin:0;padding:0;background:{c['page']}">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:{c['page']}">{esc(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['page']}" style="background:{c['page']}">
<tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:640px;background:#ffffff;border:1px solid {c['line']};border-radius:12px;overflow:hidden;font-family:{_FONT};color:{c['ink']}">
<tr><td bgcolor="{c['green']}" style="background:{c['green']};padding:18px 24px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td style="font-family:{_FONT};color:#ffffff;font-size:20px;font-weight:bold;letter-spacing:.01em">RationSmart
      <div style="font-size:11px;font-weight:bold;color:{c['mint']};letter-spacing:.12em;text-transform:uppercase;margin-top:3px">Feed library sync</div></td>
    <td align="right" valign="middle"><span style="display:inline-block;background:{c['gold']};color:{c['green']};font-family:{_FONT};font-size:11px;font-weight:bold;letter-spacing:.1em;text-transform:uppercase;padding:5px 12px;border-radius:999px">{env}</span></td>
  </tr></table>
</td></tr>
<tr><td bgcolor="{c['gold']}" style="background:{c['gold']};height:4px;line-height:4px;font-size:0">&nbsp;</td></tr>
{inner}
<tr><td style="padding:16px 24px 22px;border-top:1px solid {c['line']};font-family:{_FONT};font-size:12px;line-height:1.5;color:{c['soft']}">
  Sent to every active RationSmart admin after each feed sync. Server: <b>{env}</b>.<br/>Full history: {esc(_WHERE)}.
</td></tr>
</table></td></tr></table></body></html>"""


def _banner(tone: str, title: str, line: str, when: str) -> str:
    t, c, esc = _TONES[tone], _C, html.escape
    return f"""<tr><td style="padding:22px 24px 4px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{t['bg']};border-left:5px solid {t['line']};border-radius:8px">
<tr><td style="padding:14px 18px;font-family:{_FONT}">
  <div style="font-size:19px;font-weight:bold;color:{t['ink']}">{t['icon']}&nbsp; {esc(title)}</div>
  <div style="font-size:14px;line-height:1.5;color:{t['ink']};margin-top:5px">{esc(line)}</div>
  <div style="font-size:12px;color:{c['soft']};margin-top:7px">{esc(when)}</div>
</td></tr></table></td></tr>"""


def _section_title(text: str) -> str:
    c = _C
    return (f'<div style="font-family:{_FONT};font-size:11px;font-weight:bold;color:{c["green2"]};'
            f'letter-spacing:.1em;text-transform:uppercase;padding:0 4px 8px">{html.escape(text)}</div>')


def _tiles(title: str, items: Sequence[Tuple[str, Optional[int], bool]]) -> str:
    c, warn = _C, _TONES["warn"]
    cells = ""
    for label, value, alert in items:
        bg, line, num = (warn["bg"], warn["line"], warn["ink"]) if alert else (c["tile"], c["line"], c["green"])
        shown = "-" if value is None else f"{value:,}"
        cells += f"""<td width="25%" valign="top" style="padding:4px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{bg};border:1px solid {line};border-radius:8px">
<tr><td align="center" style="padding:12px 4px;font-family:{_FONT}">
  <div style="font-size:26px;font-weight:bold;line-height:1.1;color:{num}">{shown}</div>
  <div style="font-size:11px;color:{c['label']};letter-spacing:.06em;text-transform:uppercase;margin-top:4px">{html.escape(label)}</div>
</td></tr></table></td>"""
    return f"""<tr><td style="padding:16px 20px 0">{_section_title(title)}
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>{cells}</tr></table></td></tr>"""


def _note(title: str, text: str) -> str:
    c = _C
    return f"""<tr><td style="padding:16px 24px 0">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{c['tile']};border:1px solid {c['line']};border-radius:8px">
<tr><td style="padding:12px 16px;font-family:{_FONT};font-size:14px;line-height:1.5;color:{c['ink']}">
  <b style="color:{c['green']}">{html.escape(title)}</b><br/>{html.escape(text)}
</td></tr></table></td></tr>"""


def _reasons(title: str, items: Sequence[Tuple[str, int]]) -> str:
    if not items:
        return ""
    c = _C
    rows = "".join(
        f"""<tr><td valign="top" style="padding:6px 10px 6px 0;width:1%">
<span style="display:inline-block;min-width:22px;text-align:center;background:{c['tile']};border:1px solid {c['line']};border-radius:999px;font-family:{_FONT};font-size:12px;font-weight:bold;color:{c['green']};padding:2px 8px">{count}</span></td>
<td style="padding:6px 0;font-family:{_FONT};font-size:13px;line-height:1.45;color:{c['ink']};border-bottom:1px solid #edf3ef">{html.escape(reason)}</td></tr>"""
        for reason, count in items
    )
    return f"""<tr><td style="padding:18px 24px 0">{_section_title(title)}
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{rows}</table></td></tr>"""


def _details(rows: Sequence[Tuple[str, str]], mono_last: bool = False) -> str:
    c, esc = _C, html.escape
    body = ""
    for i, (k, v) in enumerate(rows):
        mono = mono_last and i == len(rows) - 1
        value_style = "font-family:Menlo,Consolas,monospace;font-size:12px" if mono else f"font-family:{_FONT};font-size:13px"
        body += (f'<tr><td style="padding:5px 12px 5px 0;font-family:{_FONT};font-size:13px;color:{c["soft"]};'
                 f'white-space:nowrap;vertical-align:top">{esc(k)}</td>'
                 f'<td style="padding:5px 0;{value_style};color:{c["ink"]}">{esc(v)}</td></tr>')
    return f"""<tr><td style="padding:18px 24px 0">{_section_title("Run details")}
<table role="presentation" cellpadding="0" cellspacing="0" border="0">{body}</table></td></tr>"""


def _attachments(attached: Sequence[str]) -> str:
    if not attached:
        return ""
    c, esc = _C, html.escape
    rows = ""
    for name in attached:
        what = ("Summary, skipped rows and skipped local names" if name.endswith("-result.xlsx")
                else "The file that was imported")
        rows += f"""<tr><td valign="top" style="padding:6px 10px 6px 0;font-size:16px;width:1%">&#128206;</td>
<td style="padding:6px 0;font-family:{_FONT}"><div style="font-size:13px;font-weight:bold;color:{c['ink']}">{esc(name)}</div>
<div style="font-size:12px;color:{c['soft']}">{esc(what)}</div></td></tr>"""
    return f"""<tr><td style="padding:18px 24px 6px">{_section_title("Attached")}
<table role="presentation" cellpadding="0" cellspacing="0" border="0">{rows}</table></td></tr>"""


def build_body(s: dict, attached: Sequence[str]) -> Tuple[str, str]:
    """(text, html) of the run email. Every value is escaped in the HTML part."""
    rows = _figure_rows(s)
    reasons = [("Skipped rows", s["top_row_reasons"]), ("Local names not saved", s["top_name_reasons"])]
    tone, title, line = _status_of(s)

    text_lines = [f"RationSmart feed sync: {title}", line, ""]
    text_lines += [f"{k}: {v}" for k, v in rows]
    if tone == "fail":
        text_lines += ["", "What to do: " + _failure_hint(s)]
    for heading, items in reasons:
        if items:
            text_lines += ["", f"Top reasons, {heading.lower()}:"]
            text_lines += [f"  {count} x {reason}" for reason, count in items]
    if attached:
        text_lines += ["", "Attached: " + ", ".join(attached)]
    text_lines += ["", f"Details: {_WHERE}.", "", "-- RationSmart"]

    when = f"{s['trigger'].capitalize()} · finished {s['finished_at']}"
    inner = _banner(tone, title, line, when)
    if s["status"] == "success":
        inner += _tiles("Feeds", [
            ("Added", s["inserted"], False), ("Updated", s["updated"], False),
            ("Unchanged", s["unchanged"], False), ("Skipped", s["skipped"], bool(s["skipped"])),
        ])
        inner += _tiles("Local names", [
            ("Added", s["names_inserted"], False), ("Changed", s["names_updated"], False),
            ("Unchanged", s["names_unchanged"], False), ("Not saved", s["names_skipped"], bool(s["names_skipped"])),
        ])
    else:
        inner += _note("What to do", _failure_hint(s))
    for heading, items in reasons:
        inner += _reasons(f"Top reasons: {heading.lower()}", items)
    inner += _details([
        ("Trigger", s["trigger"].capitalize()),
        ("Started by", s["started_by"] or ("Scheduler" if s["trigger"] == "scheduled" else "-")),
        ("Started", s["started_at"]),
        ("Finished", s["finished_at"]),
        ("Rows in the file", f"{s['total']:,}"),
        ("Run id", s["log_id"]),
    ], mono_last=True)
    inner += _attachments(attached)
    preheader = f"{title}: {s['inserted']} added, {s['updated']} updated, {s['skipped']} skipped."
    return "\n".join(text_lines), _page(preheader, inner)


def build_not_started_body(reason: str, now: datetime) -> Tuple[str, str]:
    """(text, html) of the "did not run" email."""
    hint = _NOT_STARTED_HINT.get(reason, "Open Admin › Feed Sync to check the settings.")
    text = (
        "RationSmart feed sync did not run\n\n"
        f"Server: {env_label()}\nDate: {_fmt_time(now)}\nReason: {reason}\n\n"
        f"Today is the sync day, but the scheduled sync could not start.\nWhat to do: {hint}\n\n-- RationSmart"
    )
    inner = _banner("fail", "Sync did not run", f"The scheduled sync could not start: {reason}.",
                    f"Scheduled · {_fmt_time(now)}")
    inner += _note("What to do", hint)
    inner += _details([("Trigger", "Scheduled"), ("Date", _fmt_time(now)), ("Reason", reason)])
    inner += '<tr><td style="padding:0 0 10px"></td></tr>'
    return text, _page(f"Feed sync did not run: {reason}", inner)


# ── Result workbook ───────────────────────────────────────────────────────────

def _text_cell(ws, row: int, col: int, value) -> None:
    """Numbers stay numbers; any other value is written as plain text. Cells hold
    CLIMDES data, and Excel would run a text starting with = + - @ as a formula."""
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
        subject = f"[{env_label()}] ❌ RationSmart feed sync did not run ({_fmt_day(now)}): {reason}"
        text, body_html = build_not_started_body(reason, now)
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
