"""Recurring appointment series against real PostgreSQL RLS.

Covers series creation (weekly), cancelling a future series, and rescheduling a
series by a time delta. Auto-skips without the integration DB URLs.
"""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session as OrmSession

from app.db.tenant import set_tenant_context
from app.modules.appointments import routes as appointment_routes
from app.modules.appointments.schemas import (
    AppointmentRescheduleRequest,
    AppointmentTransitionRequest,
    InternalBookingRequest,
)


pytestmark = pytest.mark.integration


def _engines():
    admin_url = os.getenv("TEST_ADMIN_DATABASE_URL")
    runtime_url = os.getenv("TEST_DATABASE_URL")
    if not admin_url or not runtime_url:
        pytest.skip("PostgreSQL integration URLs are not configured")
    return create_engine(admin_url), create_engine(runtime_url, connect_args={"cursor_factory": psycopg.ClientCursor})


@pytest.fixture
def bookable(monkeypatch):
    admin, runtime = _engines()
    ids = {k: uuid4() for k in ("clinic", "user", "branch", "service", "doctor")}
    try:
        with admin.begin() as c:
            p = {**ids, "slug": f"series-{ids['clinic']}", "email": f"series-{ids['user']}@example.test"}
            c.execute(text("INSERT INTO clinics (id, name, slug) VALUES (:clinic, 'Series Clinic', :slug)"), p)
            c.execute(text("INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash) VALUES (:user, :clinic, :email, 'Staff', 'unused')"), p)
            c.execute(text("INSERT INTO branches (id, clinic_id, code, name, status, timezone) VALUES (:branch, :clinic, 'SRS', 'Series Branch', 'active', 'UTC')"), p)
            for weekday in range(7):
                c.execute(text("INSERT INTO branch_hours (clinic_id, branch_id, weekday, opens_at, closes_at, is_closed) VALUES (:clinic, :branch, :wd, '00:00', '23:59', false)"), {**p, "wd": weekday})
            c.execute(text("INSERT INTO services (id, clinic_id, name, duration_minutes, status) VALUES (:service, :clinic, 'Consult', 30, 'active')"), p)
            c.execute(text("INSERT INTO branch_services (clinic_id, branch_id, service_id) VALUES (:clinic, :branch, :service)"), p)
            c.execute(text("INSERT INTO doctor_profiles (id, clinic_id, public_name, status) VALUES (:doctor, :clinic, 'Dr Series', 'active')"), p)
            c.execute(text("INSERT INTO branch_doctors (clinic_id, branch_id, doctor_id) VALUES (:clinic, :branch, :doctor)"), p)
            c.execute(text("INSERT INTO doctor_services (clinic_id, doctor_id, service_id) VALUES (:clinic, :doctor, :service)"), p)

        session = OrmSession(bind=runtime)
        monkeypatch.setattr(appointment_routes, "_staff_authorized", lambda db, token, permission, branch_id=None: (set_tenant_context(db, ids["clinic"], ids["user"]), {"clinic_id": ids["clinic"], "user_id": ids["user"]})[1])
        monkeypatch.setattr(appointment_routes, "_csrf", lambda *a, **k: None)
        monkeypatch.setattr(appointment_routes, "_session_or_401", lambda db, token: {"clinic_id": ids["clinic"], "user_id": ids["user"]})
        yield session, ids
        session.close()
    finally:
        with admin.begin() as c:
            for table in ("booking_management_tokens", "appointment_history", "appointments",
                          "appointment_token_sequences", "patients", "doctor_services",
                          "branch_doctors", "doctor_profiles", "branch_services", "branch_hours",
                          "services", "branches", "users"):
                c.execute(text(f"DELETE FROM {table} WHERE clinic_id = :c"), {"c": ids["clinic"]})
            c.execute(text("DELETE FROM clinics WHERE id = :c"), {"c": ids["clinic"]})
        admin.dispose()
        runtime.dispose()


def _series(session, ids, *, recurrence="weekly", count=3):
    slot = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    payload = InternalBookingRequest(branch_id=ids["branch"], doctor_id=ids["doctor"], service_id=ids["service"],
                                     starts_at=slot, full_name="Series Patient", phone="+923001234567",
                                     recurrence=recurrence, recurrence_count=count)
    req = SimpleNamespace(state=SimpleNamespace(request_id=str(uuid4())))
    return appointment_routes.create_internal_booking(payload, req, db=session, session_token="x", csrf_token="x", idempotency_key=f"idem-{uuid4()}")["data"]


def _rows(session, clinic_id, series_id):
    set_tenant_context(session, clinic_id, clinic_id)
    return session.execute(text("SELECT id, starts_at, status, recurrence_rule, series_id, blocks_time FROM appointments WHERE clinic_id = :c AND series_id = :s ORDER BY starts_at"), {"c": clinic_id, "s": series_id}).mappings().all()


def test_weekly_series_creates_all_occurrences(bookable):
    session, ids = bookable
    result = _series(session, ids, count=3)
    assert result["occurrences"] == 3 and len(result["references"]) == 3
    rows = _rows(session, ids["clinic"], result["series_id"])
    assert len(rows) == 3
    assert all(row["recurrence_rule"] == "weekly" and row["status"] == "confirmed" for row in rows)
    assert [row["starts_at"] - rows[0]["starts_at"] for row in rows] == [timedelta(0), timedelta(days=7), timedelta(days=14)]


def test_cancel_series_scope_cancels_future_occurrences(bookable):
    session, ids = bookable
    result = _series(session, ids, count=3)
    rows = _rows(session, ids["clinic"], result["series_id"])
    req = SimpleNamespace(state=SimpleNamespace(request_id=str(uuid4())))
    payload = AppointmentTransitionRequest(to_status="cancelled", expected_version=1, reason_code="staff_request", scope="series")
    response = appointment_routes.appointment_transition(rows[0]["id"], payload, req, db=session, session_token="x", csrf_token="x")["data"]
    assert response["status"] == "cancelled" and response["series_cancelled"] == 2
    after = _rows(session, ids["clinic"], result["series_id"])
    assert all(row["status"] == "cancelled" and row["blocks_time"] is False for row in after)


def test_reschedule_series_scope_shifts_future_occurrences(bookable):
    session, ids = bookable
    result = _series(session, ids, count=3)
    rows = _rows(session, ids["clinic"], result["series_id"])
    target = rows[0]["starts_at"] + timedelta(days=1, hours=2)
    req = SimpleNamespace(state=SimpleNamespace(request_id=str(uuid4())))
    payload = AppointmentRescheduleRequest(starts_at=target, expected_version=1, reason="Series shift", scope="series")
    response = appointment_routes.appointment_reschedule(rows[0]["id"], payload, req, db=session, session_token="x", csrf_token="x")["data"]
    assert response["rescheduled_count"] == 3
    assert response["replacement"]["starts_at"] == target
    set_tenant_context(session, ids["clinic"], ids["clinic"])
    all_rows = session.execute(text("SELECT starts_at, status, series_id FROM appointments WHERE clinic_id = :c AND series_id = :s ORDER BY starts_at"), {"c": ids["clinic"], "s": result["series_id"]}).mappings().all()
    active = [row for row in all_rows if row["status"] not in ("rescheduled", "cancelled")]
    assert len(active) == 3 and len(all_rows) == 6
    assert [row["starts_at"] - active[0]["starts_at"] for row in active] == [timedelta(0), timedelta(days=7), timedelta(days=14)]
