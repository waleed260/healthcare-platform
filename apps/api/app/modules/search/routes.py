from __future__ import annotations

from fastapi import APIRouter, Cookie, Depends, Query, Request, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.db.tenant import set_tenant_context
from app.modules.authorization.service import has_permission
from app.modules.blueprint_core.routes import _LEAD_SCOPE_SQL
from app.modules.crm.routes import _like_contains, _patient_scope_sql
from app.modules.identity.routes import _error, _session_or_401

router = APIRouter(prefix="/api/v1/search", tags=["search"])


@router.get("")
def global_search(
    request: Request,
    q: str = Query(min_length=2, max_length=100),
    limit: int = Query(default=5, ge=1, le=10),
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
) -> dict:
    """Find patients, leads, invoices, and appointments by name or number.

    Each section is returned only when the caller has its read permission, and the
    query reuses the same branch/specialty scope clauses as the list endpoints.
    """
    session = _session_or_401(db, session_token)
    clinic_id = session["clinic_id"]
    if clinic_id is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, clinic_id, session["user_id"])
    term = q.strip()
    if len(term) < 2:
        raise _error("INVALID_INPUT", "Enter at least two characters.", status.HTTP_400_BAD_REQUEST)
    pattern = _like_contains(term)
    params: dict[str, object] = {
        "clinic_id": clinic_id,
        "user_id": session["user_id"],
        "pattern": pattern,
        "limit": limit,
    }
    results: dict[str, list[dict]] = {"patients": [], "leads": [], "invoices": [], "appointments": []}

    if has_permission(db, session["user_id"], clinic_id, "patient.read"):
        rows = db.execute(text(f"""
            SELECT p.id, p.full_name, p.patient_number, p.normalized_phone AS phone
            FROM patients p
            WHERE p.clinic_id = :clinic_id AND p.archived_at IS NULL
              AND (p.full_name ILIKE :pattern ESCAPE '\\'
                   OR p.patient_number ILIKE :pattern ESCAPE '\\'
                   OR p.normalized_phone ILIKE :pattern ESCAPE '\\')
              {_patient_scope_sql("p")}
            ORDER BY p.full_name, p.id
            LIMIT :limit
        """), params).mappings().all()
        results["patients"] = [dict(row) for row in rows]

    if has_permission(db, session["user_id"], clinic_id, "lead.read"):
        rows = db.execute(text(f"""
            SELECT l.id, l.full_name, l.status, l.normalized_phone AS phone
            FROM leads l
            WHERE l.clinic_id = :clinic_id AND l.archived_at IS NULL
              AND (l.full_name ILIKE :pattern ESCAPE '\\'
                   OR l.normalized_phone ILIKE :pattern ESCAPE '\\'
                   OR l.normalized_email ILIKE :pattern ESCAPE '\\')
              AND {_LEAD_SCOPE_SQL}
            ORDER BY l.created_at DESC, l.id DESC
            LIMIT :limit
        """), params).mappings().all()
        results["leads"] = [dict(row) for row in rows]

    if has_permission(db, session["user_id"], clinic_id, "billing.read"):
        rows = db.execute(text("""
            SELECT i.id, i.invoice_number, i.status, i.currency, i.total_minor, p.full_name AS patient_name
            FROM invoices i
            JOIN patients p ON p.clinic_id = i.clinic_id AND p.id = i.patient_id
            WHERE i.clinic_id = :clinic_id
              AND (i.invoice_number ILIKE :pattern ESCAPE '\\' OR p.full_name ILIKE :pattern ESCAPE '\\')
            ORDER BY i.issued_at DESC, i.id DESC
            LIMIT :limit
        """), params).mappings().all()
        results["invoices"] = [dict(row) for row in rows]

    if has_permission(db, session["user_id"], clinic_id, "appointment.read"):
        rows = db.execute(text("""
            SELECT a.id, a.reference, a.starts_at, a.status, p.full_name AS patient_name
            FROM appointments a
            LEFT JOIN patients p ON p.clinic_id = a.clinic_id AND p.id = a.patient_id
            WHERE a.clinic_id = :clinic_id AND a.archived_at IS NULL
              AND (a.reference ILIKE :pattern ESCAPE '\\' OR p.full_name ILIKE :pattern ESCAPE '\\')
              AND (
                NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
                OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id)
              )
            ORDER BY a.starts_at DESC, a.id DESC
            LIMIT :limit
        """), params).mappings().all()
        results["appointments"] = [dict(row) for row in rows]

    db.commit()
    return {"data": results, "meta": {"request_id": request.state.request_id, "query": term}}
