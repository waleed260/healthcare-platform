from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, Query, Request, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import decode_cursor, encode_cursor
from app.db.session import get_db
from app.db.tenant import set_tenant_context
from app.modules.audit.service import record_event
from app.modules.authorization.service import ForbiddenError, require_permission
from app.modules.encounters.schemas import (
    EncounterAmendment,
    EncounterCreate,
    EncounterDischarge,
    EncounterStatusUpdate,
    EncounterUpdate,
)
from app.modules.blueprint_core.schemas import InvoiceFromEncounter
from app.modules.crm.routes import _patient_scope_sql, _require_patient
from app.modules.identity.routes import _error, _session_or_401, _validate_origin
from app.modules.identity.service import SessionError, verify_csrf

router = APIRouter(prefix="/api/v1/encounters", tags=["encounters"])

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"in_progress"},
    "in_progress": {"ready_for_discharge", "referred", "transferred"},
    "ready_for_discharge": {"discharged", "in_progress"},
    "discharged": {"finalized"},
}

JSONB_FIELDS = frozenset({
    "medications", "arrival_vitals", "discharge_vitals",
    "administered_treatments", "administered_procedures",
})

DATETIME_FIELDS = frozenset({"arrival_datetime"})

_ENCOUNTER_COLS = """
    id, clinic_id, patient_id, appointment_id, doctor_id, branch_id,
    encounter_type, status, chief_complaint, history_present_illness,
    examination_findings, diagnosis, investigations, treatment_plan,
    medications, procedures_performed, follow_up_instructions, follow_up_date,
    arrival_vitals, discharge_vitals, discharge_notes, internal_notes,
    created_by, finalized_at, finalized_by, created_at, updated_at, version,
    arrival_mode, arrival_datetime, attendant_name, attendant_phone,
    condition_on_arrival, known_allergies, allergy_status, medical_history,
    current_medications_text, symptom_duration,
    gcs_eye, gcs_verbal, gcs_motor, pain_score,
    investigation_results, clinical_assessment,
    administered_treatments, administered_procedures,
    treatment_response, adverse_reactions,
    discharge_condition, discharge_outcome, discharge_destination,
    discharge_reason, discharge_datetime, discharged_by,
    discharge_instructions, warning_signs, medicine_guidance,
    follow_up_clinician, follow_up_department, referral_instructions,
    amendment_history, token_number
"""

ALL_ENCOUNTER_COLUMNS = ", ".join(f"e.{c.strip()}" for c in _ENCOUNTER_COLS.split(","))
RETURNING_COLUMNS = _ENCOUNTER_COLS


def _authorized(db: Session, session_token: str | None, permission: str) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    try:
        require_permission(db, session["user_id"], session["clinic_id"], permission)
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission.", status.HTTP_403_FORBIDDEN) from exc
    return session


def _write_authorized(db: Session, request: Request, session_token: str | None, permission: str, csrf_token: str | None) -> dict:
    _validate_origin(request)
    session = _authorized(db, session_token, permission)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
    except SessionError as exc:
        raise _error("CSRF_INVALID", "The CSRF token is invalid.", status.HTTP_403_FORBIDDEN) from exc
    return session


def _serialize_jsonb(field: str, val):
    if val is None:
        return None
    if field in ("medications",):
        return json.dumps([m.model_dump() if hasattr(m, "model_dump") else m for m in val])
    if field in ("administered_treatments", "administered_procedures"):
        return json.dumps([item.model_dump() if hasattr(item, "model_dump") else item for item in val])
    if field in ("arrival_vitals", "discharge_vitals"):
        return json.dumps(val.model_dump() if hasattr(val, "model_dump") else val)
    return json.dumps(val)


def _inventory_qty_map(items: list | None) -> dict[str, int]:
    """Build {inventory_product_id: total_quantity} from treatments or medications."""
    m: dict[str, int] = {}
    for item in items or []:
        pid = item.get("inventory_product_id") if isinstance(item, dict) else getattr(item, "inventory_product_id", None)
        qty = (item.get("quantity") if isinstance(item, dict) else getattr(item, "quantity", None)) or 1
        if pid:
            m[pid] = m.get(pid, 0) + int(qty)
    return m


