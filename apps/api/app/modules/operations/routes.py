from datetime import datetime

from fastapi import APIRouter, Cookie, Depends, Header, Query, Request, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.db.tenant import set_tenant_context
from app.modules.appointments.state import validate_transition
from app.modules.authorization.service import ForbiddenError, require_permission
from app.modules.identity.routes import _error, _session_or_401, _validate_origin
from app.modules.identity.service import SessionError, verify_csrf
from app.modules.operations.schemas import DailyStat, ChannelStat, FunnelStep, TopService, FollowUpAssign, FollowUpComplete, FollowUpCreate, FollowUpUpdate, NotificationRead, PushSubscriptionCreate, QueueCheckIn, QueueCommand, QueueReorder
from app.modules.operations.push import vapid_public_key
from app.core.config import get_settings
from app.core.security import decode_cursor, encode_cursor, encrypt_field
from app.modules.audit.service import record_event
import json
from uuid import UUID

router = APIRouter(prefix="/api/v1/operations", tags=["operations"])


def _authorized(db: Session, session_token: str | None, permission: str, branch_id=None) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    try:
        require_permission(db, session["user_id"], session["clinic_id"], permission, branch_id=branch_id)
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission for this operation.", status.HTTP_403_FORBIDDEN) from exc
    return session


def _write_authorized(db: Session, request: Request, session_token: str | None, permission: str, csrf_token: str | None, branch_id=None) -> dict:
    _validate_origin(request)
    session = _authorized(db, session_token, permission, branch_id=branch_id)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
    except SessionError as exc:
        raise _error("CSRF_INVALID", "The CSRF token is invalid.", status.HTTP_403_FORBIDDEN) from exc
    return session


def _appointment_branch_id(db: Session, session: dict, appointment_id) -> object:
    branch_id = db.execute(text("""
        SELECT a.branch_id
        FROM appointments a
        JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
        WHERE a.clinic_id = :clinic_id AND a.id = :appointment_id AND a.archived_at IS NULL
          AND b.status = 'active' AND b.archived_at IS NULL
    """), {"clinic_id": session["clinic_id"], "appointment_id": appointment_id}).scalar_one_or_none()
    if branch_id is None:
        raise _error("NOT_FOUND", "Appointment not found.", status.HTTP_404_NOT_FOUND)
    return branch_id


def _follow_up_patient_and_appointment(db: Session, session: dict, patient_id, appointment_id) -> object:
    patient_exists = db.execute(text("SELECT 1 FROM patients WHERE clinic_id = :clinic_id AND id = :patient_id AND archived_at IS NULL"), {"clinic_id": session["clinic_id"], "patient_id": patient_id}).scalar_one_or_none()
    if patient_exists is None:
        raise _error("NOT_FOUND", "Patient not found.", status.HTTP_404_NOT_FOUND)
    if appointment_id is None:
        return None
    appointment = db.execute(text("""
        SELECT a.branch_id, a.patient_id
        FROM appointments a
        JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
        WHERE a.clinic_id = :clinic_id AND a.id = :appointment_id AND a.archived_at IS NULL
          AND b.status = 'active' AND b.archived_at IS NULL
    """), {"clinic_id": session["clinic_id"], "appointment_id": appointment_id}).mappings().one_or_none()
    if appointment is None or appointment["patient_id"] != patient_id:
        raise _error("NOT_FOUND", "The appointment is not associated with this patient.", status.HTTP_404_NOT_FOUND)
    return appointment["branch_id"]


