from __future__ import annotations

import re
import secrets
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.email import send_email
from app.core.security import hash_token, new_opaque_token
from app.db.tenant import set_tenant_context
from app.modules.governance.service import ClinicCreateError, create_clinic_and_owner_invitation
from app.modules.identity.service import create_staff_invitation, normalize_email


class SignupError(RuntimeError):
    """Raised by the service layer; the route maps code/http_status to the API envelope."""

    def __init__(self, code: str, message: str, http_status: int):
        self.code = code
        self.message = message
        self.http_status = http_status
        super().__init__(message)


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:60].strip("-")
    return slug if len(slug) >= 2 else "clinic"


def _unique_slug(db: Session, base: str) -> str:
    candidate = base
    for _ in range(6):
        if db.execute(text("SELECT 1 FROM clinics WHERE slug = :s"), {"s": candidate}).scalar_one_or_none() is None:
            return candidate
        candidate = f"{base[:52]}-{secrets.token_hex(3)}"
    return f"{base[:46]}-{secrets.token_hex(6)}"


def _setup_url(token: str) -> str:
    return f"{get_settings().public_app_url.rstrip('/')}/setup/staff?token={token}"


def _owner_invite_body(owner_name: str, clinic_name: str, setup_url: str) -> str:
    return (
        f"Hello {owner_name},\n\n"
        f'Your clinic "{clinic_name}" has been approved on care/fully.\n'
        f"Set up your owner account here (link valid for 24 hours):\n\n{setup_url}\n\n"
        "If you did not request this, you can ignore this email."
    )


def _store_delivery(status: str) -> str:
    """Map the email helper's state onto the invitation_delivery column values."""
    return "sent" if status == "sent" else "failed" if status == "failed" else "manual"


def submit_signup_request(db: Session, *, clinic_name: str, owner_name: str, email: str,
                          contact_number: str | None, clinic_type: str | None,
                          requested_plan_code: str | None, timezone: str) -> str:
    """Record a pending signup request and return its unguessable public reference.

    Enumeration-safe: we never branch the response on whether the email already has an
    account (that check is deferred to approval). A duplicate PENDING request collapses
    via the partial unique index; the caller still receives a fresh, non-persisted
    reference, so the response shape is identical for a new request and a resubmit.
    """
    normalized = normalize_email(email)
    reference = new_opaque_token()
    created = db.execute(text("""
        INSERT INTO signup_requests
            (public_reference, clinic_name, owner_name, normalized_email, contact_number, clinic_type, requested_plan_code, timezone)
        VALUES (:ref, :clinic_name, :owner_name, :email, :contact, :ctype, :plan, :tz)
        ON CONFLICT (normalized_email) WHERE status = 'pending' DO NOTHING
        RETURNING public_reference
    """), {"ref": reference, "clinic_name": clinic_name.strip(), "owner_name": owner_name.strip(),
           "email": normalized, "contact": (contact_number or None), "ctype": (clinic_type or None),
           "plan": (requested_plan_code or None), "tz": timezone}).scalar_one_or_none()
    if created is not None:
        return created
    # Duplicate PENDING request: return the freshly generated, NON-persisted reference. The response
    # shape stays identical, but we never hand back another applicant's tracking id, and this value
    # does not resolve on the status endpoint — so someone who merely guesses an email cannot read a
    # third party's request status or clinic name. Trade-off: a genuine resubmitter who lost their
    # original reference cannot recover it here (they contact support).
    return reference


def public_status(db: Session, reference: str) -> dict | None:
    """Minimal, non-PII status for the applicant's own reference. No internal ids/email."""
    row = db.execute(text("""
        SELECT clinic_name, status, submitted_at, reviewed_at
        FROM signup_requests WHERE public_reference = :ref
    """), {"ref": reference}).mappings().one_or_none()
    return dict(row) if row else None


def signup_stats(db: Session) -> dict:
    row = db.execute(text("""
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE status = 'pending') AS pending,
               COUNT(*) FILTER (WHERE status = 'approved') AS approved,
               COUNT(*) FILTER (WHERE status = 'rejected') AS rejected,
               COUNT(*) FILTER (WHERE submitted_at >= now() - interval '7 days') AS recent_7d
        FROM signup_requests
    """)).mappings().one()
    return dict(row)


