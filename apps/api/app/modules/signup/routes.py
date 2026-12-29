"""Public clinic signup + Platform Super Admin approval queue.

Public: anyone may submit a signup request (rate-limited, enumeration-safe). A
pending request grants NO access and creates NO clinic or user. Admin: a Platform
Super Admin lists/reviews requests and approves (creates exactly one clinic +
an OWNER invitation through the existing services) or rejects them. Every admin
endpoint is platform-admin-gated on the backend; tenant isolation is untouched.
"""
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, Query, Request, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.db.tenant import set_platform_context
from app.modules.appointments.rate_limit import consume_public_management_limit
from app.modules.audit.service import record_event
from app.modules.governance.admin_routes import _platform, _write
from app.modules.identity.routes import _error
from app.modules.signup.schemas import SignupApprove, SignupReject, SignupRequestCreate
from app.modules.signup.service import (
    SignupError,
    approve_signup_request,
    get_signup_request,
    list_signup_requests,
    public_status,
    reject_signup_request,
    resend_owner_invitation,
    signup_stats,
    submit_signup_request,
)

public_router = APIRouter(prefix="/api/v1/public/signup-requests", tags=["public-signup"])
admin_router = APIRouter(prefix="/api/v1/admin/signup-requests", tags=["platform-signup"])

# Identical reply for every submit so the response never reveals whether an account exists.
_SUBMITTED = "Your request is in the review queue. An administrator will review it before any account is activated."
_DAY = 24 * 60 * 60
# Approval refusals that mean another onboarding already exists for this email. The
# request itself stays pending and recoverable; only the refusal is audited.
_CONFLICT_CODES = {"EMAIL_TAKEN", "ALREADY_ONBOARDED", "INVITATION_PENDING"}


@public_router.post("", status_code=status.HTTP_202_ACCEPTED)
def submit(payload: SignupRequestCreate, request: Request, db: Session = Depends(get_db)) -> dict:
    ip_address = request.client.host if request.client else "unknown"
    allowed = consume_public_management_limit(db, clinic_id="platform-signup", reference="signup", ip_address=ip_address, maximum=5)
    db.commit()  # persist the bucket increment even when the request is rejected
    if not allowed:
        raise _error("RATE_LIMITED", "Too many requests. Please try again later.", status.HTTP_429_TOO_MANY_REQUESTS)
    reference = submit_signup_request(
        db, clinic_name=payload.clinic_name, owner_name=payload.owner_name, email=payload.email,
        contact_number=payload.contact_number, clinic_type=payload.clinic_type,
        requested_plan_code=payload.requested_plan_code, timezone=payload.timezone,
    )
    db.commit()
    return {"data": {"status": "received", "reference": reference, "message": _SUBMITTED}, "meta": {"request_id": request.state.request_id}}


@public_router.get("/{reference}")
def status_check(reference: str, request: Request, db: Session = Depends(get_db)) -> dict:
    ip_address = request.client.host if request.client else "unknown"
    allowed = consume_public_management_limit(db, clinic_id="platform-signup", reference="signup-status", ip_address=ip_address, maximum=30)
    db.commit()  # persist the bucket increment whether or not the reference resolves, so misses still count
    if not allowed:
        raise _error("RATE_LIMITED", "Too many requests. Please try again later.", status.HTTP_429_TOO_MANY_REQUESTS)
    row = public_status(db, reference.strip())
    if row is None:
        raise _error("NOT_FOUND", "No request was found for that reference.", status.HTTP_404_NOT_FOUND)
    db.commit()
    return {"data": row, "meta": {"request_id": request.state.request_id}}


