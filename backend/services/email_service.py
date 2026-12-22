"""
Email service for RationSmart v4.0.
Reads SMTP config from settings (not os.getenv) so it respects the .env file.
"""
import asyncio
import html
import logging
import smtplib
from datetime import datetime, timezone
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional, Sequence, Tuple

from app.config import settings

logger = logging.getLogger(__name__)

# (file name, bytes, MIME type), e.g. ("result.xlsx", b"...", "application/vnd...sheet")
Attachment = Tuple[str, bytes, str]


class EmailService:
    def __init__(self):
        self.smtp_server = settings.smtp_server
        self.smtp_port = settings.smtp_port
        self.smtp_username = settings.smtp_username
        self.smtp_password = settings.smtp_password
        self.from_email = settings.from_email
        self.from_name = settings.from_name
        self.is_configured = bool(self.smtp_username and self.smtp_password)
        if not self.is_configured:
            logger.warning("SMTP credentials not set — email sending will be simulated.")

    # ── HTML templates ────────────────────────────────────────────────────────

    def _pin_reset_url(self, token: str) -> str:
        return f"{settings.api_base_url}/v1/auth/reset-pin-link?token={token}"

    def _pin_reset_html(self, user_name: str, token: str, minutes: int) -> str:
        url = html.escape(self._pin_reset_url(token), quote=True)
        user_name = html.escape(user_name)
        return f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<div style="background:#fff;border-radius:8px;padding:30px;box-shadow:0 2px 6px rgba(0,0,0,.1)">
  <h2 style="color:#2c5aa0">Hello {user_name},</h2>
  <p>We received a request to reset your RationSmart PIN. Tap the button to choose a new PIN.</p>
  <div style="text-align:center;margin:30px 0">
    <a href="{url}" style="background:#2c5aa0;color:#fff;padding:14px 32px;border-radius:6px;text-decoration:none;font-size:16px;font-weight:bold;display:inline-block">
      Reset my PIN
    </a>
  </div>
  <p style="color:#555">The link works once, for {minutes} minutes. Your current PIN keeps working until you choose a new one.</p>
  <p style="color:#856404;background:#fff3cd;padding:12px;border-radius:6px">
    If you did not ask for this, ignore this email: your PIN has not changed.
  </p>
