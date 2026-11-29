"""Minimal, truthful transactional email.

No provider is configured by default, so delivery is reported honestly instead of
faked. Configure via environment variables to enable real SMTP delivery:

    SMTP_HOST       mail server host            (required to enable)
    SMTP_FROM       From: address               (required to enable)
    SMTP_PORT       default 587 (STARTTLS)
    SMTP_USERNAME   optional auth user
    SMTP_PASSWORD   optional auth password

When unconfigured, callers fall back to surfacing the secure setup link to the
authorized admin for manual delivery. The message body (which may carry an
invitation link) is NEVER logged.

`send_email` is SYNCHRONOUS. The public signup submit path therefore does NOT call
it (it must never block on an SMTP connection); only admin-triggered actions
(approve/reject/resend) send mail, and those are low-volume.

PRODUCTION PREREQUISITE before enabling SMTP broadly: route transactional email
through a durable background/outbox mechanism rather than sending inline. The
existing `background_jobs` worker is clinic-scoped (requires a clinic_id) and so
cannot carry the pre-tenant signup-confirmation email; a small pre-tenant outbox
is the correct home for that and for retrying `failed` deliveries. `SENT` below
means "accepted by the configured mail server", NOT a guarantee of inbox delivery.
"""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage

_logger = logging.getLogger("healthcare.email")

# Delivery states persisted by callers: see signup_requests.invitation_delivery.
NOT_CONFIGURED = "not_configured"
SENT = "sent"
FAILED = "failed"


def email_configured() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_FROM"))


def send_email(*, to: str, subject: str, body: str) -> str:
    """Send one message. Returns 'sent', 'failed', or 'not_configured'. Never raises."""
    if not email_configured():
        return NOT_CONFIGURED
    try:
        message = EmailMessage()
        message["From"] = os.environ["SMTP_FROM"]
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        host = os.environ["SMTP_HOST"]
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.starttls(context=ssl.create_default_context())
            if os.environ.get("SMTP_USERNAME"):
                server.login(os.environ["SMTP_USERNAME"], os.environ.get("SMTP_PASSWORD", ""))
            server.send_message(message)
        return SENT
    except Exception:
        # Subject/recipient only — never the body, which may contain an invitation link.
        _logger.warning("email_send_failed to=%s subject=%s", to, subject, exc_info=True)
        return FAILED