def _apply_inventory_deltas(db: Session, clinic_id, user_id, branch_id, old_row: dict, new_values: dict) -> None:
    """Deduct/restore inventory based on changes to administered_treatments and medications."""
    for field in ("administered_treatments", "medications"):
        if field not in new_values:
            continue
        old_map = _inventory_qty_map(old_row.get(field))
        new_map = _inventory_qty_map(new_values[field])
        for pid in set(old_map) | set(new_map):
            delta = old_map.get(pid, 0) - new_map.get(pid, 0)
            if delta == 0:
                continue
            stock = db.execute(text(
                "SELECT id, quantity FROM inventory_stock WHERE clinic_id = :clinic_id AND branch_id = :branch_id AND product_id = CAST(:pid AS uuid) FOR UPDATE"
            ), {"clinic_id": clinic_id, "branch_id": branch_id, "pid": pid}).mappings().one_or_none()
            on_hand = int(stock["quantity"]) if stock is not None else 0
            if on_hand + delta < 0:
                # Clamping to zero while the ledger recorded the full delta let a later
                # restore create stock from nothing; stock_adjust rejects too.
                raise _error("INSUFFICIENT_STOCK", f"Only {on_hand} unit(s) of this product are in stock at this branch; {-delta} needed. Receive stock or unlink the inventory product.", status.HTTP_409_CONFLICT, fields={"inventory_product_id": str(pid)})
            if stock is None:
                db.execute(text(
                    "INSERT INTO inventory_stock (clinic_id, branch_id, product_id, quantity) VALUES (:clinic_id, :branch_id, CAST(:pid AS uuid), :qty)"
                ), {"clinic_id": clinic_id, "branch_id": branch_id, "pid": pid, "qty": delta})
            else:
                new_qty = on_hand + delta
                db.execute(text(
                    "UPDATE inventory_stock SET quantity = :qty, version = version + 1, updated_at = now() WHERE clinic_id = :clinic_id AND id = :id"
                ), {"clinic_id": clinic_id, "id": stock["id"], "qty": new_qty})
            db.execute(text(
                "INSERT INTO inventory_adjustments (clinic_id, branch_id, product_id, delta, reason, adjusted_by_user_id) "
                "VALUES (:clinic_id, :branch_id, CAST(:pid AS uuid), :delta, :reason, :user_id)"
            ), {"clinic_id": clinic_id, "branch_id": branch_id, "pid": pid, "delta": delta,
                "reason": "Encounter treatment", "user_id": user_id})


# ── List ──────────────────────────────────────────────────────────────
@router.get("")
def encounter_list(
    patient_id: UUID | None = Query(default=None),
    doctor_id: UUID | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status", max_length=20),
    cursor: str | None = Query(default=None, max_length=512),
    limit: int = Query(default=50, ge=1, le=100),
    request: Request = None,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
) -> dict:
    session = _authorized(db, session_token, "clinical.read")
    cursor_values = decode_cursor(cursor, "encounters") if cursor else None
    rows = db.execute(text("""
        SELECT e.id, e.patient_id, p.full_name AS patient_name, e.appointment_id,
               e.doctor_id, d.public_name AS doctor_name, e.branch_id,
               e.encounter_type, e.status, e.chief_complaint,
               e.diagnosis, e.finalized_at, e.created_at, e.updated_at, e.version,
               e.token_number
        FROM encounter_forms e
        JOIN patients p ON p.clinic_id = e.clinic_id AND p.id = e.patient_id
        JOIN doctor_profiles d ON d.clinic_id = e.clinic_id AND d.id = e.doctor_id
        WHERE e.clinic_id = :clinic_id AND e.archived_at IS NULL
          {scope}
          AND (:patient_id IS NULL OR e.patient_id = :patient_id)
          AND (:doctor_id IS NULL OR e.doctor_id = :doctor_id)
          AND (:status IS NULL OR e.status = :status)
          AND (:after_created IS NULL OR (e.created_at, e.id) < (CAST(:after_created AS timestamptz), CAST(:after_id AS uuid)))
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT :page_size
    """.replace("{scope}", _patient_scope_sql("p"))), {
        "clinic_id": session["clinic_id"],
        "user_id": session["user_id"],
        "patient_id": patient_id,
        "doctor_id": doctor_id,
        "status": status_filter,
        "after_created": cursor_values.get("created_at") if cursor_values else None,
        "after_id": cursor_values.get("id") if cursor_values else None,
        "page_size": limit + 1,
    }).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor("encounters", {"created_at": rows[-1]["created_at"].isoformat(), "id": str(rows[-1]["id"])}) if has_next and rows else None
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


