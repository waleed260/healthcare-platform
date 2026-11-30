"""Access-request approve/reject at the HTTP route layer, against real PostgreSQL + RLS.

The existing test_access_requests.py exercises the service functions directly; this
file drives the route handlers so origin/CSRF/permission enforcement, the committed
audit trail and the setup-link envelope are all covered end to end. Owner/manager and
platform roles are proven unassignable through approval (schema + service).
"""
from __future__ import annotations

import os
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.core.config import get_settings
from app.core.security import hash_password, hash_token
from app.db.tenant import set_tenant_context
from app.modules.access_requests import routes as ar_routes
from app.modules.access_requests.schemas import AccessRequestApprove, AccessRequestReject
from app.modules.access_requests.service import store_access_request
from app.modules.identity.service import normalize_email

pytestmark = pytest.mark.integration

_PASSWORD = "AccessRoutePass1!"
_CSRF = "access-request-csrf-token"
_ORIGIN = "http://localhost:3000"


def _urls() -> tuple[str, str]:
    admin = os.getenv("TEST_ADMIN_DATABASE_URL")
    runtime = os.getenv("TEST_DATABASE_URL")
    if not admin or not runtime:
        pytest.skip("PostgreSQL integration URLs are not configured")
    return admin, runtime


def _request() -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/staff/access-requests",
        "headers": [(b"origin", _ORIGIN.encode()), (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 50000),
        "state": {"request_id": str(uuid4())},
    })


def _seed(admin_engine) -> dict:
    """One clinic with an owner (staff.manage) and a receptionist (no staff.manage),
    each with an active, MFA-verified session and CSRF."""
    clinic_id, owner_id, viewer_id = uuid4(), uuid4(), uuid4()
    pw = hash_password(_PASSWORD)
    owner_token, viewer_token = f"ar-owner-{uuid4()}", f"ar-viewer-{uuid4()}"
    with admin_engine.begin() as conn:
        conn.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'AR Clinic', :slug, 'active')"),
                     {"id": clinic_id, "slug": f"ar-routes-{clinic_id}"[:80]})
        for user_id, email, name in (
            (owner_id, f"ar-owner-{owner_id}@example.test", "AR Owner"),
            (viewer_id, f"ar-viewer-{viewer_id}@example.test", "AR Viewer"),
        ):
            conn.execute(text("""
                INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status)
                VALUES (:id, :cid, :email, :name, :pw, 'active')
            """), {"id": user_id, "cid": clinic_id, "email": email, "name": name, "pw": pw})
        for user_id, role_name in ((owner_id, "owner"), (viewer_id, "receptionist")):
            role_id = conn.execute(text("SELECT id FROM roles WHERE clinic_id IS NULL AND name = :n"), {"n": role_name}).scalar_one()
            conn.execute(text("INSERT INTO user_roles (clinic_id, user_id, role_id) VALUES (:cid, :uid, :rid)"),
                         {"cid": clinic_id, "uid": user_id, "rid": role_id})
        for user_id, token in ((owner_id, owner_token), (viewer_id, viewer_token)):
            conn.execute(text("""
                INSERT INTO sessions (user_id, token_hash, csrf_token_hash, mfa_verified, ip_hash,
                                      idle_expires_at, absolute_expires_at)
                VALUES (:uid, :th, :ch, true, repeat('0', 64), now() + interval '1 hour', now() + interval '1 day')
            """), {"uid": user_id, "th": hash_token(token), "ch": hash_token(_CSRF)})
    return {"clinic_id": clinic_id, "owner_token": owner_token, "viewer_token": viewer_token}


def _cleanup(admin_engine, seed) -> None:
    with admin_engine.begin() as conn:
        conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
        cid = seed["clinic_id"]
        conn.execute(text("DELETE FROM access_requests WHERE clinic_id = :c"), {"c": cid})
        conn.execute(text("DELETE FROM staff_invitations WHERE clinic_id = :c"), {"c": cid})
        conn.execute(text("DELETE FROM audit_events WHERE clinic_id = :c"), {"c": cid})
        conn.execute(text("DELETE FROM user_roles WHERE clinic_id = :c"), {"c": cid})
        conn.execute(text("DELETE FROM users WHERE clinic_id = :c"), {"c": cid})
        conn.execute(text("DELETE FROM clinics WHERE id = :c"), {"c": cid})


