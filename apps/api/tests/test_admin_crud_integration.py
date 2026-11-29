"""PostgreSQL evidence for the console's edit/delete actions.

Runs each new write route against the real runtime role (RLS on), commits, then
reads the row back from a *fresh* connection so persistence is proven rather
than inferred from the HTTP-shaped return value.
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.db.tenant import set_platform_context
from app.modules.governance import admin_routes
from app.modules.governance.schemas import AnnouncementCreate, AnnouncementUpdate, ClinicLifecycleUpdate, PlatformClinicUpdate
from app.modules.signup import routes as signup_routes

pytestmark = pytest.mark.integration


def _database_urls() -> tuple[str, str]:
    admin_url = os.getenv("TEST_ADMIN_DATABASE_URL")
    runtime_url = os.getenv("TEST_DATABASE_URL")
    if not admin_url or not runtime_url:
        pytest.skip("PostgreSQL integration URLs are not configured")
    return admin_url, runtime_url


def _request() -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(request_id=str(uuid4())))


def _engines():
    admin_url, runtime_url = _database_urls()
    admin = create_engine(admin_url)
    runtime = create_engine(runtime_url, connect_args={"cursor_factory": psycopg.ClientCursor})
    return admin, runtime, sessionmaker(bind=runtime, autoflush=False, autocommit=False, expire_on_commit=False)


def _fake_write(actor_id):
    def write(db, *args, **kwargs):
        set_platform_context(db, actor_id)
        return {"user_id": actor_id, "clinic_id": None}
    return write


def _fake_platform(actor_id):
    return _fake_write(actor_id)


def test_clinic_edit_archive_and_restore_persist(monkeypatch) -> None:
    admin, runtime, factory = _engines()
    clinic_id, actor_id = uuid4(), uuid4()
    slug = f"synthetic-tenant-{clinic_id.hex[:8]}"
    with admin.begin() as connection:
        connection.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Synthetic Tenant', :slug, 'active')"), {"id": clinic_id, "slug": slug})
    monkeypatch.setattr(admin_routes, "_write", _fake_write(actor_id))
    monkeypatch.setattr(admin_routes, "_platform", _fake_platform(actor_id))

    session = factory()
    try:
        edited = admin_routes.clinic_update(clinic_id, PlatformClinicUpdate(name="Synthetic Tenant Renamed", timezone="Asia/Karachi", locale="en", expected_version=1), _request(), session, "session", "csrf")["data"]
        assert edited["version"] == 2
        with runtime.connect() as fresh:
            stored = fresh.execute(text("SELECT name, timezone, locale, version FROM clinics WHERE id = :id"), {"id": clinic_id}).mappings().one()
        assert (stored["name"], stored["timezone"], stored["locale"], stored["version"]) == ("Synthetic Tenant Renamed", "Asia/Karachi", "en", 2)

        admin_routes.clinic_lifecycle(clinic_id, ClinicLifecycleUpdate(action="archive", reason="Client contract ended", expected_version=2), _request(), session, "session", "csrf")
        with runtime.connect() as fresh:
            archived = fresh.execute(text("SELECT status, archived_at FROM clinics WHERE id = :id"), {"id": clinic_id}).mappings().one()
        assert archived["status"] == "suspended" and archived["archived_at"] is not None

        active_ids = [row["id"] for row in admin_routes.clinics_list(_request(), None, 100, False, session, "session")["data"]]
        archived_ids = [row["id"] for row in admin_routes.clinics_list(_request(), None, 100, True, session, "session")["data"]]
        assert clinic_id not in active_ids, "an archived clinic must leave the tenant list"
        assert clinic_id in archived_ids

        admin_routes.clinic_lifecycle(clinic_id, ClinicLifecycleUpdate(action="restore", reason="Client contract renewed", expected_version=3), _request(), session, "session", "csrf")
        with runtime.connect() as fresh:
            restored = fresh.execute(text("SELECT status, archived_at FROM clinics WHERE id = :id"), {"id": clinic_id}).mappings().one()
        assert restored["status"] == "active" and restored["archived_at"] is None
    finally:
        session.close()
        with admin.begin() as connection:
            connection.execute(text("DELETE FROM clinics WHERE id = :id"), {"id": clinic_id})


def test_announcement_create_edit_and_delete_persist(monkeypatch) -> None:
    admin, runtime, factory = _engines()
    actor_id = uuid4()
    monkeypatch.setattr(admin_routes, "_write", _fake_write(actor_id))

    session = factory()
    try:
        created = admin_routes.announcement_create(AnnouncementCreate(title="Synthetic maintenance", body="Window announced", severity="info"), _request(), session, "session", "csrf")["data"]
        admin_routes.announcement_update(created["id"], AnnouncementUpdate(title="Synthetic maintenance (moved)", body="Window moved by one hour", severity="warning"), _request(), session, "session", "csrf")
        with runtime.connect() as fresh:
            stored = fresh.execute(text("SELECT title, body, severity FROM system_announcements WHERE id = :id"), {"id": created["id"]}).mappings().one()
        assert (stored["title"], stored["severity"]) == ("Synthetic maintenance (moved)", "warning")

        admin_routes.announcement_delete(created["id"], _request(), session, "session", "csrf")
        with runtime.connect() as fresh:
            assert fresh.execute(text("SELECT 1 FROM system_announcements WHERE id = :id"), {"id": created["id"]}).scalar_one_or_none() is None
    finally:
        session.close()
        with admin.begin() as connection:
            connection.execute(text("DELETE FROM system_announcements WHERE title LIKE 'Synthetic maintenance%'"))


def test_plan_delete_refuses_subscribed_plan_and_cascades_limits(monkeypatch) -> None:
    admin, runtime, factory = _engines()
    plan_id, clinic_id, actor_id = uuid4(), uuid4(), uuid4()
    code = f"syn-plan-{plan_id.hex[:8]}"
    with admin.begin() as connection:
        connection.execute(text("INSERT INTO plans (id, code, name, active) VALUES (:id, :code, 'Synthetic Plan', true)"), {"id": plan_id, "code": code})
        connection.execute(text("INSERT INTO feature_limits (plan_id, feature_code, limit_value) VALUES (:id, 'patients.max', 50)"), {"id": plan_id})
        connection.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Synthetic Subscriber', :slug, 'active')"), {"id": clinic_id, "slug": f"syn-sub-{clinic_id.hex[:8]}"})
        connection.execute(text("INSERT INTO clinic_subscriptions (clinic_id, plan_id, status) VALUES (:clinic_id, :plan_id, 'active')"), {"clinic_id": clinic_id, "plan_id": plan_id})
    monkeypatch.setattr(admin_routes, "_write", _fake_write(actor_id))

    session = factory()
    try:
        with pytest.raises(Exception) as refused:
            admin_routes.plan_delete(plan_id, _request(), session, "session", "csrf")
        assert getattr(refused.value, "status_code", None) == 409
        with runtime.connect() as fresh:
            assert fresh.execute(text("SELECT 1 FROM plans WHERE id = :id"), {"id": plan_id}).scalar_one_or_none() == 1

        with admin.begin() as connection:
            connection.execute(text("DELETE FROM clinic_subscriptions WHERE clinic_id = :id"), {"id": clinic_id})
        admin_routes.plan_delete(plan_id, _request(), session, "session", "csrf")
        with runtime.connect() as fresh:
            assert fresh.execute(text("SELECT 1 FROM plans WHERE id = :id"), {"id": plan_id}).scalar_one_or_none() is None
            assert fresh.execute(text("SELECT count(*) FROM feature_limits WHERE plan_id = :id"), {"id": plan_id}).scalar_one() == 0
    finally:
        session.close()
        with admin.begin() as connection:
            connection.execute(text("DELETE FROM clinic_subscriptions WHERE clinic_id = :id"), {"id": clinic_id})
            connection.execute(text("DELETE FROM plans WHERE id = :id"), {"id": plan_id})
            connection.execute(text("DELETE FROM clinics WHERE id = :id"), {"id": clinic_id})


def test_signup_request_delete_only_for_decided_requests(monkeypatch) -> None:
    admin, runtime, factory = _engines()
    actor_id = uuid4()
    pending_id, rejected_id = uuid4(), uuid4()
    with admin.begin() as connection:
        for row_id, status in ((pending_id, "pending"), (rejected_id, "rejected")):
            connection.execute(text("""
                INSERT INTO signup_requests (id, public_reference, clinic_name, owner_name, normalized_email, status)
                VALUES (:id, :reference, 'Synthetic Signup', 'Synthetic Owner', :email, :status)
            """), {"id": row_id, "reference": f"ref-{row_id.hex}", "email": f"signup-{row_id.hex[:8]}@example.test", "status": status})
    monkeypatch.setattr(signup_routes, "_write", _fake_write(actor_id))

    session = factory()
    try:
        with pytest.raises(Exception) as refused:
            signup_routes.delete_request(pending_id, _request(), session, "session", "csrf")
        assert getattr(refused.value, "status_code", None) == 409

        signup_routes.delete_request(rejected_id, _request(), session, "session", "csrf")
        with runtime.connect() as fresh:
            assert fresh.execute(text("SELECT 1 FROM signup_requests WHERE id = :id"), {"id": rejected_id}).scalar_one_or_none() is None
            assert fresh.execute(text("SELECT 1 FROM signup_requests WHERE id = :id"), {"id": pending_id}).scalar_one_or_none() == 1
    finally:
        session.close()
        with admin.begin() as connection:
            connection.execute(text("DELETE FROM signup_requests WHERE id IN (:pending_id, :rejected_id)"), {"pending_id": pending_id, "rejected_id": rejected_id})
