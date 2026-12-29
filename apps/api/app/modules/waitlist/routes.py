from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Cookie, Header, Query, Request, status
from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.db.tenant import set_tenant_context
from app.modules.identity.routes import _error, _session_or_401, _validate_origin
from app.modules.identity.service import SessionError, verify_csrf
from app.modules.authorization.service import ForbiddenError, require_permission
from app.modules.waitlist.schemas import WaitlistCreate, WaitlistUpdate

router = APIRouter(prefix="/api/v1/waitlist", tags=["waitlist"])


def _staff_authorized(db: Session, session_token: str | None, permission: str, branch_id: UUID | None = None) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    try:
        require_permission(db, session["user_id"], session["clinic_id"], permission, branch_id=branch_id)
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission for this waitlist command.", status.HTTP_403_FORBIDDEN) from exc
    return session


def _csrf(request: Request, session: dict, csrf_token: str | None) -> None:
    _validate_origin(request)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
    except SessionError as exc:
        raise _error("CSRF_INVALID", "The CSRF token is invalid.", status.HTTP_403_FORBIDDEN) from exc


def offer_freed_slot(db: Session, clinic_id: UUID, branch_id: UUID, service_id: UUID, doctor_id: UUID | None, freed_starts_at: datetime) -> int:
    """Mark matching waiting entries as offered for the freed slot. Returns count updated."""
    rows = db.execute(text("""
        UPDATE waitlist_entries
        SET status = 'offered', offered_starts_at = :freed, version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND branch_id = :branch_id AND service_id = :service_id
          AND status = 'waiting' AND archived_at IS NULL
          AND (doctor_id IS NULL OR doctor_id = :doctor_id)
          AND (preferred_date IS NULL OR preferred_date = CAST(:freed AS date))
        RETURNING id
    """), {"clinic_id": clinic_id, "branch_id": branch_id, "service_id": service_id,
           "doctor_id": doctor_id, "freed": freed_starts_at}).fetchall()
    return len(rows)


@router.get("")
def waitlist_list(request: Request, branch_id: UUID | None = Query(default=None), service_id: UUID | None = Query(default=None), doctor_id: UUID | None = Query(default=None), status_filter: str | None = Query(default=None, alias="status", max_length=40), cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _staff_authorized(db, session_token, "appointment.read", branch_id=branch_id)
    rows = db.execute(text("""
        SELECT id, clinic_id, patient_id, patient_name, service_id, doctor_id, branch_id,
               preferred_date, preferred_time, status, offered_starts_at, offered_appointment_id,
               notes, version, created_at, updated_at
        FROM waitlist_entries
        WHERE clinic_id = :clinic_id AND archived_at IS NULL
          AND (:branch_id IS NULL OR branch_id = :branch_id)
          AND (:service_id IS NULL OR service_id = :service_id)
          AND (:doctor_id IS NULL OR doctor_id = :doctor_id)
          AND (:status IS NULL OR status = :status)
        ORDER BY created_at DESC, id DESC
        LIMIT :limit
    """), {"clinic_id": session["clinic_id"], "branch_id": branch_id, "service_id": service_id,
           "doctor_id": doctor_id, "status": status_filter, "limit": limit + 1}).mappings().all()
    rows = rows[:limit]
    db.commit()
    return {"data": [dict(r) for r in rows], "meta": {"request_id": request.state.request_id, "next_cursor": None, "limit": limit}}


@router.post("", status_code=status.HTTP_201_CREATED)
def waitlist_create(payload: WaitlistCreate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _staff_authorized(db, session_token, "appointment.manage", branch_id=payload.branch_id)
    _csrf(request, session, csrf_token)
    if payload.patient_id is None and not payload.patient_name:
        raise _error("INVALID_INPUT", "patient_id or patient_name is required.", status.HTTP_400_BAD_REQUEST)
    row = db.execute(text("""
        INSERT INTO waitlist_entries (clinic_id, patient_id, patient_name, service_id, doctor_id, branch_id, preferred_date, preferred_time, notes)
        VALUES (:clinic_id, :patient_id, :patient_name, :service_id, :doctor_id, :branch_id, :preferred_date, :preferred_time, :notes)
        RETURNING id, clinic_id, patient_id, patient_name, service_id, doctor_id, branch_id,
                  preferred_date, preferred_time, status, offered_starts_at, offered_appointment_id,
                  notes, version, created_at, updated_at
    """), {"clinic_id": session["clinic_id"], "patient_id": payload.patient_id, "patient_name": payload.patient_name,
           "service_id": payload.service_id, "doctor_id": payload.doctor_id, "branch_id": payload.branch_id,
           "preferred_date": payload.preferred_date, "preferred_time": payload.preferred_time, "notes": payload.notes}).mappings().one()
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.patch("/{entry_id}")
def waitlist_update(entry_id: UUID, payload: WaitlistUpdate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    entry_branch = db.execute(text("SELECT branch_id FROM waitlist_entries WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "id": entry_id}).scalar_one_or_none()
    if entry_branch is None:
        raise _error("NOT_FOUND", "Waitlist entry not found.", status.HTTP_404_NOT_FOUND)
    try:
        require_permission(db, session["user_id"], session["clinic_id"], "appointment.manage", branch_id=entry_branch)
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission for this waitlist command.", status.HTTP_403_FORBIDDEN) from exc
    _csrf(request, session, csrf_token)
    sets = []
    params = {"clinic_id": session["clinic_id"], "id": entry_id}
    if payload.status is not None:
        sets.append("status = :status")
        params["status"] = payload.status
    if payload.offered_starts_at is not None:
        sets.append("offered_starts_at = :offered_starts_at")
        params["offered_starts_at"] = payload.offered_starts_at
    if payload.notes is not None:
        sets.append("notes = :notes")
        params["notes"] = payload.notes
    if not sets:
        raise _error("INVALID_INPUT", "No fields to update.", status.HTTP_400_BAD_REQUEST)
    sets.append("version = version + 1")
    sets.append("updated_at = now()")
    row = db.execute(text(f"""
        UPDATE waitlist_entries SET {", ".join(sets)}
        WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL
        RETURNING id, clinic_id, patient_id, patient_name, service_id, doctor_id, branch_id,
                  preferred_date, preferred_time, status, offered_starts_at, offered_appointment_id,
                  notes, version, created_at, updated_at
    """), params).mappings().one_or_none()
    if row is None:
        db.rollback()
        raise _error("NOT_FOUND", "Waitlist entry not found.", status.HTTP_404_NOT_FOUND)
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def waitlist_delete(entry_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> None:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    entry_branch = db.execute(text("SELECT branch_id FROM waitlist_entries WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "id": entry_id}).scalar_one_or_none()
    if entry_branch is None:
        raise _error("NOT_FOUND", "Waitlist entry not found.", status.HTTP_404_NOT_FOUND)
    try:
        require_permission(db, session["user_id"], session["clinic_id"], "appointment.manage", branch_id=entry_branch)
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission for this waitlist command.", status.HTTP_403_FORBIDDEN) from exc
    _csrf(request, session, csrf_token)
    changed = db.execute(text("""
        UPDATE waitlist_entries SET status = 'cancelled', archived_at = now(), version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL
        RETURNING id
    """), {"clinic_id": session["clinic_id"], "id": entry_id}).scalar_one_or_none()
    if changed is None:
        db.rollback()
        raise _error("NOT_FOUND", "Waitlist entry not found.", status.HTTP_404_NOT_FOUND)
    db.commit()
    return None