</div>
</body></html>"""

    def _pin_reset_text(self, user_name: str, token: str, minutes: int) -> str:
        return (
            f"Hello {user_name},\n\n"
            f"We received a request to reset your RationSmart PIN.\n"
            f"Open this link to choose a new PIN:\n\n"
            f"{self._pin_reset_url(token)}\n\n"
            f"The link works once, for {minutes} minutes. Your current PIN keeps working until you choose a new one.\n\n"
            f"If you did not ask for this, ignore this email: your PIN has not changed.\n\n-- RationSmart"
        )

    def _verification_html(self, user_name: str, token: str) -> str:
        verify_url = f"{settings.api_base_url}/v1/auth/verify-email-link?token={token}"
        return f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<div style="background:#fff;border-radius:8px;padding:30px;box-shadow:0 2px 6px rgba(0,0,0,.1)">
  <h2 style="color:#2c5aa0">Hello {user_name}, welcome to RationSmart!</h2>
  <p>Please click the button below to verify your email address and activate your account.</p>
  <div style="text-align:center;margin:30px 0">
    <a href="{verify_url}" style="background:#2c5aa0;color:#fff;padding:14px 32px;border-radius:6px;text-decoration:none;font-size:16px;font-weight:bold;display:inline-block">
      Verify Email
    </a>
  </div>
  <p style="color:#888;font-size:13px">This link expires in 24 hours. If you did not create a RationSmart account, you can ignore this email.</p>
</div>
</body></html>"""

    def _admin_granted_html(self, user_name: str, granted_by: str) -> str:
        ts = datetime.now(timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
        user_name = html.escape(user_name)
        granted_by = html.escape(granted_by)
        return f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<div style="background:#fff;border-radius:8px;padding:30px;box-shadow:0 2px 6px rgba(0,0,0,.1)">
  <h2 style="color:#2c5aa0">Hello {user_name},</h2>
  <p>You have been granted <strong>Admin</strong> privileges on RationSmart by {granted_by}.</p>
  <p>You can now access the admin dashboard for user, feed, and content management.</p>
  <p style="color:#856404;background:#fff3cd;padding:12px;border-radius:6px">
    <strong>Security notice:</strong> If you did not expect this change, contact another admin or support immediately.
  </p>
  <p style="color:#666;font-size:13px">Granted on {ts}.</p>
</div>
</body></html>"""

    def _admin_granted_text(self, user_name: str, granted_by: str) -> str:
        ts = datetime.now(timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
        return (
            f"Hello {user_name},\n\n"
            f"You have been granted Admin privileges on RationSmart by {granted_by}.\n\n"
            f"If you did not expect this change, contact another admin or support immediately.\n\n"
            f"Granted on {ts}.\n\n-- RationSmart"
        )

    def _admin_notification_html(self, admin_name: str, promoted_name: str, promoted_email: str, granted_by: str) -> str:
        ts = datetime.now(timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
        admin_name = html.escape(admin_name)
        promoted_name = html.escape(promoted_name)
        promoted_email = html.escape(promoted_email)
        granted_by = html.escape(granted_by)
        return f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<div style="background:#fff;border-radius:8px;padding:30px;box-shadow:0 2px 6px rgba(0,0,0,.1)">
  <h2 style="color:#2c5aa0">Hello {admin_name},</h2>
  <p><strong>{promoted_name}</strong> ({promoted_email}) was just granted <strong>Admin</strong> privileges on RationSmart by {granted_by}.</p>
  <p style="color:#856404;background:#fff3cd;padding:12px;border-radius:6px">
    <strong>Security notice:</strong> If you did not expect this change, please review it and contact support if it looks unauthorized.
  </p>
  <p style="color:#666;font-size:13px">Granted on {ts}.</p>
</div>
</body></html>"""

    def _admin_notification_text(self, admin_name: str, promoted_name: str, promoted_email: str, granted_by: str) -> str:
        ts = datetime.now(timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
        return (
            f"Hello {admin_name},\n\n"
            f"{promoted_name} ({promoted_email}) was just granted Admin privileges on RationSmart by {granted_by}.\n\n"
            f"If you did not expect this change, please review it and contact support if it looks unauthorized.\n\n"
            f"Granted on {ts}.\n\n-- RationSmart"
        )

    # ── Send helper ───────────────────────────────────────────────────────────

    def _build_message(
        self, to_email: str, subject: str, text: str, html: str,
        attachments: Optional[Sequence[Attachment]] = None,
    ) -> MIMEMultipart:
        """Text + HTML body. With attachments the body is wrapped in a
        multipart/mixed message; without, the message is built exactly as before."""
        body = MIMEMultipart("alternative")
        body.attach(MIMEText(text, "plain"))
        body.attach(MIMEText(html, "html"))
        if attachments:
            msg = MIMEMultipart("mixed")
            msg.attach(body)
            for filename, content, mime_type in attachments:
                maintype, _, subtype = mime_type.partition("/")
                part = MIMEBase(maintype, subtype or "octet-stream")
                part.set_payload(content)
                encoders.encode_base64(part)
                part.add_header("Content-Disposition", "attachment", filename=filename)
                msg.attach(part)
        else:
            msg = body
        msg["Subject"] = subject
        msg["From"] = f"{self.from_name} <{self.from_email}>"
        msg["To"] = to_email
        return msg

    def _send(
        self, to_email: str, subject: str, text: str, html: str,
        attachments: Optional[Sequence[Attachment]] = None,
    ) -> Tuple[bool, Optional[str]]:
        msg = self._build_message(to_email, subject, text, html, attachments)

        if not self.is_configured:
            logger.info("[SIMULATED] Email not sent (SMTP not configured) | Subject: %s", subject)
            return True, None

        try:
            with smtplib.SMTP(self.smtp_server, self.smtp_port) as server:
                server.starttls()
                server.login(self.smtp_username, self.smtp_password)
                server.send_message(msg)
            logger.info("Email sent | Subject: %s", subject)
            return True, None
        except Exception as exc:
            logger.error("Failed to send email | Subject: %s | %s: %s", subject, type(exc).__name__, exc)
            return False, str(exc)

    # ── Public API ────────────────────────────────────────────────────────────

    async def send_pin_reset_link_email(
        self, to_email: str, user_name: str, token: str, minutes: int
    ) -> Tuple[bool, Optional[str]]:
        # smtplib blocks; in a worker thread a slow mail server doesn't stall other requests.
        return await asyncio.to_thread(
            self._send,
            to_email,
            subject="Reset your RationSmart PIN",
            text=self._pin_reset_text(user_name, token, minutes),
            html=self._pin_reset_html(user_name, token, minutes),
        )

    async def send_verification_email(
        self, to_email: str, user_name: str, token: str
    ) -> Tuple[bool, Optional[str]]:
        verify_url = f"{settings.api_base_url}/v1/auth/verify-email-link?token={token}"
        text = (
            f"Hello {user_name},\n\n"
            f"Please open the link below to verify your email and activate your RationSmart account:\n\n"
            f"{verify_url}\n\n"
            f"This link expires in 24 hours.\n\n-- RationSmart"
        )
        # smtplib blocks; in a worker thread a slow mail server doesn't stall every other request.
        return await asyncio.to_thread(
            self._send,
            to_email,
            subject="Verify your RationSmart email",
            text=text,
            html=self._verification_html(user_name, token),
        )

    async def send_welcome_email(
        self, to_email: str, user_name: str
    ) -> Tuple[bool, Optional[str]]:
        text = f"Hello {user_name},\n\nWelcome to RationSmart! Your account is ready.\n\n-- RationSmart"
        html = f"<p>Hello <strong>{user_name}</strong>,</p><p>Welcome to RationSmart! Your account is ready.</p>"
        return self._send(to_email, subject="Welcome to RationSmart", text=text, html=html)

    async def send_admin_granted_email(
        self, to_email: str, user_name: str, granted_by: str
    ) -> Tuple[bool, Optional[str]]:
        return self._send(
            to_email,
            subject="You've been made a RationSmart Admin",
            text=self._admin_granted_text(user_name, granted_by),
            html=self._admin_granted_html(user_name, granted_by),
        )

    async def send_admin_notification_email(
        self, to_email: str, admin_name: str, promoted_name: str, promoted_email: str, granted_by: str
    ) -> Tuple[bool, Optional[str]]:
        return self._send(
            to_email,
            subject="New RationSmart Admin granted",
            text=self._admin_notification_text(admin_name, promoted_name, promoted_email, granted_by),
            html=self._admin_notification_html(admin_name, promoted_name, promoted_email, granted_by),
        )

    async def send_feed_sync_report(
        self, to_email: str, subject: str, text: str, html: str,
        attachments: Optional[Sequence[Attachment]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Feed-sync result email (services/feed_sync_notify.py); the body is built by the caller."""
        # smtplib blocks; in a worker thread a slow mail server doesn't stall the event loop.
        return await asyncio.to_thread(
            self._send, to_email, subject, text, html, attachments,
        )

    def get_email_config(self) -> dict:
        base = {
            "smtp_server": self.smtp_server,
            "smtp_port": self.smtp_port,
            "from_email": self.from_email,
        }
        if not self.is_configured:
            return {**base, "status": "not_configured", "message": "SMTP credentials not set"}
        try:
            with smtplib.SMTP(self.smtp_server, self.smtp_port) as server:
                server.starttls()
                server.login(self.smtp_username, self.smtp_password)
            return {**base, "status": "configured", "message": "SMTP connection OK"}
        except Exception:
            # The mail server's error text stays in the server log, never in the reply.
            logger.exception("SMTP connection check failed")
            return {**base, "status": "error", "message": "SMTP connection failed; see the server log"}


email_service = EmailService()