def _queue_context(db: Session, session_token: str | None, queue_id: str) -> tuple[dict, dict]:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    row = db.execute(text("""
        SELECT q.id, q.appointment_id, q.status, q.version, a.branch_id
        FROM queue_entries q
        JOIN appointments a ON a.clinic_id = q.clinic_id AND a.id = q.appointment_id
        JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
        WHERE q.clinic_id = :clinic_id AND q.id = :queue_id
          AND a.archived_at IS NULL AND b.status = 'active' AND b.archived_at IS NULL
        FOR UPDATE
    """), {"clinic_id": session["clinic_id"], "queue_id": queue_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Queue entry not found.", status.HTTP_404_NOT_FOUND)
    return session, dict(row)


def _follow_up_context(db: Session, session_token: str | None, follow_up_id: str) -> tuple[dict, dict]:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    row = db.execute(text("""
        SELECT f.id, f.patient_id, f.appointment_id, f.status, f.version, a.branch_id
        FROM follow_up_tasks f
        JOIN patients p ON p.clinic_id = f.clinic_id AND p.id = f.patient_id
        LEFT JOIN appointments a ON a.clinic_id = f.clinic_id AND a.id = f.appointment_id
        LEFT JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
        WHERE f.clinic_id = :clinic_id AND f.id = :follow_up_id AND p.archived_at IS NULL
          AND (a.id IS NULL OR (a.archived_at IS NULL AND b.status = 'active' AND b.archived_at IS NULL))
        FOR UPDATE OF f
    """), {"clinic_id": session["clinic_id"], "follow_up_id": follow_up_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Follow-up task not found.", status.HTTP_404_NOT_FOUND)
    return session, dict(row)


@router.get("/dashboard-summary")
def dashboard_summary(request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "appointment.read")
    clinic_id = session["clinic_id"]
    params = {"clinic_id": clinic_id, "user_id": session["user_id"]}
    row = db.execute(text("""
        WITH appt_counts AS (
            SELECT
              COUNT(*) FILTER (WHERE (a.starts_at AT TIME ZONE b.timezone)::date = (now() AT TIME ZONE b.timezone)::date) AS today_appointments,
              COUNT(*) FILTER (WHERE a.status = 'requested') AS pending_approvals,
              COUNT(*) FILTER (WHERE a.status = 'no_show') AS no_shows
            FROM appointments a JOIN branches b ON b.id = a.branch_id AND b.clinic_id = a.clinic_id
            WHERE a.clinic_id = :clinic_id AND a.archived_at IS NULL
              AND b.status = 'active' AND b.archived_at IS NULL
              AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
                   OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
        ), queue_count AS (
            SELECT COUNT(*) AS waiting_patients
            FROM queue_entries q
            JOIN appointments a ON a.clinic_id = q.clinic_id AND a.id = q.appointment_id
            JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
            WHERE q.clinic_id = :clinic_id AND q.status IN ('waiting', 'in_consultation')
              AND a.archived_at IS NULL AND b.status = 'active' AND b.archived_at IS NULL
              AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
                   OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
        ), followup_count AS (
            SELECT COUNT(*) AS followups_due FROM follow_up_tasks f
            JOIN patients p ON p.clinic_id = f.clinic_id AND p.id = f.patient_id
            LEFT JOIN appointments a ON a.clinic_id = f.clinic_id AND a.id = f.appointment_id
            WHERE f.clinic_id = :clinic_id AND f.status IN ('due', 'contacted', 'booked') AND f.due_at <= now() AND p.archived_at IS NULL
              AND (a.branch_id IS NULL
                   OR NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
                   OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
        )
        SELECT ac.today_appointments, ac.pending_approvals, ac.no_shows, qc.waiting_patients, fc.followups_due
        FROM appt_counts ac, queue_count qc, followup_count fc
    """), params).mappings().one()
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.get("/reporting-summary")
def reporting_summary(request: Request, days: int = Query(default=30, ge=1, le=365), specialty_id: str | None = Query(default=None), branch_id: str | None = Query(default=None), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "report.read")
    clinic_id = session["clinic_id"]
    params = {"clinic_id": clinic_id, "user_id": session["user_id"], "days": days, "specialty_id": specialty_id, "branch_id": branch_id}
    # Appointments are counted by when the visit OCCURS (starts_at, past only), not when the row was
    # booked, so "last N days" matches the clinical reality and reconciles with the Analytics page.
    appointment_counts = db.execute(text("""
        SELECT a.status, COUNT(*) AS count
        FROM appointments a
        WHERE a.clinic_id = :clinic_id AND a.archived_at IS NULL
          AND a.starts_at >= now() - (:days * INTERVAL '1 day') AND a.starts_at < now()
          AND (:specialty_id IS NULL OR a.specialty_id = CAST(:specialty_id AS uuid))
          AND (:branch_id IS NULL OR a.branch_id = CAST(:branch_id AS uuid))
          AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
               OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
        GROUP BY a.status ORDER BY a.status
    """), params).mappings().all()
    # Branch filter reaches only the sections that carry a branch dimension: appointments/no-shows and inventory.
    # Patients, packages, queue (waiting) and follow-ups have no branch column, so they stay clinic-wide (the UI says so).
    stats = db.execute(text("""
        WITH patient_stats AS (
            SELECT COUNT(*) AS patient_count FROM patients p
            WHERE p.clinic_id = :clinic_id AND p.archived_at IS NULL
              AND p.created_at >= now() - (:days * INTERVAL '1 day')
        ), package_stats AS (
            SELECT COUNT(*) AS packages, COALESCE(SUM(total_sessions), 0) AS sessions_purchased,
                   COALESCE(SUM(used_sessions), 0) AS sessions_used,
                   COALESCE(SUM(total_sessions - used_sessions), 0) AS sessions_remaining
            FROM patient_packages
            WHERE clinic_id = :clinic_id AND purchased_at >= now() - (:days * INTERVAL '1 day')
        ), inventory_stats AS (
            -- On-hand only (the schema has no reservation column), split into the health bands the
            -- Operational Health tab shows. low_stock excludes out_of_stock so the bands don't overlap.
            SELECT
              COUNT(*) AS tracked,
              COUNT(*) FILTER (WHERE stock.quantity > product.minimum_stock) AS in_stock,
              COUNT(*) FILTER (WHERE stock.quantity > 0 AND stock.quantity <= product.minimum_stock) AS low_stock,
              COUNT(*) FILTER (WHERE stock.quantity = 0) AS out_of_stock
            FROM inventory_stock stock
            JOIN inventory_products product ON product.clinic_id = stock.clinic_id AND product.id = stock.product_id
            WHERE stock.clinic_id = :clinic_id AND product.status = 'active' AND product.archived_at IS NULL
              AND (:branch_id IS NULL OR stock.branch_id = CAST(:branch_id AS uuid))
              AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes scope WHERE scope.clinic_id = :clinic_id AND scope.user_id = :user_id)
                   OR EXISTS (SELECT 1 FROM user_branch_scopes scope WHERE scope.clinic_id = :clinic_id AND scope.user_id = :user_id AND scope.branch_id = stock.branch_id))
        ), operational_stats AS (
            -- Follow-ups carry no branch column, so they stay clinic-wide. overdue/due_today/upcoming
            -- partition the open set (no overlap); completed is the window cohort by completed_at.
            SELECT
              (SELECT COUNT(*) FROM queue_entries q WHERE q.clinic_id = :clinic_id AND q.status IN ('waiting', 'in_consultation')) AS waiting_patients,
              (SELECT COUNT(*) FROM follow_up_tasks f WHERE f.clinic_id = :clinic_id AND f.status IN ('due', 'contacted', 'booked') AND f.due_at <= now()) AS followups_due,
              (SELECT COUNT(*) FROM appointments a WHERE a.clinic_id = :clinic_id AND a.status = 'no_show'
                 AND a.starts_at >= now() - (:days * INTERVAL '1 day') AND a.starts_at < now()
                 AND (:branch_id IS NULL OR a.branch_id = CAST(:branch_id AS uuid))) AS no_shows,
              (SELECT COUNT(*) FROM follow_up_tasks f WHERE f.clinic_id = :clinic_id AND f.status IN ('due', 'contacted', 'booked') AND f.due_at < now()) AS followups_overdue,
              (SELECT COUNT(*) FROM follow_up_tasks f WHERE f.clinic_id = :clinic_id AND f.status IN ('due', 'contacted', 'booked') AND f.due_at >= now() AND f.due_at::date = CURRENT_DATE) AS followups_due_today,
              (SELECT COUNT(*) FROM follow_up_tasks f WHERE f.clinic_id = :clinic_id AND f.status IN ('due', 'contacted', 'booked') AND f.due_at::date > CURRENT_DATE) AS followups_upcoming,
              (SELECT COUNT(*) FROM follow_up_tasks f WHERE f.clinic_id = :clinic_id AND f.status = 'completed' AND f.completed_at >= now() - (:days * INTERVAL '1 day')) AS followups_completed
        )
        SELECT ps.patient_count, pk.packages, pk.sessions_purchased, pk.sessions_used, pk.sessions_remaining,
               inv.tracked, inv.in_stock, inv.low_stock, inv.out_of_stock,
               op.waiting_patients, op.followups_due, op.no_shows,
               op.followups_overdue, op.followups_due_today, op.followups_upcoming, op.followups_completed
        FROM patient_stats ps, package_stats pk, inventory_stats inv, operational_stats op
    """), params).mappings().one()
    # Archived leads are out of the pipeline, so they are excluded from the demand breakdown.
    lead_counts = db.execute(text("""
        SELECT l.status, COUNT(*) AS count FROM leads l
        WHERE l.clinic_id = :clinic_id AND l.archived_at IS NULL
          AND l.created_at >= now() - (:days * INTERVAL '1 day')
          AND (:specialty_id IS NULL OR l.specialty_id = CAST(:specialty_id AS uuid))
          AND (:branch_id IS NULL OR l.branch_id = CAST(:branch_id AS uuid))
        GROUP BY l.status ORDER BY l.status
    """), params).mappings().all()
    # Queue (Demand) is actual patient flow, not planned appointments. Each queue_entries row is one
    # visit and a status change updates that same row, so counting rows never double-counts a patient.
    # Windowed arrivals/throughput use checked_in_at; waiting_now/in_service_now are point-in-time backlog
    # (any still-active entry, regardless of window). Scoped to the user's branches like the Queue page;
    # the branch dropdown stays clinic-wide because queue_entries carries no branch of its own.
    queue = db.execute(text("""
        SELECT
          COUNT(*) FILTER (WHERE q.checked_in_at >= now() - (:days * INTERVAL '1 day') AND q.checked_in_at < now()) AS arrivals,
          COUNT(*) FILTER (WHERE q.status = 'completed' AND q.checked_in_at >= now() - (:days * INTERVAL '1 day')) AS completed,
          COUNT(*) FILTER (WHERE q.status = 'cancelled' AND q.checked_in_at >= now() - (:days * INTERVAL '1 day')) AS cancelled,
          COUNT(*) FILTER (WHERE q.status = 'waiting') AS waiting_now,
          COUNT(*) FILTER (WHERE q.status = 'in_consultation') AS in_service_now,
          COALESCE(AVG(EXTRACT(EPOCH FROM (q.started_at - q.checked_in_at))) FILTER (
              WHERE q.started_at IS NOT NULL AND q.checked_in_at >= now() - (:days * INTERVAL '1 day')), 0)::bigint AS avg_wait_seconds,
          COUNT(*) FILTER (WHERE q.started_at IS NOT NULL AND q.checked_in_at >= now() - (:days * INTERVAL '1 day')) AS wait_samples
        FROM queue_entries q
        JOIN appointments a ON a.clinic_id = q.clinic_id AND a.id = q.appointment_id
        JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
        WHERE q.clinic_id = :clinic_id AND a.archived_at IS NULL AND b.status = 'active' AND b.archived_at IS NULL
          AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
               OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
    """), params).mappings().one()
    # Decision-grade KPIs with the immediately-prior window of equal length so the UI can show "vs prior".
    # A lead counts as converted once it has a patient (reaching "visited" auto-links one), not only when
    # its status literally reads "converted" — otherwise every walked-in lead reads as unconverted.
    kpi = db.execute(text("""
        WITH appt AS (
            SELECT
              COUNT(*) FILTER (WHERE a.starts_at >= now() - (:days * INTERVAL '1 day')) AS appt_cur,
              COUNT(*) FILTER (WHERE a.starts_at < now() - (:days * INTERVAL '1 day')) AS appt_prior,
              COUNT(*) FILTER (WHERE a.status = 'completed' AND a.starts_at >= now() - (:days * INTERVAL '1 day')) AS completed_cur,
              COUNT(*) FILTER (WHERE a.status = 'completed' AND a.starts_at < now() - (:days * INTERVAL '1 day')) AS completed_prior,
              COUNT(*) FILTER (WHERE a.status = 'no_show' AND a.starts_at >= now() - (:days * INTERVAL '1 day')) AS noshow_cur,
              COUNT(*) FILTER (WHERE a.status = 'no_show' AND a.starts_at < now() - (:days * INTERVAL '1 day')) AS noshow_prior
            FROM appointments a
            WHERE a.clinic_id = :clinic_id AND a.archived_at IS NULL
              AND a.starts_at >= now() - ((2 * :days) * INTERVAL '1 day') AND a.starts_at < now()
              AND (:specialty_id IS NULL OR a.specialty_id = CAST(:specialty_id AS uuid))
              AND (:branch_id IS NULL OR a.branch_id = CAST(:branch_id AS uuid))
              AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
                   OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
        ), pat AS (
            SELECT
              COUNT(*) FILTER (WHERE created_at >= now() - (:days * INTERVAL '1 day')) AS pat_cur,
              COUNT(*) FILTER (WHERE created_at < now() - (:days * INTERVAL '1 day')) AS pat_prior
            FROM patients
            WHERE clinic_id = :clinic_id AND archived_at IS NULL
              AND created_at >= now() - ((2 * :days) * INTERVAL '1 day')
        ), lead_k AS (
            SELECT
              COUNT(*) FILTER (WHERE created_at >= now() - (:days * INTERVAL '1 day')) AS lead_cur,
              COUNT(*) FILTER (WHERE created_at < now() - (:days * INTERVAL '1 day')) AS lead_prior,
              COUNT(*) FILTER (WHERE converted_to_patient_id IS NOT NULL AND created_at >= now() - (:days * INTERVAL '1 day')) AS conv_cur,
              COUNT(*) FILTER (WHERE converted_to_patient_id IS NOT NULL AND created_at < now() - (:days * INTERVAL '1 day')) AS conv_prior
            FROM leads
            WHERE clinic_id = :clinic_id AND archived_at IS NULL
              AND created_at >= now() - ((2 * :days) * INTERVAL '1 day')
              AND (:specialty_id IS NULL OR specialty_id = CAST(:specialty_id AS uuid))
              AND (:branch_id IS NULL OR branch_id = CAST(:branch_id AS uuid))
        )
        SELECT * FROM appt, pat, lead_k
    """), params).mappings().one()
    kpis = {
        "appointments": {"current": kpi["appt_cur"], "prior": kpi["appt_prior"]},
        "appointments_completed": {"current": kpi["completed_cur"], "prior": kpi["completed_prior"]},
        "no_shows": {"current": kpi["noshow_cur"], "prior": kpi["noshow_prior"]},
        "new_patients": {"current": kpi["pat_cur"], "prior": kpi["pat_prior"]},
        "leads": {"current": kpi["lead_cur"], "prior": kpi["lead_prior"]},
        "conversions": {"current": kpi["conv_cur"], "prior": kpi["conv_prior"]},
    }
    financial = None
    try:
        require_permission(db, session["user_id"], clinic_id, "billing.read")
        fin_row = db.execute(text("""
            WITH open_invoices AS (
                SELECT i.issued_at, i.total_minor - COALESCE(paid.paid_minor, 0) AS outstanding_minor
                FROM invoices i
                LEFT JOIN (
                    SELECT invoice_id, SUM(amount_minor) AS paid_minor
                    FROM payment_allocations WHERE clinic_id = :clinic_id GROUP BY invoice_id
                ) paid ON paid.invoice_id = i.id
                WHERE i.clinic_id = :clinic_id
                  AND i.status NOT IN ('paid', 'refunded', 'void')
                  AND i.total_minor - COALESCE(paid.paid_minor, 0) > 0
            ), fin_summary AS (
                SELECT COUNT(*) AS invoices, COALESCE(SUM(i.total_minor), 0) AS invoiced_minor,
                       COALESCE(SUM(i.total_minor - COALESCE(paid.paid_minor, 0)), 0) AS outstanding_minor,
                       COALESCE(SUM(paid.paid_minor), 0) AS paid_minor
                FROM invoices i
                LEFT JOIN (
                    SELECT invoice_id, SUM(amount_minor) AS paid_minor
                    FROM payment_allocations WHERE clinic_id = :clinic_id GROUP BY invoice_id
                ) paid ON paid.invoice_id = i.id
                WHERE i.clinic_id = :clinic_id AND i.issued_at >= now() - (:days * INTERVAL '1 day')
            ), payment_methods_agg AS (
                SELECT COALESCE(json_agg(json_build_object('method', sub.method, 'payments', sub.payments, 'paid_minor', sub.paid_minor) ORDER BY sub.paid_minor DESC, sub.method), '[]'::json) AS methods
                FROM (
                    SELECT p.method, COUNT(*) AS payments, COALESCE(SUM(p.amount_minor), 0) AS paid_minor
                    FROM payments p
                    WHERE p.clinic_id = :clinic_id AND p.paid_at >= now() - (:days * INTERVAL '1 day')
                    GROUP BY p.method
                ) sub
            ), aging_agg AS (
                SELECT COALESCE(json_agg(json_build_object('bucket', sub.bucket, 'invoices', sub.invoices, 'outstanding_minor', sub.outstanding_minor)
                    ORDER BY CASE sub.bucket WHEN '0_29' THEN 1 WHEN '30_59' THEN 2 WHEN '60_89' THEN 3 ELSE 4 END), '[]'::json) AS buckets,
                    COALESCE(SUM(sub.outstanding_minor), 0) AS outstanding_all_minor
                FROM (
                    SELECT CASE
                        WHEN now() - issued_at < INTERVAL '30 days' THEN '0_29'
                        WHEN now() - issued_at < INTERVAL '60 days' THEN '30_59'
                        WHEN now() - issued_at < INTERVAL '90 days' THEN '60_89'
                        ELSE '90_plus'
                    END AS bucket,
                    COUNT(*) AS invoices, COALESCE(SUM(outstanding_minor), 0) AS outstanding_minor
                    FROM open_invoices GROUP BY 1
                ) sub
            ), fin_kpi AS (
                SELECT
                  COALESCE(SUM(p.amount_minor) FILTER (WHERE p.paid_at >= now() - (:days * INTERVAL '1 day')), 0) AS paid_cur,
                  COALESCE(SUM(p.amount_minor) FILTER (WHERE p.paid_at < now() - (:days * INTERVAL '1 day')), 0) AS paid_prior,
                  COUNT(DISTINCT i.patient_id) FILTER (WHERE p.paid_at >= now() - (:days * INTERVAL '1 day')) AS billed_cur,
                  COUNT(DISTINCT i.patient_id) FILTER (WHERE p.paid_at < now() - (:days * INTERVAL '1 day')) AS billed_prior
                FROM payments p
                JOIN invoices i ON i.clinic_id = p.clinic_id AND i.id = p.invoice_id
                WHERE p.clinic_id = :clinic_id AND p.paid_at >= now() - ((2 * :days) * INTERVAL '1 day')
            ), inv_kpi AS (
                SELECT
                  COALESCE(SUM(i.total_minor) FILTER (WHERE i.issued_at >= now() - (:days * INTERVAL '1 day')), 0) AS invoiced_cur,
                  COALESCE(SUM(i.total_minor) FILTER (WHERE i.issued_at < now() - (:days * INTERVAL '1 day')), 0) AS invoiced_prior
                FROM invoices i
                WHERE i.clinic_id = :clinic_id AND i.issued_at >= now() - ((2 * :days) * INTERVAL '1 day')
            ), refund_agg AS (
                -- Refunds are a separate table (payments are strictly positive), so collected cash is not
                -- net cash until refunds are subtracted. Dated by refund date, like payment-date collections.
                SELECT
                  COALESCE(SUM(r.amount_minor) FILTER (WHERE r.created_at >= now() - (:days * INTERVAL '1 day')), 0) AS refunds_cur,
                  COALESCE(SUM(r.amount_minor) FILTER (WHERE r.created_at < now() - (:days * INTERVAL '1 day')), 0) AS refunds_prior
                FROM refunds r
                WHERE r.clinic_id = :clinic_id AND r.created_at >= now() - ((2 * :days) * INTERVAL '1 day')
            )
            SELECT fs.invoices, fs.invoiced_minor, fs.outstanding_minor, fs.paid_minor, pm.methods, ag.buckets, ag.outstanding_all_minor,
                   fk.paid_cur, fk.paid_prior, fk.billed_cur, fk.billed_prior, ik.invoiced_cur, ik.invoiced_prior,
                   ra.refunds_cur, ra.refunds_prior
            FROM fin_summary fs, payment_methods_agg pm, aging_agg ag, fin_kpi fk, inv_kpi ik, refund_agg ra
        """), params).mappings().one()
        # Collected is payment-date cash in the window (spec: payment dates for collection); net subtracts refunds.
        financial = {"invoices": fin_row["invoices"], "invoiced_minor": fin_row["invoiced_minor"], "outstanding_minor": fin_row["outstanding_minor"], "paid_minor": fin_row["paid_minor"], "payment_methods": fin_row["methods"], "aging": fin_row["buckets"], "outstanding_all_minor": fin_row["outstanding_all_minor"], "collected_minor": fin_row["paid_cur"], "refunds_minor": fin_row["refunds_cur"], "net_collected_minor": fin_row["paid_cur"] - fin_row["refunds_cur"]}
        kpis["paid_minor"] = {"current": fin_row["paid_cur"], "prior": fin_row["paid_prior"]}
        kpis["invoiced_minor"] = {"current": fin_row["invoiced_cur"], "prior": fin_row["invoiced_prior"]}
        kpis["patients_billed"] = {"current": fin_row["billed_cur"], "prior": fin_row["billed_prior"]}
    except ForbiddenError:
        financial = None
    db.commit()
    return {"data": {"period_days": days, "appointments": [dict(row) for row in appointment_counts], "patients_created": stats["patient_count"], "leads": [dict(row) for row in lead_counts], "financial": financial, "kpis": kpis,
            "queue": {"arrivals": queue["arrivals"], "completed": queue["completed"], "cancelled": queue["cancelled"], "waiting_now": queue["waiting_now"], "in_service_now": queue["in_service_now"], "backlog": queue["waiting_now"] + queue["in_service_now"], "avg_wait_seconds": queue["avg_wait_seconds"], "wait_samples": queue["wait_samples"]},
            "package_utilization": {"packages": stats["packages"], "sessions_purchased": stats["sessions_purchased"], "sessions_used": stats["sessions_used"], "sessions_remaining": stats["sessions_remaining"]},
            "operational": {"waiting_patients": stats["waiting_patients"], "followups_due": stats["followups_due"], "no_shows": stats["no_shows"], "low_inventory": stats["low_stock"] + stats["out_of_stock"],
                "followups": {"overdue": stats["followups_overdue"], "due_today": stats["followups_due_today"], "upcoming": stats["followups_upcoming"], "completed": stats["followups_completed"]},
                "inventory": {"tracked": stats["tracked"], "in_stock": stats["in_stock"], "low_stock": stats["low_stock"], "out_of_stock": stats["out_of_stock"]}}}, "meta": {"request_id": request.state.request_id}}


def _parse_range(value: str) -> int:
    mapping = {"7d": 7, "30d": 30, "90d": 90, "365d": 365}
    days = mapping.get(value)
    if days is None:
        raise _error("INVALID_INPUT", "Range must be 7d, 30d, 90d, or 365d.", status.HTTP_400_BAD_REQUEST)
    return days


@router.get("/analytics/daily")
def analytics_daily(request: Request, range: str = Query(default="30d", alias="range"), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "report.read")
    days = _parse_range(range)
    clinic_id = session["clinic_id"]
    user_id = session["user_id"]
    rows = db.execute(text("""
        SELECT d::date AS date,
               COALESCE(appt.cnt, 0) AS appointments,
               COALESCE(pat.cnt, 0) AS new_patients,
               COALESCE(pay.total, 0) AS revenue_minor,
               COALESCE(appt.no_shows, 0) AS no_shows
        FROM generate_series(
            (now() - (:days * INTERVAL '1 day'))::date,
            now()::date,
            '1 day'::interval
        ) AS d
        LEFT JOIN (
            SELECT (a.starts_at AT TIME ZONE COALESCE(b.timezone, 'UTC'))::date AS day,
                   COUNT(*) AS cnt,
                   COUNT(*) FILTER (WHERE a.status = 'no_show') AS no_shows
            FROM appointments a
            JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
            WHERE a.clinic_id = :clinic_id AND a.archived_at IS NULL
              AND b.status = 'active' AND b.archived_at IS NULL
              AND a.starts_at >= now() - (:days * INTERVAL '1 day')
              AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
                   OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
            GROUP BY day
        ) appt ON appt.day = d::date
        LEFT JOIN (
            SELECT p.created_at::date AS day, COUNT(*) AS cnt
            FROM patients p
            WHERE p.clinic_id = :clinic_id AND p.archived_at IS NULL
              AND p.created_at >= now() - (:days * INTERVAL '1 day')
            GROUP BY day
        ) pat ON pat.day = d::date
        LEFT JOIN (
            SELECT py.paid_at::date AS day, COALESCE(SUM(py.amount_minor), 0)::bigint AS total
            FROM payments py
            WHERE py.clinic_id = :clinic_id
              AND py.paid_at >= now() - (:days * INTERVAL '1 day')
            GROUP BY day
        ) pay ON pay.day = d::date
        ORDER BY d
    """), {"clinic_id": clinic_id, "user_id": user_id, "days": days}).mappings().all()
    db.commit()
    data = [DailyStat(date=row["date"], appointments=row["appointments"], new_patients=row["new_patients"], revenue_minor=row["revenue_minor"], no_shows=row["no_shows"]).model_dump(mode="json") for row in rows]
    return {"data": data, "meta": {"request_id": request.state.request_id}}


@router.get("/analytics/channels")
def analytics_channels(request: Request, range: str = Query(default="30d", alias="range"), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "report.read")
    days = _parse_range(range)
    rows = db.execute(text("""
        SELECT COALESCE(l.source, 'unknown') AS channel,
               COUNT(*) AS leads,
               COUNT(*) FILTER (WHERE l.status = 'converted') AS converted
        FROM leads l
        WHERE l.clinic_id = :clinic_id
          AND l.created_at >= now() - (:days * INTERVAL '1 day')
        GROUP BY COALESCE(l.source, 'unknown')
        ORDER BY leads DESC
    """), {"clinic_id": session["clinic_id"], "days": days}).mappings().all()
    db.commit()
    data = [ChannelStat(channel=row["channel"], leads=row["leads"], converted=row["converted"]).model_dump(mode="json") for row in rows]
    return {"data": data, "meta": {"request_id": request.state.request_id}}


@router.get("/analytics/funnel")
def analytics_funnel(request: Request, range: str = Query(default="30d", alias="range"), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "report.read")
    days = _parse_range(range)
    stages = ["new", "contacted", "qualified", "appointment_booked", "visited", "converted"]
    stage_indices = {s: i for i, s in enumerate(stages)}
    total_by_status = db.execute(text("""
        SELECT l.status, COUNT(*) AS cnt
        FROM leads l
        WHERE l.clinic_id = :clinic_id
          AND l.created_at >= now() - (:days * INTERVAL '1 day')
          AND l.status != 'lost'
        GROUP BY l.status
    """), {"clinic_id": session["clinic_id"], "days": days}).mappings().all()
    counts_by_stage = {s: 0 for s in stages}
    for row in total_by_status:
        idx = stage_indices.get(row["status"])
        if idx is None:
            continue
        for stage in stages[: idx + 1]:
            counts_by_stage[stage] += row["cnt"]
    db.commit()
    data = [FunnelStep(stage=s, count=counts_by_stage[s]).model_dump(mode="json") for s in stages]
    return {"data": data, "meta": {"request_id": request.state.request_id}}


@router.get("/analytics/top-services")
def analytics_top_services(request: Request, range: str = Query(default="30d", alias="range"), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "report.read")
    days = _parse_range(range)
    rows = db.execute(text("""
        SELECT s.name,
               COUNT(DISTINCT a.id) AS count,
               COALESCE((
                   SELECT SUM(il.line_total_minor)
                   FROM invoice_lines il
                   JOIN invoices i ON i.clinic_id = il.clinic_id AND i.id = il.invoice_id
                   WHERE il.clinic_id = s.clinic_id AND il.service_id = s.id
                     AND i.status NOT IN ('void', 'refunded')
                     AND i.issued_at >= now() - (:days * INTERVAL '1 day')
               ), 0)::bigint AS revenue_minor
        FROM services s
        JOIN appointments a ON a.clinic_id = s.clinic_id AND a.service_id = s.id
        WHERE s.clinic_id = :clinic_id AND a.archived_at IS NULL
          AND a.starts_at >= now() - (:days * INTERVAL '1 day')
          AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes sc WHERE sc.clinic_id = :clinic_id AND sc.user_id = :user_id)
               OR EXISTS (SELECT 1 FROM user_branch_scopes sc WHERE sc.clinic_id = :clinic_id AND sc.user_id = :user_id AND sc.branch_id = a.branch_id))
        GROUP BY s.id, s.name
        ORDER BY count DESC
        LIMIT 10
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "days": days}).mappings().all()
    db.commit()
    data = [TopService(name=row["name"], count=row["count"], revenue_minor=row["revenue_minor"]).model_dump(mode="json") for row in rows]
    return {"data": data, "meta": {"request_id": request.state.request_id}}


@router.get("/queue")
def queue_list(request: Request, cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "queue.read")
    cursor_values = decode_cursor(cursor, "queue") if cursor else None
    if cursor and cursor_values is None:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST)
    try:
        after_priority = int(cursor_values["priority"]) if cursor_values else None
        after_checked_in_at = datetime.fromisoformat(cursor_values["checked_in_at"]) if cursor_values else None
        after_id = UUID(cursor_values["id"]) if cursor_values else None
    except (KeyError, TypeError, ValueError) as exc:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST) from exc
    rows = db.execute(text("""
        SELECT q.id, q.appointment_id, q.status, q.checked_in_at, q.priority, q.version,
               p.full_name, p.id AS patient_id, a.reference, a.starts_at,
               a.doctor_id, a.service_id, a.policy_snapshot
        FROM queue_entries q
        JOIN appointments a ON a.id = q.appointment_id AND a.clinic_id = q.clinic_id
        JOIN patients p ON p.id = a.patient_id AND p.clinic_id = a.clinic_id
        JOIN branches b ON b.id = a.branch_id AND b.clinic_id = a.clinic_id
        WHERE q.clinic_id = :clinic_id AND q.status IN ('waiting', 'in_consultation')
          AND a.archived_at IS NULL AND p.archived_at IS NULL
          AND b.status = 'active' AND b.archived_at IS NULL
          AND (NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
               OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
          AND (:after_priority IS NULL OR q.priority < :after_priority
               OR (q.priority = :after_priority AND q.checked_in_at > :after_checked_in_at)
               OR (q.priority = :after_priority AND q.checked_in_at = :after_checked_in_at AND q.id > :after_id))
        ORDER BY q.priority DESC, q.checked_in_at, q.id
        LIMIT :page_size
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "after_priority": after_priority, "after_checked_in_at": after_checked_in_at, "after_id": after_id, "page_size": limit + 1}).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_next and rows:
        next_cursor = encode_cursor("queue", {"priority": str(rows[-1]["priority"]), "checked_in_at": rows[-1]["checked_in_at"].isoformat(), "id": str(rows[-1]["id"])})
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


@router.post("/queue/check-in", status_code=status.HTTP_201_CREATED)
def queue_check_in(payload: QueueCheckIn, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    branch_id = _appointment_branch_id(db, session, payload.appointment_id)
    session = _write_authorized(db, request, session_token, "queue.manage", csrf_token, branch_id=branch_id)
    try:
        require_permission(db, session["user_id"], session["clinic_id"], "queue.manage", branch_id=branch_id)
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission for this operation.", status.HTTP_403_FORBIDDEN) from exc
    row = db.execute(text("SELECT id, status, version, clinic_id FROM appointments WHERE id = :appointment_id AND clinic_id = :clinic_id FOR UPDATE"), {"appointment_id": payload.appointment_id, "clinic_id": session["clinic_id"]}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Appointment not found.", status.HTTP_404_NOT_FOUND)
    if row["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The appointment changed before check-in.", status.HTTP_409_CONFLICT)
    try:
        validate_transition(row["status"], "arrived")
    except ValueError as exc:
        raise _error("INVALID_TRANSITION", "This appointment cannot be checked in.", status.HTTP_400_BAD_REQUEST) from exc
    moved = db.execute(text("UPDATE appointments SET status = 'waiting', status_changed_at = now(), version = version + 1, updated_at = now() WHERE clinic_id = :clinic_id AND id = :id AND status = :from_status RETURNING id"), {"clinic_id": session["clinic_id"], "id": payload.appointment_id, "from_status": row["status"]}).scalar_one_or_none()
    if moved is None:
        db.rollback()
        raise _error("VERSION_CONFLICT", "The appointment changed before check-in.", status.HTTP_409_CONFLICT)
    db.execute(text("INSERT INTO appointment_history (clinic_id, appointment_id, from_status, to_status, actor_user_id) VALUES (:clinic_id, :appointment_id, :from_status, 'arrived', :actor), (:clinic_id, :appointment_id, 'arrived', 'waiting', :actor)"), {"clinic_id": session["clinic_id"], "appointment_id": payload.appointment_id, "from_status": row["status"], "actor": session["user_id"]})
    queue = db.execute(text("INSERT INTO queue_entries (clinic_id, appointment_id) VALUES (:clinic_id, :appointment_id) RETURNING id, status, checked_in_at"), {"clinic_id": session["clinic_id"], "appointment_id": payload.appointment_id}).mappings().one()
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="queue.check_in", entity_type="queue_entry", entity_id=queue["id"], outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(queue), "meta": {"request_id": request.state.request_id}}


@router.post("/queue/{queue_id}/start")
def queue_start(queue_id: str, payload: QueueCommand, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _, queue = _queue_context(db, session_token, queue_id)
    session = _write_authorized(db, request, session_token, "queue.manage", csrf_token, branch_id=queue["branch_id"])
    if queue["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The queue entry changed before starting consultation.", status.HTTP_409_CONFLICT)
    if queue["status"] != "waiting":
        raise _error("INVALID_STATE", "Only waiting queue entries can start consultation.", status.HTTP_400_BAD_REQUEST)
    appointment = db.execute(text("SELECT status FROM appointments WHERE clinic_id = :clinic_id AND id = :appointment_id AND archived_at IS NULL FOR UPDATE"), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"]}).mappings().one_or_none()
    if appointment is None:
        raise _error("NOT_FOUND", "Appointment not found.", status.HTTP_404_NOT_FOUND)
    if appointment["status"] != "waiting":
        db.execute(text("UPDATE queue_entries SET status = 'cancelled', version = version + 1, updated_at = now() WHERE clinic_id = :clinic_id AND id = :id AND status IN ('waiting', 'in_consultation')"), {"clinic_id": session["clinic_id"], "id": queue_id})
        db.commit()
        raise _error("STALE_QUEUE_ENTRY", f"This appointment is now '{appointment['status']}' and has been removed from the queue.", status.HTTP_409_CONFLICT)
    result = db.execute(text("""
        UPDATE queue_entries
        SET status = 'in_consultation', started_at = now(), version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING id, status, started_at, version
    """), {"clinic_id": session["clinic_id"], "id": queue_id}).mappings().one()
    moved = db.execute(text("UPDATE appointments SET status = 'in_consultation', status_changed_at = now(), version = version + 1, updated_at = now() WHERE clinic_id = :clinic_id AND id = :appointment_id AND status = 'waiting' RETURNING id"), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"]}).scalar_one_or_none()
    if moved is None:
        db.rollback()
        raise _error("VERSION_CONFLICT", "The appointment changed before starting consultation.", status.HTTP_409_CONFLICT)
    db.execute(text("INSERT INTO appointment_history (clinic_id, appointment_id, from_status, to_status, actor_user_id) VALUES (:clinic_id, :appointment_id, 'waiting', 'in_consultation', :actor)"), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"], "actor": session["user_id"]})
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="queue.start", entity_type="queue_entry", entity_id=queue["id"], outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(result), "meta": {"request_id": request.state.request_id}}


@router.post("/queue/{queue_id}/complete")
def queue_complete(queue_id: str, payload: QueueCommand, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _, queue = _queue_context(db, session_token, queue_id)
    session = _write_authorized(db, request, session_token, "queue.manage", csrf_token, branch_id=queue["branch_id"])
    if queue["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The queue entry changed before completion.", status.HTTP_409_CONFLICT)
    if queue["status"] != "in_consultation":
        raise _error("INVALID_STATE", "Only active consultations can be completed.", status.HTTP_400_BAD_REQUEST)
    appointment = db.execute(text("SELECT status FROM appointments WHERE clinic_id = :clinic_id AND id = :appointment_id AND archived_at IS NULL FOR UPDATE"), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"]}).mappings().one_or_none()
    if appointment is None:
        raise _error("NOT_FOUND", "Appointment not found.", status.HTTP_404_NOT_FOUND)
    if appointment["status"] in ("cancelled", "rescheduled", "no_show"):
        db.execute(text("UPDATE queue_entries SET status = 'cancelled', version = version + 1, updated_at = now() WHERE clinic_id = :clinic_id AND id = :id AND status IN ('waiting', 'in_consultation')"), {"clinic_id": session["clinic_id"], "id": queue_id})
        db.commit()
        raise _error("STALE_QUEUE_ENTRY", f"This appointment is now '{appointment['status']}' and has been removed from the queue.", status.HTTP_409_CONFLICT)
    result = db.execute(text("""
        UPDATE queue_entries
        SET status = 'completed', completed_at = now(), version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING id, appointment_id, status, completed_at, version
    """), {"clinic_id": session["clinic_id"], "id": queue_id}).mappings().one()
    # Drift repair: the queue row was in_consultation but the appointment lagged behind (state.py only
    # allows in_consultation -> completed), so walk it forward with a history row per step.
    steps = {"waiting": ["in_consultation", "completed"], "arrived": ["waiting", "in_consultation", "completed"], "in_consultation": ["completed"]}.get(appointment["status"], [])
    previous = appointment["status"]
    for target in steps:
        moved = db.execute(text("""
            UPDATE appointments
            SET status = :target, blocks_time = :blocks_time, status_changed_at = now(), version = version + 1, updated_at = now()
            WHERE clinic_id = :clinic_id AND id = :appointment_id AND status = :previous
            RETURNING id
        """), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"], "target": target, "previous": previous, "blocks_time": target != "completed"}).scalar_one_or_none()
        if moved is None:
            break
        db.execute(text("""
            INSERT INTO appointment_history (clinic_id, appointment_id, from_status, to_status, actor_user_id)
            VALUES (:clinic_id, :appointment_id, :from_status, :to_status, :actor)
        """), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"], "from_status": previous, "to_status": target, "actor": session["user_id"]})
        previous = target
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="queue.complete", entity_type="queue_entry", entity_id=queue["id"], outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(result), "meta": {"request_id": request.state.request_id}}


@router.post("/queue/{queue_id}/reorder")
def queue_reorder(queue_id: str, payload: QueueReorder, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _, queue = _queue_context(db, session_token, queue_id)
    session = _write_authorized(db, request, session_token, "queue.manage", csrf_token, branch_id=queue["branch_id"])
    if queue["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The queue entry changed before reordering.", status.HTTP_409_CONFLICT)
    if queue["status"] not in {"waiting", "in_consultation"}:
        raise _error("INVALID_STATE", "Only active queue entries can be reordered.", status.HTTP_400_BAD_REQUEST)
    result = db.execute(text("""
        UPDATE queue_entries
        SET priority = :priority, priority_reason = :priority_reason, version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING id, priority, priority_reason, status, version
    """), {"clinic_id": session["clinic_id"], "id": queue_id, "priority": payload.priority, "priority_reason": payload.priority_reason}).mappings().one()
    db.commit()
    return {"data": dict(result), "meta": {"request_id": request.state.request_id}}


@router.delete("/queue/{queue_id}")
def queue_remove(queue_id: str, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _, queue = _queue_context(db, session_token, queue_id)
    session = _write_authorized(db, request, session_token, "queue.manage", csrf_token, branch_id=queue["branch_id"])
    if queue["status"] == "in_consultation":
        raise _error("INVALID_STATE", "This patient is in consultation. Complete the consultation instead of removing the queue entry.", status.HTTP_400_BAD_REQUEST)
    deleted = db.execute(text("""
        DELETE FROM queue_entries
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING id
    """), {"clinic_id": session["clinic_id"], "id": queue_id}).mappings().one_or_none()
    if deleted is None:
        raise _error("NOT_FOUND", "Queue entry not found.", status.HTTP_404_NOT_FOUND)
    restored = db.execute(text("""
        UPDATE appointments SET status = 'confirmed', status_changed_at = now(), version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :appointment_id AND status = 'waiting'
        RETURNING id
    """), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"]}).scalar_one_or_none()
    if restored is not None:
        db.execute(text("""
            INSERT INTO appointment_history (clinic_id, appointment_id, from_status, to_status, actor_user_id)
            VALUES (:clinic_id, :appointment_id, 'waiting', 'confirmed', :actor)
        """), {"clinic_id": session["clinic_id"], "appointment_id": queue["appointment_id"], "actor": session["user_id"]})
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="queue.remove", entity_type="queue_entry", entity_id=queue["id"], outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": {"id": str(deleted["id"]), "removed": True}, "meta": {"request_id": request.state.request_id}}


@router.get("/follow-ups")
def follow_up_list(request: Request, priority_filter: str | None = Query(default=None, alias="priority", max_length=20), status_filter: str | None = Query(default=None, alias="status", max_length=20), cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "followup.read")
    cursor_values = decode_cursor(cursor, "follow-ups") if cursor else None
    if cursor and cursor_values is None:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST)
    try:
        after_due_at = datetime.fromisoformat(cursor_values["due_at"]) if cursor_values else None
        after_priority = cursor_values["priority"] if cursor_values else None
        after_created_at = datetime.fromisoformat(cursor_values["created_at"]) if cursor_values else None
        after_id = UUID(cursor_values["id"]) if cursor_values else None
    except (KeyError, TypeError, ValueError) as exc:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST) from exc
    rows = db.execute(text("""
        SELECT f.id, f.patient_id, p.full_name AS patient_name, f.appointment_id, f.assignee_user_id, f.reason, f.due_at, f.priority,
               CASE WHEN f.status IN ('due', 'contacted', 'booked') AND f.due_at < now() THEN 'overdue' ELSE f.status END AS status,
               f.outcome_note, f.completed_at, f.version, f.created_at, f.updated_at
        FROM follow_up_tasks f
        JOIN patients p ON p.clinic_id = f.clinic_id AND p.id = f.patient_id
        LEFT JOIN appointments a ON a.clinic_id = f.clinic_id AND a.id = f.appointment_id
        LEFT JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
        WHERE f.clinic_id = :clinic_id AND f.status NOT IN ('closed') AND p.archived_at IS NULL
          AND (a.id IS NULL OR (a.archived_at IS NULL AND b.status = 'active' AND b.archived_at IS NULL))
          AND (a.branch_id IS NULL
               OR NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
               OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
          AND (:priority_filter IS NULL OR f.priority = :priority_filter)
          AND (:status_filter IS NULL OR f.status = :status_filter)
          AND (:after_due_at IS NULL OR f.due_at > :after_due_at
               OR (f.due_at = :after_due_at AND f.priority < :after_priority)
               OR (f.due_at = :after_due_at AND f.priority = :after_priority AND f.created_at > :after_created_at)
               OR (f.due_at = :after_due_at AND f.priority = :after_priority AND f.created_at = :after_created_at AND f.id > :after_id))
        ORDER BY f.due_at, f.priority DESC, f.created_at, f.id
        LIMIT :page_size
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "priority_filter": priority_filter, "status_filter": status_filter, "after_due_at": after_due_at, "after_priority": after_priority, "after_created_at": after_created_at, "after_id": after_id, "page_size": limit + 1}).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_next and rows:
        next_cursor = encode_cursor("follow-ups", {"due_at": rows[-1]["due_at"].isoformat(), "priority": rows[-1]["priority"], "created_at": rows[-1]["created_at"].isoformat(), "id": str(rows[-1]["id"])})
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


@router.get("/follow-ups/due-count")
def follow_up_due_count(request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "followup.read")
    count = db.execute(text("""
        SELECT COUNT(*)
        FROM follow_up_tasks f
        JOIN patients p ON p.clinic_id = f.clinic_id AND p.id = f.patient_id
        LEFT JOIN appointments a ON a.clinic_id = f.clinic_id AND a.id = f.appointment_id
        LEFT JOIN branches b ON b.clinic_id = a.clinic_id AND b.id = a.branch_id
        WHERE f.clinic_id = :clinic_id AND f.status IN ('due', 'contacted', 'booked') AND f.due_at <= now() AND p.archived_at IS NULL
          AND (a.id IS NULL OR (a.archived_at IS NULL AND b.status = 'active' AND b.archived_at IS NULL))
          AND (a.branch_id IS NULL
               OR NOT EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id)
               OR EXISTS (SELECT 1 FROM user_branch_scopes s WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id AND s.branch_id = a.branch_id))
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"]}).scalar_one()
    db.commit()
    return {"data": {"due_count": count}, "meta": {"request_id": request.state.request_id}}


@router.get("/activity")
def operations_activity(request: Request, cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "audit.read")
    cursor_values = decode_cursor(cursor, "operations-activity") if cursor else None
    if cursor and cursor_values is None:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST)
    try:
        after_created_at = datetime.fromisoformat(cursor_values["created_at"]) if cursor_values else None
        after_id = UUID(cursor_values["id"]) if cursor_values else None
    except (KeyError, TypeError, ValueError) as exc:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST) from exc
    rows = db.execute(text("""
        SELECT id, action, entity_type, entity_id, outcome, created_at
        FROM audit_events
        WHERE clinic_id = :clinic_id AND (action LIKE 'queue.%' OR action LIKE 'followup.%' OR action LIKE 'notification.%')
          AND (:after_created_at IS NULL OR created_at < :after_created_at OR (created_at = :after_created_at AND id < :after_id))
        ORDER BY created_at DESC, id DESC
        LIMIT :page_size
    """), {"clinic_id": session["clinic_id"], "after_created_at": after_created_at, "after_id": after_id, "page_size": limit + 1}).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_next and rows:
        next_cursor = encode_cursor("operations-activity", {"created_at": rows[-1]["created_at"].isoformat(), "id": str(rows[-1]["id"])})
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


@router.post("/follow-ups", status_code=status.HTTP_201_CREATED)
def follow_up_create(payload: FollowUpCreate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    branch_id = _follow_up_patient_and_appointment(db, session, payload.patient_id, payload.appointment_id)
    session = _write_authorized(db, request, session_token, "followup.manage", csrf_token, branch_id=branch_id)
    try:
        row = db.execute(text("""
            INSERT INTO follow_up_tasks (clinic_id, patient_id, appointment_id, assignee_user_id, reason, due_at, priority)
            SELECT :clinic_id, :patient_id, :appointment_id, :assignee_user_id, :reason, :due_at, :priority
            WHERE :assignee_user_id IS NULL OR EXISTS (
                SELECT 1 FROM users
                WHERE clinic_id = :clinic_id AND id = :assignee_user_id
                  AND status = 'active' AND archived_at IS NULL
            )
            RETURNING id, patient_id, appointment_id, assignee_user_id, reason, due_at, priority, status, version, created_at
        """), {"clinic_id": session["clinic_id"], **payload.model_dump()}).mappings().one_or_none()
        if row is None:
            raise _error("NOT_FOUND", "The assignee was not found.", status.HTTP_404_NOT_FOUND)
    except IntegrityError as exc:
        db.rollback()
        raise _error("NOT_FOUND", "The patient, appointment, or assignee was not found.", status.HTTP_404_NOT_FOUND) from exc
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.post("/follow-ups/{follow_up_id}/update")
def follow_up_update(follow_up_id: str, payload: FollowUpUpdate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _, follow_up = _follow_up_context(db, session_token, follow_up_id)
    session = _write_authorized(db, request, session_token, "followup.manage", csrf_token, branch_id=follow_up["branch_id"])
    if follow_up["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The follow-up changed before update.", status.HTTP_409_CONFLICT)
    if follow_up["status"] in {"completed", "closed"}:
        raise _error("INVALID_STATE", "Completed follow-ups cannot be updated.", status.HTTP_400_BAD_REQUEST)
    result = db.execute(text("""
        UPDATE follow_up_tasks
        SET reason = COALESCE(:reason, reason),
            due_at = COALESCE(:due_at, due_at),
            priority = COALESCE(:priority, priority),
            version = version + 1,
            updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :id
        RETURNING id, reason, due_at, priority, status, version, updated_at
    """), {"clinic_id": session["clinic_id"], "id": follow_up_id, "reason": payload.reason, "due_at": payload.due_at, "priority": payload.priority}).mappings().one()
    db.commit()
    return {"data": dict(result), "meta": {"request_id": request.state.request_id}}


@router.post("/follow-ups/{follow_up_id}/assign")
def follow_up_assign(follow_up_id: str, payload: FollowUpAssign, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _, follow_up = _follow_up_context(db, session_token, follow_up_id)
    session = _write_authorized(db, request, session_token, "followup.manage", csrf_token, branch_id=follow_up["branch_id"])
    if follow_up["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The follow-up changed before assignment.", status.HTTP_409_CONFLICT)
    if follow_up["status"] in {"completed", "closed"}:
        raise _error("INVALID_STATE", "Completed follow-ups cannot be assigned.", status.HTTP_400_BAD_REQUEST)
    try:
        result = db.execute(text("""
            UPDATE follow_up_tasks
            SET assignee_user_id = :assignee_user_id, version = version + 1, updated_at = now()
            WHERE clinic_id = :clinic_id AND id = :id
              AND (:assignee_user_id IS NULL OR EXISTS (
                  SELECT 1 FROM users
                  WHERE clinic_id = :clinic_id AND id = :assignee_user_id
                    AND status = 'active' AND archived_at IS NULL
              ))
            RETURNING id, assignee_user_id, status, version, updated_at
        """), {"clinic_id": session["clinic_id"], "id": follow_up_id, "assignee_user_id": payload.assignee_user_id}).mappings().one_or_none()
        if result is None:
            raise _error("NOT_FOUND", "The assignee was not found.", status.HTTP_404_NOT_FOUND)
    except IntegrityError as exc:
        db.rollback()
        raise _error("NOT_FOUND", "The assignee was not found.", status.HTTP_404_NOT_FOUND) from exc
    db.commit()
    return {"data": dict(result), "meta": {"request_id": request.state.request_id}}


@router.post("/follow-ups/{follow_up_id}/complete")
def follow_up_complete(follow_up_id: str, payload: FollowUpComplete, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _, follow_up = _follow_up_context(db, session_token, follow_up_id)
    session = _write_authorized(db, request, session_token, "followup.manage", csrf_token, branch_id=follow_up["branch_id"])
    if follow_up["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The follow-up changed before completion.", status.HTTP_409_CONFLICT)
    if follow_up["status"] in ("completed", "closed"):
        raise _error("INVALID_STATE", "This follow-up is already closed.", status.HTTP_400_BAD_REQUEST)
    result = db.execute(text("""
        UPDATE follow_up_tasks
        SET status = 'completed', outcome_note = :outcome_note, completed_at = now(), version = version + 1, updated_at = now()
        WHERE id = :id AND clinic_id = :clinic_id
        RETURNING id, status, outcome_note, completed_at, version
    """), {"id": follow_up_id, "clinic_id": session["clinic_id"], "outcome_note": payload.outcome_note}).mappings().one()
    db.commit()
    return {"data": dict(result), "meta": {"request_id": request.state.request_id}}


@router.get("/notifications")
def notification_list(request: Request, cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "notification.read")
    cursor_values = decode_cursor(cursor, "notifications") if cursor else None
    if cursor and cursor_values is None:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST)
    try:
        after_created_at = datetime.fromisoformat(cursor_values["created_at"]) if cursor_values else None
        after_id = UUID(cursor_values["id"]) if cursor_values else None
    except (KeyError, TypeError, ValueError) as exc:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST) from exc
    rows = db.execute(text("""
        SELECT id, kind, title, body, read_at, created_at
        FROM notifications
        WHERE clinic_id = :clinic_id AND user_id = :user_id
          AND (:after_created_at IS NULL OR created_at < :after_created_at OR (created_at = :after_created_at AND id < :after_id))
        ORDER BY created_at DESC, id DESC
        LIMIT :page_size
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "after_created_at": after_created_at, "after_id": after_id, "page_size": limit + 1}).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_next and rows:
        next_cursor = encode_cursor("notifications", {"created_at": rows[-1]["created_at"].isoformat(), "id": str(rows[-1]["id"])})
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


@router.post("/notifications/read")
def notification_mark_read(payload: NotificationRead, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "notification.manage", csrf_token)
    result = db.execute(text("""
        UPDATE notifications SET read_at = COALESCE(read_at, now())
        WHERE clinic_id = :clinic_id AND user_id = :user_id AND id = ANY(:notification_ids)
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "notification_ids": [str(item) for item in payload.notification_ids]})
    db.commit()
    return {"data": {"marked_read": result.rowcount}, "meta": {"request_id": request.state.request_id}}


@router.get("/notifications/push-config")
def push_config(request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    """Expose only the public VAPID identity needed to create a subscription."""
    _authorized(db, session_token, "notification.read")
    settings = get_settings()
    db.commit()
    return {"data": {"enabled": settings.push_enabled, "public_key": vapid_public_key(settings) if settings.push_enabled else None}, "meta": {"request_id": request.state.request_id}}


@router.get("/notifications/push-subscriptions")
def push_subscription_list(request: Request, cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "notification.read")
    cursor_values = decode_cursor(cursor, "push-subscriptions") if cursor else None
    if cursor and cursor_values is None:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST)
    try:
        after_created_at = datetime.fromisoformat(cursor_values["created_at"]) if cursor_values else None
        after_id = UUID(cursor_values["id"]) if cursor_values else None
    except (KeyError, TypeError, ValueError) as exc:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST) from exc
    rows = db.execute(text("""
        SELECT id, endpoint, created_at
        FROM browser_push_subscriptions
        WHERE clinic_id = :clinic_id AND user_id = :user_id AND revoked_at IS NULL
          AND (:after_created_at IS NULL OR created_at < :after_created_at OR (created_at = :after_created_at AND id < :after_id))
        ORDER BY created_at DESC, id DESC
        LIMIT :page_size
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "after_created_at": after_created_at, "after_id": after_id, "page_size": limit + 1}).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_next and rows:
        next_cursor = encode_cursor("push-subscriptions", {"created_at": rows[-1]["created_at"].isoformat(), "id": str(rows[-1]["id"])})
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


@router.post("/notifications/push-subscriptions", status_code=status.HTTP_201_CREATED)
def push_subscription_create(payload: PushSubscriptionCreate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "notification.manage", csrf_token)
    try:
        row = db.execute(text("""
            INSERT INTO browser_push_subscriptions (clinic_id, user_id, endpoint, encrypted_credentials)
            VALUES (:clinic_id, :user_id, :endpoint, :credentials)
            ON CONFLICT (endpoint) DO UPDATE
            SET clinic_id = EXCLUDED.clinic_id, user_id = EXCLUDED.user_id,
                encrypted_credentials = EXCLUDED.encrypted_credentials, revoked_at = NULL
            RETURNING id, endpoint, created_at
        """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "endpoint": str(payload.endpoint), "credentials": encrypt_field(json.dumps({"p256dh": payload.p256dh, "auth": payload.auth}))}).mappings().one()
    except Exception as exc:
        db.rollback()
        raise _error("PUSH_SUBSCRIPTION_FAILED", "The browser notification subscription could not be saved.", status.HTTP_409_CONFLICT) from exc
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="notification.push_subscribe", entity_type="browser_push_subscription", entity_id=row["id"], outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.delete("/notifications/push-subscriptions/{subscription_id}")
def push_subscription_revoke(subscription_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "notification.manage", csrf_token)
    row = db.execute(text("""
        UPDATE browser_push_subscriptions
        SET revoked_at = COALESCE(revoked_at, now())
        WHERE clinic_id = :clinic_id AND user_id = :user_id AND id = :id
        RETURNING id, revoked_at
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "id": subscription_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Push subscription not found.", status.HTTP_404_NOT_FOUND)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="notification.push_revoke", entity_type="browser_push_subscription", entity_id=subscription_id, outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}