def list_signup_requests(db: Session, *, status_filter: str, search: str | None, limit: int) -> list[dict]:
    sql = ("SELECT id, clinic_name, owner_name, normalized_email AS email, contact_number, clinic_type, "
           "requested_plan_code, status, submitted_at, reviewed_at, created_clinic_id, invitation_delivery, version "
           "FROM signup_requests WHERE true")
    params: dict = {"limit": limit}
    if status_filter != "all":
        sql += " AND status = :status"
        params["status"] = status_filter
    if search:
        sql += " AND (clinic_name ILIKE :q OR owner_name ILIKE :q OR normalized_email ILIKE :q)"
        params["q"] = f"%{search}%"
    sql += " ORDER BY submitted_at DESC LIMIT :limit"
    return [dict(r) for r in db.execute(text(sql), params).mappings().all()]


def get_signup_request(db: Session, request_id: UUID) -> dict | None:
    row = db.execute(text("""
        SELECT id, clinic_name, owner_name, normalized_email AS email, contact_number, clinic_type,
               requested_plan_code, timezone, default_currency, status, reviewed_by_user_id, reviewed_at,
               rejection_reason, created_clinic_id, invitation_id, invitation_delivery, version,
               submitted_at, created_at, updated_at
        FROM signup_requests WHERE id = :id
    """), {"id": request_id}).mappings().one_or_none()
    return dict(row) if row else None


def _load_pending_for_update(db: Session, request_id: UUID, expected_version: int) -> dict:
    req = db.execute(text("""
        SELECT id, clinic_name, owner_name, normalized_email, requested_plan_code, timezone, default_currency, status, version
        FROM signup_requests WHERE id = :id FOR UPDATE
    """), {"id": request_id}).mappings().one_or_none()
    if req is None:
        raise SignupError("NOT_FOUND", "Signup request not found.", 404)
    if req["status"] != "pending":
        raise SignupError("CONFLICT", "This request has already been decided.", 409)
    if req["version"] != expected_version:
        raise SignupError("VERSION_CONFLICT", "This request changed since you loaded it.", 409)
    return dict(req)


def approve_signup_request(db: Session, admin_user_id: UUID, request_id: UUID, *, expected_version: int,
                           plan_code: str | None, slug_override: str | None, request_uuid: UUID) -> dict:
    """Approve a pending request: create exactly one clinic + an OWNER invitation, atomically.

    Idempotent/concurrency-safe: the row is locked FOR UPDATE and the version is checked, so a
    retried or concurrent approval sees status != pending and raises CONFLICT instead of creating
    a duplicate clinic. If clinic creation fails, the whole transaction rolls back and the request
    stays pending (recoverable). Caller commits.
    """
    req = _load_pending_for_update(db, request_id, expected_version)
    # Rows written by submit are already canonical; re-normalize so a legacy/manual row cannot
    # dodge the email-level lock or duplicate checks with case/whitespace differences.
    email = normalize_email(req["normalized_email"])
    # Serialize all approvals for the same owner email (transaction-scoped; released on commit/
    # rollback) so sequential or concurrent approvals can never each create a clinic for it.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:k AS text), 0))"), {"k": f"signup-approve:{email}"})
    # 1) The email must not already belong to an active account (users.normalized_email is unique).
    if db.execute(text("SELECT 1 FROM users WHERE normalized_email = :email AND status = 'active'"), {"email": email}).scalar_one_or_none() is not None:
        raise SignupError("EMAIL_TAKEN", "An active account already uses this email, so this request cannot be approved.", 409)
    # 2) Another approved signup request already created a clinic for this email — never a second one.
    if db.execute(text("SELECT 1 FROM signup_requests WHERE normalized_email = :email AND status = 'approved' AND created_clinic_id IS NOT NULL"), {"email": email}).scalar_one_or_none() is not None:
        raise SignupError("ALREADY_ONBOARDED", "A clinic has already been created for this email from another request. Use Resend on that request if the owner link expired.", 409)
    # 3) A usable owner invitation already exists for this email in any clinic. Readable here because
    #    approval runs before any clinic context is set, and staff_invitations' read policy permits
    #    reads when app.clinic_id is unset (the same path the invitation-consume flow relies on).
    if db.execute(text("SELECT 1 FROM staff_invitations WHERE intended_normalized_email = :email AND intended_role = 'owner' AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now()"), {"email": email}).scalar_one_or_none() is not None:
        raise SignupError("INVITATION_PENDING", "An owner invitation for this email is already outstanding.", 409)
    slug = slug_override or _unique_slug(db, _slugify(req["clinic_name"]))
    try:
        clinic, token = create_clinic_and_owner_invitation(
            db, name=req["clinic_name"], slug=slug, timezone=req["timezone"],
            default_currency=req["default_currency"], owner_email=email,
            actor_user_id=admin_user_id, request_id=request_uuid,
        )
    except ClinicCreateError as exc:
        raise SignupError(exc.code, exc.message, exc.http_status) from exc
    invitation_id = db.execute(text("SELECT id FROM staff_invitations WHERE token_hash = :th"), {"th": hash_token(token)}).scalar_one()
    chosen_plan = plan_code or req["requested_plan_code"]
    if chosen_plan:
        plan_id = db.execute(text("SELECT id FROM plans WHERE code = :code AND active"), {"code": chosen_plan}).scalar_one_or_none()
        if plan_id is not None:
            db.execute(text("INSERT INTO clinic_subscriptions (clinic_id, plan_id, status) VALUES (:cid, :pid, 'trialing')"),
                       {"cid": clinic["id"], "pid": plan_id})
    setup_url = _setup_url(token)
    delivery = _store_delivery(send_email(
        to=email, subject="Your care/fully clinic is ready — set up your owner account",
        body=_owner_invite_body(req["owner_name"], req["clinic_name"], setup_url)))
    db.execute(text("""
        UPDATE signup_requests
        SET status = 'approved', created_clinic_id = :cid, invitation_id = :iid, reviewed_by_user_id = :uid,
            reviewed_at = now(), invitation_delivery = :delivery, updated_at = now(), version = version + 1
        WHERE id = :id
    """), {"cid": clinic["id"], "iid": invitation_id, "uid": admin_user_id, "delivery": delivery, "id": request_id})
    return {"clinic": clinic, "created_clinic_id": clinic["id"], "setup_url": setup_url, "invitation_delivery": delivery}