# ── Detail ────────────────────────────────────────────────────────────
@router.get("/{encounter_id}")
def encounter_detail(
    encounter_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
) -> dict:
    session = _authorized(db, session_token, "clinical.read")
    row = db.execute(text(f"""
        SELECT {ALL_ENCOUNTER_COLUMNS},
               p.full_name AS patient_name, p.patient_number AS mrn,
               p.date_of_birth AS patient_dob, p.allergies_summary AS patient_allergies,
               p.contraindications AS patient_contraindications,
               p.emergency_contact_name, p.emergency_contact_phone, p.emergency_contact_relation,
               d.public_name AS doctor_name, d.specialty AS doctor_specialty,
               d.user_id AS doctor_user_id,
               b.name AS branch_name,
               c.name AS clinic_name, c.logo_media_id AS clinic_logo_media_id,
               c.address_line AS clinic_address, c.phone AS clinic_phone, c.email AS clinic_email,
               du.display_name AS discharged_by_name,
               fu.display_name AS finalized_by_name
        FROM encounter_forms e
        JOIN patients p ON p.clinic_id = e.clinic_id AND p.id = e.patient_id
        JOIN doctor_profiles d ON d.clinic_id = e.clinic_id AND d.id = e.doctor_id
        JOIN clinics c ON c.id = e.clinic_id
        LEFT JOIN branches b ON b.clinic_id = e.clinic_id AND b.id = e.branch_id
        LEFT JOIN users du ON du.clinic_id = e.clinic_id AND du.id = e.discharged_by AND du.is_platform_admin = false
        LEFT JOIN users fu ON fu.clinic_id = e.clinic_id AND fu.id = e.finalized_by AND fu.is_platform_admin = false
        WHERE e.clinic_id = :clinic_id AND e.id = :encounter_id AND e.archived_at IS NULL
    """), {"clinic_id": session["clinic_id"], "encounter_id": encounter_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    _require_patient(db, session, row["patient_id"])
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# ── Create ────────────────────────────────────────────────────────────
@router.post("", status_code=status.HTTP_201_CREATED)
def encounter_create(
    payload: EncounterCreate,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> dict:
    session = _write_authorized(db, request, session_token, "clinical.manage", csrf_token)
    patient = db.execute(text("SELECT 1 FROM patients WHERE clinic_id = :clinic_id AND id = :patient_id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "patient_id": payload.patient_id}).scalar_one_or_none()
    if patient is None:
        raise _error("NOT_FOUND", "Patient not found.", status.HTTP_404_NOT_FOUND)
    doctor = db.execute(text("SELECT 1 FROM doctor_profiles WHERE clinic_id = :clinic_id AND id = :doctor_id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "doctor_id": payload.doctor_id}).scalar_one_or_none()
    if doctor is None:
        raise _error("NOT_FOUND", "Doctor not found.", status.HTTP_404_NOT_FOUND)
    appt_branch_id = None
    if payload.appointment_id:
        appt = db.execute(text("SELECT patient_id, doctor_id, status, branch_id FROM appointments WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL FOR UPDATE"), {"clinic_id": session["clinic_id"], "id": payload.appointment_id}).mappings().one_or_none()
        if appt is None:
            raise _error("NOT_FOUND", "Appointment not found.", status.HTTP_404_NOT_FOUND)
        if appt["patient_id"] != payload.patient_id:
            raise _error("INVALID_INPUT", "Patient does not match the appointment.", status.HTTP_400_BAD_REQUEST)
        existing_enc = db.execute(text("SELECT id FROM encounter_forms WHERE clinic_id = :clinic_id AND appointment_id = :appt_id AND archived_at IS NULL LIMIT 1"), {"clinic_id": session["clinic_id"], "appt_id": payload.appointment_id}).scalar_one_or_none()
        if existing_enc is not None:
            raise _error("DUPLICATE", "An encounter already exists for this appointment.", status.HTTP_409_CONFLICT)
        appt_branch_id = appt["branch_id"]
    # branch_id drives inventory deductions — fall back to appointment branch,
    # then the first active branch, so encounter stock movements never silently drop.
    resolved_branch_id = payload.branch_id or appt_branch_id
    if resolved_branch_id is None:
        resolved_branch_id = db.execute(text("SELECT id FROM branches WHERE clinic_id = :clinic_id AND status = 'active' AND archived_at IS NULL ORDER BY created_at LIMIT 1"), {"clinic_id": session["clinic_id"]}).scalar_one_or_none()
    try:
        row = db.execute(text("""
            INSERT INTO encounter_forms (clinic_id, patient_id, appointment_id, doctor_id, branch_id,
                                         encounter_type, chief_complaint, arrival_vitals, created_by,
                                         arrival_mode, arrival_datetime, attendant_name, attendant_phone,
                                         condition_on_arrival, token_number)
            VALUES (:clinic_id, :patient_id, :appointment_id, :doctor_id, :branch_id,
                    :encounter_type, :chief_complaint, CAST(:arrival_vitals AS jsonb), :created_by,
                    :arrival_mode, :arrival_datetime, :attendant_name, :attendant_phone,
                    :condition_on_arrival,
                    (SELECT COALESCE(MAX(ef.token_number), 0) + 1
                     FROM encounter_forms ef
                     WHERE ef.clinic_id = :clinic_id AND DATE(ef.created_at AT TIME ZONE 'UTC') = CURRENT_DATE))
            RETURNING id, patient_id, appointment_id, doctor_id, branch_id, encounter_type,
                      chief_complaint, arrival_vitals, status, version, created_at,
                      arrival_mode, arrival_datetime, attendant_name, attendant_phone, condition_on_arrival,
                      token_number
        """), {
            "clinic_id": session["clinic_id"],
            "patient_id": payload.patient_id,
            "appointment_id": payload.appointment_id,
            "doctor_id": payload.doctor_id,
            "branch_id": resolved_branch_id,
            "encounter_type": payload.encounter_type,
            "chief_complaint": payload.chief_complaint,
            "arrival_vitals": json.dumps(payload.arrival_vitals.model_dump()) if payload.arrival_vitals else None,
            "created_by": session["user_id"],
            "arrival_mode": payload.arrival_mode,
            "arrival_datetime": payload.arrival_datetime,
            "attendant_name": payload.attendant_name,
            "attendant_phone": payload.attendant_phone,
            "condition_on_arrival": payload.condition_on_arrival,
        }).mappings().one()
    except IntegrityError as exc:
        db.rollback()
        if "uq_encounter_forms_active_appointment" in str(exc.orig):
            raise _error("DUPLICATE", "An encounter already exists for this appointment.", status.HTTP_409_CONFLICT) from exc
        raise
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="encounter.create", entity_type="encounter_form", entity_id=row["id"], outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# ── Update ────────────────────────────────────────────────────────────
@router.patch("/{encounter_id}")
def encounter_update(
    encounter_id: UUID,
    payload: EncounterUpdate,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> dict:
    session = _write_authorized(db, request, session_token, "clinical.manage", csrf_token)
    inventory_fields = {"administered_treatments", "medications"}
    needs_inventory = bool(inventory_fields & set((payload.model_dump(exclude={"expected_version"}, exclude_unset=True)).keys()))
    select_extra = ", branch_id, administered_treatments, medications" if needs_inventory else ""
    current = db.execute(text(f"SELECT version, status{select_extra} FROM encounter_forms WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL FOR UPDATE"), {"clinic_id": session["clinic_id"], "id": encounter_id}).mappings().one_or_none()
    if current is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    if current["status"] in ("discharged", "finalized"):
        raise _error("FORBIDDEN", "A discharged or finalized encounter cannot be edited.", status.HTTP_403_FORBIDDEN)
    if current["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The encounter changed before this update.", status.HTTP_409_CONFLICT)
    values = payload.model_dump(exclude={"expected_version"}, exclude_unset=True)
    if not values:
        raise _error("INVALID_INPUT", "At least one field is required.", status.HTTP_400_BAD_REQUEST)
    updates = []
    params: dict = {"clinic_id": session["clinic_id"], "id": encounter_id}
    for field, val in values.items():
        if field in JSONB_FIELDS:
            updates.append(f"{field} = CAST(:{field} AS jsonb)")
            params[field] = _serialize_jsonb(field, val)
        elif field in DATETIME_FIELDS:
            updates.append(f"{field} = CAST(:{field} AS timestamptz)")
            params[field] = val.isoformat() if isinstance(val, datetime) else val
        else:
            updates.append(f"{field} = :{field}")
            params[field] = val
    row = db.execute(text(f"""
        UPDATE encounter_forms SET {', '.join(updates)}, version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING {RETURNING_COLUMNS}
    """), params).mappings().one()
    if needs_inventory:
        branch_id = current.get("branch_id") or db.execute(text("SELECT id FROM branches WHERE clinic_id = :clinic_id AND status = 'active' AND archived_at IS NULL ORDER BY created_at LIMIT 1"), {"clinic_id": session["clinic_id"]}).scalar_one_or_none()
        if branch_id:
            _apply_inventory_deltas(db, session["clinic_id"], session["user_id"], branch_id, current, values)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="encounter.update", entity_type="encounter_form", entity_id=encounter_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"fields": sorted(values.keys())})
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# ── Status transition ─────────────────────────────────────────────────
@router.post("/{encounter_id}/status")
def encounter_status_update(
    encounter_id: UUID,
    payload: EncounterStatusUpdate,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> dict:
    session = _write_authorized(db, request, session_token, "clinical.manage", csrf_token)
    current = db.execute(text("SELECT version, status FROM encounter_forms WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL FOR UPDATE"), {"clinic_id": session["clinic_id"], "id": encounter_id}).mappings().one_or_none()
    if current is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    if current["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The encounter changed before this update.", status.HTTP_409_CONFLICT)
    allowed = ALLOWED_TRANSITIONS.get(current["status"], set())
    if payload.status not in allowed:
        raise _error("INVALID_TRANSITION", f"Cannot transition from '{current['status']}' to '{payload.status}'.", status.HTTP_400_BAD_REQUEST)
    extras = ""
    if payload.status == "finalized" and current["status"] != "finalized":
        extras = ", finalized_at = now(), finalized_by = :actor"
    row = db.execute(text(f"""
        UPDATE encounter_forms SET status = :status{extras}, version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING id, status, finalized_at, finalized_by, version, updated_at
    """), {"clinic_id": session["clinic_id"], "id": encounter_id, "status": payload.status, "actor": session["user_id"]}).mappings().one()
    if current["status"] == "draft" and payload.status == "in_progress":
        appt = db.execute(text("""
            SELECT a.id, a.status FROM encounter_forms e
            JOIN appointments a ON a.clinic_id = e.clinic_id AND a.id = e.appointment_id
            WHERE e.clinic_id = :clinic_id AND e.id = :id AND a.archived_at IS NULL
        """), {"clinic_id": session["clinic_id"], "id": encounter_id}).mappings().one_or_none()
        if appt and appt["status"] == "waiting":
            db.execute(text("UPDATE queue_entries SET status = 'in_consultation', started_at = COALESCE(started_at, now()), version = version + 1, updated_at = now() WHERE clinic_id = :clinic_id AND appointment_id = :appt_id AND status = 'waiting'"), {"clinic_id": session["clinic_id"], "appt_id": appt["id"]})
            db.execute(text("UPDATE appointments SET status = 'in_consultation', status_changed_at = now(), version = version + 1, updated_at = now() WHERE clinic_id = :clinic_id AND id = :appt_id AND status = 'waiting'"), {"clinic_id": session["clinic_id"], "appt_id": appt["id"]})
            db.execute(text("INSERT INTO appointment_history (clinic_id, appointment_id, from_status, to_status, actor_user_id) VALUES (:clinic_id, :appt_id, 'waiting', 'in_consultation', :actor)"), {"clinic_id": session["clinic_id"], "appt_id": appt["id"], "actor": session["user_id"]})
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="encounter.status", entity_type="encounter_form", entity_id=encounter_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"from": current["status"], "to": payload.status})
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}




# ── Discharge ─────────────────────────────────────────────────────────
@router.post("/{encounter_id}/discharge")
def encounter_discharge(
    encounter_id: UUID,
    payload: EncounterDischarge,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> dict:
    session = _write_authorized(db, request, session_token, "clinical.manage", csrf_token)
    current = db.execute(text("SELECT version, status FROM encounter_forms WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL FOR UPDATE"), {"clinic_id": session["clinic_id"], "id": encounter_id}).mappings().one_or_none()
    if current is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    if current["status"] != "ready_for_discharge":
        raise _error("INVALID_TRANSITION", "Encounter must be in 'ready_for_discharge' status to discharge.", status.HTTP_400_BAD_REQUEST)
    if current["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The encounter changed before this update.", status.HTTP_409_CONFLICT)
    discharge_vitals_json = json.dumps(payload.discharge_vitals.model_dump()) if payload.discharge_vitals else None
    row = db.execute(text(f"""
        UPDATE encounter_forms SET
            status = 'discharged',
            discharge_condition = :discharge_condition,
            discharge_outcome = :discharge_outcome,
            discharge_destination = :discharge_destination,
            discharge_reason = :discharge_reason,
            discharge_notes = :discharge_notes,
            discharge_instructions = :discharge_instructions,
            warning_signs = :warning_signs,
            medicine_guidance = :medicine_guidance,
            follow_up_date = :follow_up_date,
            follow_up_instructions = :follow_up_instructions,
            follow_up_clinician = :follow_up_clinician,
            follow_up_department = :follow_up_department,
            referral_instructions = :referral_instructions,
            discharge_vitals = CAST(:discharge_vitals AS jsonb),
            discharge_datetime = now(),
            discharged_by = :actor,
            version = version + 1,
            updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING {RETURNING_COLUMNS}
    """), {
        "clinic_id": session["clinic_id"],
        "id": encounter_id,
        "actor": session["user_id"],
        "discharge_condition": payload.discharge_condition,
        "discharge_outcome": payload.discharge_outcome,
        "discharge_destination": payload.discharge_destination,
        "discharge_reason": payload.discharge_reason,
        "discharge_notes": payload.discharge_notes,
        "discharge_instructions": payload.discharge_instructions,
        "warning_signs": payload.warning_signs,
        "medicine_guidance": payload.medicine_guidance,
        "follow_up_date": payload.follow_up_date,
        "follow_up_instructions": payload.follow_up_instructions,
        "follow_up_clinician": payload.follow_up_clinician,
        "follow_up_department": payload.follow_up_department,
        "referral_instructions": payload.referral_instructions,
        "discharge_vitals": discharge_vitals_json,
    }).mappings().one()
    if row["appointment_id"]:
        db.execute(text("""
            UPDATE queue_entries SET status = 'completed', completed_at = now(), version = version + 1, updated_at = now()
            WHERE clinic_id = :clinic_id AND appointment_id = :appt_id AND status IN ('waiting', 'in_consultation')
        """), {"clinic_id": session["clinic_id"], "appt_id": row["appointment_id"]})
        appt_completed = db.execute(text("""
            UPDATE appointments SET status = 'completed', blocks_time = false, status_changed_at = now(), version = version + 1, updated_at = now()
            WHERE clinic_id = :clinic_id AND id = :appt_id AND status = 'in_consultation'
            RETURNING id
        """), {"clinic_id": session["clinic_id"], "appt_id": row["appointment_id"]}).scalar_one_or_none()
        if appt_completed is not None:
            db.execute(text("""
                INSERT INTO appointment_history (clinic_id, appointment_id, from_status, to_status, actor_user_id)
                VALUES (:clinic_id, :appt_id, 'in_consultation', 'completed', :actor)
            """), {"clinic_id": session["clinic_id"], "appt_id": row["appointment_id"], "actor": session["user_id"]})
    if payload.follow_up_date:
        reason = (payload.follow_up_instructions or "Discharge follow-up").strip()[:500] or "Discharge follow-up"
        tz = db.execute(text("""
            SELECT COALESCE(b.timezone, c.timezone, 'UTC') AS tz
            FROM clinics c LEFT JOIN branches b
              ON b.clinic_id = c.id AND b.id = CAST(:branch_id AS uuid)
            WHERE c.id = :clinic_id
        """), {"clinic_id": session["clinic_id"], "branch_id": str(row["branch_id"]) if row["branch_id"] else None}).scalar_one()
        db.execute(text("""
            INSERT INTO follow_up_tasks (clinic_id, patient_id, appointment_id, reason, due_at, priority, status)
            SELECT :clinic_id, :patient_id, :appointment_id, :reason,
                   ((CAST(:follow_up_date AS date) + time '09:00') AT TIME ZONE :tz), 'normal', 'due'
            WHERE NOT EXISTS (
                SELECT 1 FROM follow_up_tasks
                WHERE clinic_id = :clinic_id AND patient_id = :patient_id
                  AND reason = :reason AND status IN ('due', 'contacted', 'booked')
                  AND due_at = ((CAST(:follow_up_date AS date) + time '09:00') AT TIME ZONE :tz)
                  AND (appointment_id IS NOT DISTINCT FROM CAST(:appointment_id AS uuid))
            )
        """), {
            "clinic_id": session["clinic_id"],
            "patient_id": row["patient_id"],
            "appointment_id": str(row["appointment_id"]) if row["appointment_id"] else None,
            "reason": reason,
            "follow_up_date": payload.follow_up_date,
            "tz": tz,
        })
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="encounter.discharge", entity_type="encounter_form", entity_id=encounter_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"outcome": payload.discharge_outcome, "follow_up_date": payload.follow_up_date.isoformat() if payload.follow_up_date else None})
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# ── Amend ─────────────────────────────────────────────────────────────
@router.post("/{encounter_id}/amend")
def encounter_amend(
    encounter_id: UUID,
    payload: EncounterAmendment,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> dict:
    session = _write_authorized(db, request, session_token, "clinical.manage", csrf_token)
    current = db.execute(text("SELECT version, status, amendment_history FROM encounter_forms WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL FOR UPDATE"), {"clinic_id": session["clinic_id"], "id": encounter_id}).mappings().one_or_none()
    if current is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    if current["status"] not in ("discharged", "finalized"):
        raise _error("FORBIDDEN", "Only discharged or finalized encounters can be amended.", status.HTTP_403_FORBIDDEN)
    if current["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The encounter changed before this update.", status.HTTP_409_CONFLICT)
    safe_fields = {
        "chief_complaint", "history_present_illness", "examination_findings",
        "diagnosis", "investigations", "treatment_plan", "procedures_performed",
        "follow_up_instructions", "discharge_notes", "discharge_instructions",
        "clinical_assessment", "investigation_results", "treatment_response",
    }
    if payload.field not in safe_fields:
        raise _error("INVALID_INPUT", f"Field '{payload.field}' cannot be amended.", status.HTTP_400_BAD_REQUEST)
    history = current["amendment_history"] or []
    entry = {
        "field": payload.field,
        "old_value": payload.old_value,
        "new_value": payload.new_value,
        "reason": payload.reason,
        "amended_by": str(session["user_id"]),
        "amended_at": datetime.now(timezone.utc).isoformat(),
    }
    history.append(entry)
    row = db.execute(text(f"""
        UPDATE encounter_forms
        SET {payload.field} = :new_value,
            amendment_history = CAST(:amendment_history AS jsonb),
            version = version + 1,
            updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING id, status, amendment_history, version, updated_at
    """), {
        "clinic_id": session["clinic_id"],
        "id": encounter_id,
        "new_value": payload.new_value,
        "amendment_history": json.dumps(history),
    }).mappings().one()
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="encounter.amend", entity_type="encounter_form", entity_id=encounter_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"field": payload.field, "reason": payload.reason})
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# ── Print data ────────────────────────────────────────────────────────
@router.get("/{encounter_id}/print")
def encounter_print(
    encounter_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
) -> dict:
    session = _authorized(db, session_token, "clinical.read")
    row = db.execute(text(f"""
        SELECT {ALL_ENCOUNTER_COLUMNS},
               p.full_name AS patient_name, p.patient_number AS mrn,
               p.date_of_birth AS patient_dob, p.allergies_summary AS patient_allergies,
               p.contraindications AS patient_contraindications,
               p.emergency_contact_name, p.emergency_contact_phone, p.emergency_contact_relation,
               d.public_name AS doctor_name, d.specialty AS doctor_specialty,
               b.name AS branch_name,
               c.name AS clinic_name, c.logo_media_id AS clinic_logo_media_id,
               c.address_line AS clinic_address, c.phone AS clinic_phone, c.email AS clinic_email
        FROM encounter_forms e
        JOIN patients p ON p.clinic_id = e.clinic_id AND p.id = e.patient_id
        JOIN doctor_profiles d ON d.clinic_id = e.clinic_id AND d.id = e.doctor_id
        LEFT JOIN branches b ON b.clinic_id = e.clinic_id AND b.id = e.branch_id
        JOIN clinics c ON c.id = e.clinic_id
        WHERE e.clinic_id = :clinic_id AND e.id = :encounter_id AND e.archived_at IS NULL
    """), {"clinic_id": session["clinic_id"], "encounter_id": encounter_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    _require_patient(db, session, row["patient_id"])
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# ── Prescriptions linked to this encounter ────────────────────────────
@router.get("/{encounter_id}/prescriptions")
def encounter_prescriptions(
    encounter_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
) -> dict:
    session = _authorized(db, session_token, "clinical.read")
    enc = db.execute(text("SELECT patient_id FROM encounter_forms WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "id": encounter_id}).scalar_one_or_none()
    if enc is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    _require_patient(db, session, enc)
    rows = db.execute(text("""
        SELECT id, patient_id, encounter_id, prescribed_by_user_id, medication_name,
               dosage, frequency, duration, instructions, status, version, prescribed_at, updated_at
        FROM prescriptions
        WHERE clinic_id = :clinic_id AND encounter_id = :encounter_id
        ORDER BY prescribed_at DESC, id DESC
    """), {"clinic_id": session["clinic_id"], "encounter_id": encounter_id}).mappings().all()
    db.commit()
    return {"data": [dict(r) for r in rows], "meta": {"request_id": request.state.request_id}}


# ── Lookup by appointment ─────────────────────────────────────────────
@router.get("/by-appointment/{appointment_id}")
def encounter_by_appointment(
    appointment_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
) -> dict:
    session = _authorized(db, session_token, "clinical.read")
    row = db.execute(text("""
        SELECT e.id, e.status, e.encounter_type, e.created_at
        FROM encounter_forms e
        WHERE e.clinic_id = :clinic_id AND e.appointment_id = :appointment_id AND e.archived_at IS NULL
        ORDER BY e.created_at DESC LIMIT 1
    """), {"clinic_id": session["clinic_id"], "appointment_id": appointment_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "No encounter found for this appointment.", status.HTTP_404_NOT_FOUND)
    _require_patient(db, session, row["patient_id"])
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# ── Invoice status for encounter ─────────────────────────────────────
@router.get("/{encounter_id}/invoice")
def encounter_invoice(
    encounter_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
) -> dict:
    session = _authorized(db, session_token, "clinical.read")
    enc = db.execute(text("SELECT 1 FROM encounter_forms WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "id": encounter_id}).scalar_one_or_none()
    if enc is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    invoice = db.execute(text("""
        SELECT id, invoice_number, status, total_minor, currency,
               COALESCE((SELECT sum(pa.amount_minor) FROM payment_allocations pa WHERE pa.clinic_id = i.clinic_id AND pa.invoice_id = i.id), 0) AS paid_minor
        FROM invoices i
        WHERE i.clinic_id = :clinic_id AND i.encounter_id = :eid AND i.status <> 'void'
        ORDER BY i.issued_at DESC LIMIT 1
    """), {"clinic_id": session["clinic_id"], "eid": encounter_id}).mappings().one_or_none()
    db.commit()
    return {"data": dict(invoice) if invoice else None, "meta": {"request_id": request.state.request_id}}


# ── Generate invoice ──────────────────────────────────────────────────
@router.post("/{encounter_id}/generate-invoice", status_code=status.HTTP_201_CREATED)
def encounter_generate_invoice(
    encounter_id: UUID,
    request: Request,
    payload: InvoiceFromEncounter | None = None,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> dict:
    session = _write_authorized(db, request, session_token, "clinical.read", csrf_token)
    from app.modules.authorization.service import ForbiddenError as _FE
    try:
        require_permission(db, session["user_id"], session["clinic_id"], "billing.manage")
    except _FE as exc:
        raise _error("FORBIDDEN", "You do not have billing permission.", status.HTTP_403_FORBIDDEN) from exc

    enc = db.execute(text("""
        SELECT id, patient_id, doctor_id, status, administered_treatments, administered_procedures
        FROM encounter_forms
        WHERE clinic_id = :clinic_id AND id = :encounter_id AND archived_at IS NULL
        FOR UPDATE
    """), {"clinic_id": session["clinic_id"], "encounter_id": encounter_id}).mappings().one_or_none()
    if enc is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    if enc["status"] not in ("discharged", "finalized"):
        raise _error("INVALID_TRANSITION", "Only discharged or finalized encounters can generate an invoice.", status.HTTP_400_BAD_REQUEST)

    existing = db.execute(text("SELECT id, invoice_number, status FROM invoices WHERE clinic_id = :clinic_id AND encounter_id = :eid AND status <> 'void'"), {"clinic_id": session["clinic_id"], "eid": encounter_id}).mappings().one_or_none()
    if existing is not None:
        raise _error("DUPLICATE", f"Invoice {existing['invoice_number']} already exists for this encounter.", status.HTTP_409_CONFLICT)

    lines = []
    treatments = enc["administered_treatments"] or []
    for t in treatments:
        price = t.get("unit_price_minor") or 0
        if price <= 0:
            continue
        qty = t.get("quantity") or 1
        lines.append({"description": t.get("name", "Treatment"), "quantity": int(qty), "unit_price_minor": int(price), "service_id": t.get("service_id"), "provider_id": str(enc["doctor_id"])})

    procedures = enc["administered_procedures"] or []
    for p in procedures:
        price = p.get("unit_price_minor") or 0
        if price <= 0:
            continue
        lines.append({"description": p.get("name", "Procedure"), "quantity": 1, "unit_price_minor": int(price), "service_id": p.get("service_id"), "provider_id": str(enc["doctor_id"])})

    if not lines:
        raise _error("INVALID_INPUT", "No billable items found on this encounter. Add treatments or procedures with prices first.", status.HTTP_400_BAD_REQUEST)

    currency = payload.currency if payload else None
    for t in treatments:
        if currency:
            break
        if t.get("currency"):
            currency = t["currency"]
    currency = currency or db.execute(text("SELECT default_currency FROM clinics WHERE id = :clinic_id"), {"clinic_id": session["clinic_id"]}).scalar_one_or_none() or "PKR"

    subtotal = sum(l["quantity"] * l["unit_price_minor"] for l in lines)
    discount = payload.discount_minor if payload else 0
    if discount > subtotal:
        raise _error("INVALID_INPUT", "Discount cannot exceed the invoice subtotal.", status.HTTP_400_BAD_REQUEST)
    total = subtotal - discount

    from datetime import datetime as _dt, timezone as _tz
    sequence_year = _dt.now(_tz.utc).year
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:sequence_key AS text), 0))"), {"sequence_key": f"invoice-sequence:{session['clinic_id']}:{sequence_year}"})
    sequence = db.execute(text("""
        INSERT INTO invoice_number_sequences (clinic_id, sequence_year, next_value)
        VALUES (:clinic_id, :sequence_year, 2)
        ON CONFLICT (clinic_id, sequence_year) DO UPDATE SET next_value = invoice_number_sequences.next_value + 1
        RETURNING next_value - 1 AS sequence_value
    """), {"clinic_id": session["clinic_id"], "sequence_year": sequence_year}).scalar_one()
    invoice_number = f"CLINIC-{sequence_year}-{sequence:06d}"  # uq_invoices_active_encounter backstops the check above

    invoice = db.execute(text("""
        INSERT INTO invoices (clinic_id, patient_id, encounter_id, invoice_number, currency, subtotal_minor, discount_minor, tax_minor, total_minor, notes, created_by_user_id)
        VALUES (:clinic_id, :patient_id, :encounter_id, :invoice_number, :currency, :subtotal, :discount, 0, :total, :notes, :user_id)
        RETURNING id, patient_id, encounter_id, invoice_number, currency, subtotal_minor, discount_minor, tax_minor, total_minor, status, issued_at, version
    """), {"clinic_id": session["clinic_id"], "patient_id": enc["patient_id"], "encounter_id": encounter_id, "invoice_number": invoice_number, "currency": currency, "subtotal": subtotal, "discount": discount, "total": total, "notes": (payload.notes if payload and payload.notes else "Generated from encounter"), "user_id": session["user_id"]}).mappings().one()

    for line in lines:
        svc_id = line["service_id"]
        if svc_id:
            try:
                svc_id = str(svc_id)
            except Exception:
                svc_id = None
        db.execute(text("""
            INSERT INTO invoice_lines (clinic_id, invoice_id, service_id, provider_id, description, quantity, unit_price_minor, tax_minor, line_total_minor)
            VALUES (:clinic_id, :invoice_id, CAST(:service_id AS uuid), CAST(:provider_id AS uuid), :description, :quantity, :unit_price, 0, :line_total)
        """), {"clinic_id": session["clinic_id"], "invoice_id": invoice["id"], "service_id": svc_id, "provider_id": line["provider_id"], "description": line["description"], "quantity": line["quantity"], "unit_price": line["unit_price_minor"], "line_total": line["quantity"] * line["unit_price_minor"]})

    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="invoice.generate_from_encounter", entity_type="invoice", entity_id=invoice["id"], outcome="success", request_id=UUID(request.state.request_id), metadata={"encounter_id": str(encounter_id), "total_minor": total, "line_count": len(lines)})
    db.commit()
    return {"data": dict(invoice), "meta": {"request_id": request.state.request_id}}


# ── Archive ───────────────────────────────────────────────────────────
@router.delete("/{encounter_id}")
def encounter_archive(
    encounter_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(default=None, alias="healthcare_session"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> dict:
    session = _write_authorized(db, request, session_token, "clinical.manage", csrf_token)
    current = db.execute(text("SELECT status FROM encounter_forms WHERE clinic_id = :clinic_id AND id = :id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "id": encounter_id}).mappings().one_or_none()
    if current is None:
        raise _error("NOT_FOUND", "Encounter not found.", status.HTTP_404_NOT_FOUND)
    if current["status"] == "finalized":
        raise _error("FORBIDDEN", "A finalized encounter cannot be deleted.", status.HTTP_403_FORBIDDEN)
    db.execute(text("UPDATE encounter_forms SET archived_at = now() WHERE clinic_id = :clinic_id AND id = :id"), {"clinic_id": session["clinic_id"], "id": encounter_id})
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="encounter.archive", entity_type="encounter_form", entity_id=encounter_id, outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": {"id": str(encounter_id)}, "meta": {"request_id": request.state.request_id}}