@admin_router.get("")
def list_requests(request: Request,
                  status_filter: str = Query(default="pending", alias="status", pattern="^(pending|approved|rejected|expired|all)$"),
                  search: str | None = Query(default=None, max_length=120),
                  limit: int = Query(default=50, ge=1, le=100),
                  db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    _platform(db, session_token)
    rows = list_signup_requests(db, status_filter=status_filter, search=search, limit=limit)
    stats = signup_stats(db)
    db.commit()
    return {"data": rows, "meta": {"request_id": request.state.request_id, "stats": stats, "limit": limit}}


@admin_router.get("/{request_id}")
def get_detail(request_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    _platform(db, session_token)
    row = get_signup_request(db, request_id)
    if row is None:
        raise _error("NOT_FOUND", "Signup request not found.", status.HTTP_404_NOT_FOUND)
    db.commit()
    return {"data": row, "meta": {"request_id": request.state.request_id}}


@admin_router.get("/{request_id}/history")
def get_history(request_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    _platform(db, session_token)
    rows = db.execute(text("""
        SELECT id, action, outcome, request_id, created_at
        FROM audit_events
        WHERE entity_type = 'signup_request' AND entity_id = :id AND clinic_id IS NULL
        ORDER BY created_at DESC, id DESC LIMIT 50
    """), {"id": request_id}).mappings().all()
    db.commit()
    return {"data": [dict(r) for r in rows], "meta": {"request_id": request.state.request_id}}


@admin_router.delete("/{request_id}")
def delete_request(request_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Housekeeping for the review queue: only decided requests (rejected/expired) can be removed.

    A pending request must be approved or rejected first, and an approved request is the record
    that produced a live clinic — both stay. The decision itself remains in audit_events.
    """
    session = _write(db, request, session_token, csrf_token)
    row = db.execute(text("DELETE FROM signup_requests WHERE id = :id AND status IN ('rejected', 'expired') RETURNING id, status"), {"id": request_id}).mappings().one_or_none()
    if row is None:
        existing = db.execute(text("SELECT status FROM signup_requests WHERE id = :id"), {"id": request_id}).scalar_one_or_none()
        if existing is None:
            raise _error("NOT_FOUND", "Signup request not found.", status.HTTP_404_NOT_FOUND)
        raise _error("CONFLICT", "Only rejected or expired requests can be deleted. Decide the request first.", status.HTTP_409_CONFLICT)
    record_event(db, clinic_id=None, actor_user_id=session["user_id"], action="signup_request.delete",
                 entity_type="signup_request", entity_id=request_id, outcome="success",
                 request_id=UUID(request.state.request_id), metadata={"status": row["status"]})
    db.commit()
    return {"data": {"id": row["id"], "deleted": True}, "meta": {"request_id": request.state.request_id}}


@admin_router.post("/{request_id}/approve", status_code=status.HTTP_201_CREATED)
def approve(request_id: UUID, payload: SignupApprove, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write(db, request, session_token, csrf_token)
    try:
        result = approve_signup_request(
            db, session["user_id"], request_id, expected_version=payload.expected_version,
            plan_code=payload.plan_code, slug_override=payload.slug, request_uuid=UUID(request.state.request_id),
        )
    except SignupError as exc:
        db.rollback()
        if exc.code in _CONFLICT_CODES:
            # The rollback cleared the transaction-local platform context; re-establish it so
            # the bounded conflict audit row (no email or clinic details) is committed even
            # though the approval itself was refused. Audit failure never masks the 409.
            try:
                set_platform_context(db, session["user_id"])
                record_event(db, clinic_id=None, actor_user_id=session["user_id"], action="signup_request.approve",
                             entity_type="signup_request", entity_id=request_id, outcome="conflict",
                             request_id=UUID(request.state.request_id), metadata={"code": exc.code})
                db.commit()
            except Exception:  # noqa: BLE001 - audit failure must never mask the 409
                db.rollback()
        raise _error(exc.code, exc.message, exc.http_status) from exc
    record_event(db, clinic_id=None, actor_user_id=session["user_id"], action="signup_request.approve",
                 entity_type="signup_request", entity_id=request_id, outcome="success",
                 request_id=UUID(request.state.request_id),
                 metadata={"created_clinic_id": str(result["created_clinic_id"]), "invitation_delivery": result["invitation_delivery"]})
    db.commit()
    return {"data": {"status": "approved", "created_clinic_id": result["created_clinic_id"], "clinic": result["clinic"],
                     "setup_url": result["setup_url"], "invitation_delivery": result["invitation_delivery"], "expires_in_seconds": _DAY},
            "meta": {"request_id": request.state.request_id}}


@admin_router.post("/{request_id}/reject")
def reject(request_id: UUID, payload: SignupReject, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write(db, request, session_token, csrf_token)
    try:
        reject_signup_request(db, session["user_id"], request_id, expected_version=payload.expected_version, reason=payload.reason)
    except SignupError as exc:
        db.rollback()
        raise _error(exc.code, exc.message, exc.http_status) from exc
    record_event(db, clinic_id=None, actor_user_id=session["user_id"], action="signup_request.reject",
                 entity_type="signup_request", entity_id=request_id, outcome="success",
                 request_id=UUID(request.state.request_id), metadata={"reason_length": len(payload.reason.strip())})
    db.commit()
    return {"data": {"status": "rejected"}, "meta": {"request_id": request.state.request_id}}


@admin_router.post("/{request_id}/resend-invitation", status_code=status.HTTP_201_CREATED)
def resend_invitation(request_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write(db, request, session_token, csrf_token)
    try:
        result = resend_owner_invitation(db, session["user_id"], request_id)
    except SignupError as exc:
        db.rollback()
        raise _error(exc.code, exc.message, exc.http_status) from exc
    record_event(db, clinic_id=None, actor_user_id=session["user_id"], action="signup_request.invitation_resend",
                 entity_type="signup_request", entity_id=request_id, outcome="success",
                 request_id=UUID(request.state.request_id), metadata={"invitation_delivery": result["invitation_delivery"]})
    db.commit()
    return {"data": {"status": "resent", "setup_url": result["setup_url"], "invitation_delivery": result["invitation_delivery"], "expires_in_seconds": _DAY},
            "meta": {"request_id": request.state.request_id}}