def reject_signup_request(db: Session, admin_user_id: UUID, request_id: UUID, *, expected_version: int, reason: str) -> None:
    req = _load_pending_for_update(db, request_id, expected_version)
    db.execute(text("""
        UPDATE signup_requests
        SET status = 'rejected', rejection_reason = :reason, reviewed_by_user_id = :uid,
            reviewed_at = now(), updated_at = now(), version = version + 1
        WHERE id = :id
    """), {"reason": reason.strip(), "uid": admin_user_id, "id": request_id})
    # Only actually emails when a provider is configured.
    send_email(to=req["normalized_email"], subject="Update on your care/fully signup request",
               body=f"Hello {req['owner_name']},\n\nAfter review we are unable to approve your request at this time.\n\nReason: {reason.strip()}")


def resend_owner_invitation(db: Session, admin_user_id: UUID, request_id: UUID) -> dict:
    """Re-issue the OWNER invitation for an approved request (e.g. the first link expired),
    revoking any outstanding one first. Refused if the owner already activated."""
    req = db.execute(text("""
        SELECT id, status, normalized_email, owner_name, clinic_name, created_clinic_id
        FROM signup_requests WHERE id = :id FOR UPDATE
    """), {"id": request_id}).mappings().one_or_none()
    if req is None:
        raise SignupError("NOT_FOUND", "Signup request not found.", 404)
    if req["status"] != "approved" or req["created_clinic_id"] is None:
        raise SignupError("CONFLICT", "Only an approved request with a created clinic can resend an invitation.", 409)
    clinic_id = req["created_clinic_id"]
    set_tenant_context(db, clinic_id, admin_user_id)
    if db.execute(text("SELECT 1 FROM users WHERE clinic_id = :cid AND normalized_email = :email AND status = 'active'"),
                  {"cid": clinic_id, "email": req["normalized_email"]}).scalar_one_or_none() is not None:
        raise SignupError("ALREADY_ACTIVE", "The owner has already activated their account.", 409)
    db.execute(text("""
        UPDATE staff_invitations SET revoked_at = now()
        WHERE clinic_id = :cid AND intended_normalized_email = :email AND consumed_at IS NULL AND revoked_at IS NULL
    """), {"cid": clinic_id, "email": req["normalized_email"]})
    token = create_staff_invitation(db, clinic_id, None, req["normalized_email"], role_name="owner")
    invitation_id = db.execute(text("SELECT id FROM staff_invitations WHERE token_hash = :th"), {"th": hash_token(token)}).scalar_one()
    setup_url = _setup_url(token)
    delivery = _store_delivery(send_email(
        to=req["normalized_email"], subject="Your care/fully owner setup link (re-sent)",
        body=_owner_invite_body(req["owner_name"], req["clinic_name"], setup_url)))
    db.execute(text("UPDATE signup_requests SET invitation_id = :iid, invitation_delivery = :d, updated_at = now() WHERE id = :id"),
               {"iid": invitation_id, "d": delivery, "id": request_id})
    return {"setup_url": setup_url, "invitation_delivery": delivery}
