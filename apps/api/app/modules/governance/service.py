from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.tenant import set_tenant_context
from app.modules.audit.service import record_event
from app.modules.identity.service import create_staff_invitation


def active_support_permissions(db: Session, clinic_id: UUID, access_id: UUID) -> set[str]:
    """Return the bounded permission grant for an unexpired, non-revoked support session."""
    row = db.execute(text("""
        SELECT permissions
        FROM support_access_sessions
        WHERE clinic_id = :clinic_id AND id = :id
          AND revoked_at IS NULL AND starts_at <= now() AND expires_at > now()
    """), {"clinic_id": clinic_id, "id": access_id}).scalar_one_or_none()
    return set(row or [])


def require_support_permission(db: Session, clinic_id: UUID, access_id: UUID, permission: str) -> None:
    if permission not in active_support_permissions(db, clinic_id, access_id):
        raise PermissionError("support access is missing, expired, revoked, or does not grant this permission")


class ClinicCreateError(RuntimeError):
    """Raised by create_clinic_and_owner_invitation; the route maps code/http_status to the envelope."""

    def __init__(self, code: str, message: str, http_status: int):
        self.code = code
        self.message = message
        self.http_status = http_status
        super().__init__(message)


def create_clinic_and_owner_invitation(
    db: Session,
    *,
    name: str,
    slug: str,
    timezone: str,
    default_currency: str,
    owner_email: str,
    actor_user_id: UUID,
    request_id: UUID,
) -> tuple[dict, str]:
    """Create exactly one clinic and issue an OWNER staff invitation for it, in the
    caller's transaction (the caller commits). Returns (clinic_row, invitation_token).

    Shared by the platform-admin clinic-create route and the signup-approval flow so
    both go through one code path. Raises ClinicCreateError on a duplicate slug; the
    caller rolls back and maps the error. Mirrors the existing invitation mechanism
    (hashed, single-use, 24h expiry) — no new account or auth model is introduced.
    """
    try:
        clinic = db.execute(text("""
            INSERT INTO clinics (name, slug, timezone, default_currency)
            VALUES (:name, :slug, :timezone, :currency)
            RETURNING id, name, slug, status, timezone, default_currency, created_at
        """), {"name": name.strip(), "slug": slug.strip().lower(), "timezone": timezone, "currency": default_currency}).mappings().one()
    except IntegrityError as exc:
        if "clinics_slug_key" in str(exc):
            raise ClinicCreateError("DUPLICATE", "A clinic with this slug already exists.", 409) from exc
        raise
    # Owner invitation runs under the new clinic's tenant context (staff_invitations is RLS-scoped).
    set_tenant_context(db, clinic["id"], actor_user_id)
    invitation_token = create_staff_invitation(db, clinic["id"], None, owner_email, role_name="owner")
    record_event(db, clinic_id=None, actor_user_id=actor_user_id, action="admin.clinic.create", entity_type="clinic", entity_id=clinic["id"], outcome="success", request_id=request_id, metadata={"name": clinic["name"], "slug": clinic["slug"], "owner_email": owner_email})
    return dict(clinic), invitation_token