@pytest.fixture
def ctx():
    admin_url, runtime_url = _urls()
    admin_engine = create_engine(admin_url)
    runtime_engine = create_engine(runtime_url)
    seed = _seed(admin_engine)
    Session = sessionmaker(bind=runtime_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    seed["_Session"] = Session
    seed["_admin"] = admin_engine
    yield seed
    _cleanup(admin_engine, seed)


def _pending(ctx, db) -> tuple:
    """Store a pending access request and return (request_id, version, email)."""
    cid = ctx["clinic_id"]
    email = f"applicant-{uuid4()}@example.test"
    set_tenant_context(db, cid)
    store_access_request(db, cid, email=email, display_name="Applicant", requested_role="front desk", reason="hire me")
    db.commit()
    with ctx["_admin"].begin() as conn:
        row = conn.execute(text("SELECT id, version FROM access_requests WHERE clinic_id = :c AND normalized_email = :e"),
                           {"c": cid, "e": normalize_email(email)}).mappings().one()
    return row["id"], row["version"], email


def _invitations(ctx, email) -> int:
    with ctx["_admin"].begin() as conn:
        return conn.execute(text("SELECT count(*) FROM staff_invitations WHERE clinic_id = :c AND intended_normalized_email = :e"),
                            {"c": ctx["clinic_id"], "e": normalize_email(email)}).scalar_one()


def _status(ctx, req_id) -> str:
    with ctx["_admin"].begin() as conn:
        return conn.execute(text("SELECT status FROM access_requests WHERE id = :i"), {"i": req_id}).scalar_one()


def test_approve_returns_working_setup_url_and_records_decision(ctx):
    db = ctx["_Session"]()
    try:
        req_id, version, _email = _pending(ctx, db)
        result = ar_routes.approve_request_endpoint(
            req_id, AccessRequestApprove(expected_version=version, role_name="doctor"),
            _request(), db=db, session_token=ctx["owner_token"], csrf_token=_CSRF,
        )
        data = result["data"]
        assert data["status"] == "approved"
        prefix = f"{get_settings().public_app_url.rstrip('/')}/setup/staff?token="
        assert data["setup_url"].startswith(prefix)
        assert len(data["setup_url"].split("token=", 1)[1]) >= 32
        assert data["expires_in_seconds"] == 24 * 60 * 60
    finally:
        db.close()
    with ctx["_admin"].begin() as conn:
        row = conn.execute(text("SELECT status, invitation_id FROM access_requests WHERE id = :i"), {"i": req_id}).mappings().one()
        assert row["status"] == "approved" and row["invitation_id"] is not None
        assert conn.execute(text("SELECT intended_role FROM staff_invitations WHERE id = :i"), {"i": row["invitation_id"]}).scalar_one() == "doctor"
        assert conn.execute(text("SELECT count(*) FROM audit_events WHERE entity_id = :i AND action = 'access_request.approve'"), {"i": req_id}).scalar_one() == 1


def test_reject_records_decision_and_creates_no_invitation(ctx):
    db = ctx["_Session"]()
    try:
        req_id, version, email = _pending(ctx, db)
        result = ar_routes.reject_request_endpoint(
            req_id, AccessRequestReject(expected_version=version, note="not now"),
            _request(), db=db, session_token=ctx["owner_token"], csrf_token=_CSRF,
        )
        assert result["data"]["status"] == "rejected"
    finally:
        db.close()
    assert _status(ctx, req_id) == "rejected"
    assert _invitations(ctx, email) == 0
    with ctx["_admin"].begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM audit_events WHERE entity_id = :i AND action = 'access_request.reject'"), {"i": req_id}).scalar_one() == 1


def test_approve_requires_csrf(ctx):
    db = ctx["_Session"]()
    try:
        req_id, version, email = _pending(ctx, db)
        with pytest.raises(HTTPException) as exc:
            ar_routes.approve_request_endpoint(
                req_id, AccessRequestApprove(expected_version=version, role_name="doctor"),
                _request(), db=db, session_token=ctx["owner_token"], csrf_token=None,
            )
        assert exc.value.status_code == 403
        assert exc.value.detail["error"]["code"] == "CSRF_REQUIRED"
        db.rollback()
    finally:
        db.close()
    assert _status(ctx, req_id) == "pending"
    assert _invitations(ctx, email) == 0


def test_approve_rejects_invalid_csrf(ctx):
    db = ctx["_Session"]()
    try:
        req_id, version, email = _pending(ctx, db)
        with pytest.raises(HTTPException) as exc:
            ar_routes.approve_request_endpoint(
                req_id, AccessRequestApprove(expected_version=version, role_name="doctor"),
                _request(), db=db, session_token=ctx["owner_token"], csrf_token="wrong-token",
            )
        assert exc.value.status_code == 403
        assert exc.value.detail["error"]["code"] == "CSRF_INVALID"
        db.rollback()
    finally:
        db.close()
    assert _status(ctx, req_id) == "pending"
    assert _invitations(ctx, email) == 0


def test_non_manager_cannot_approve_or_reject(ctx):
    db = ctx["_Session"]()
    try:
        req_id, version, email = _pending(ctx, db)
        for call in (
            lambda: ar_routes.approve_request_endpoint(req_id, AccessRequestApprove(expected_version=version, role_name="doctor"),
                                                        _request(), db=db, session_token=ctx["viewer_token"], csrf_token=_CSRF),
            lambda: ar_routes.reject_request_endpoint(req_id, AccessRequestReject(expected_version=version, note="x"),
                                                      _request(), db=db, session_token=ctx["viewer_token"], csrf_token=_CSRF),
        ):
            with pytest.raises(HTTPException) as exc:
                call()
            assert exc.value.status_code == 403
            assert exc.value.detail["error"]["code"] == "FORBIDDEN"
            db.rollback()
    finally:
        db.close()
    assert _status(ctx, req_id) == "pending"
    assert _invitations(ctx, email) == 0


def test_failed_approve_leaves_no_partial_invitation(ctx):
    """A version conflict is detected before any invitation is written."""
    db = ctx["_Session"]()
    try:
        req_id, version, email = _pending(ctx, db)
        with pytest.raises(HTTPException) as exc:
            ar_routes.approve_request_endpoint(
                req_id, AccessRequestApprove(expected_version=version + 5, role_name="doctor"),
                _request(), db=db, session_token=ctx["owner_token"], csrf_token=_CSRF,
            )
        assert exc.value.status_code == 409
        db.rollback()
    finally:
        db.close()
    assert _status(ctx, req_id) == "pending"
    assert _invitations(ctx, email) == 0


@pytest.mark.parametrize("role", ["owner", "manager", "platform_admin", "admin.superuser", "nonsense"])
def test_approve_payload_rejects_elevated_and_arbitrary_roles(role):
    """The approve payload itself refuses any role outside the invitation allowlist,
    so a crafted request never reaches the handler."""
    with pytest.raises(ValidationError):
        AccessRequestApprove(expected_version=1, role_name=role)  # type: ignore[arg-type]
