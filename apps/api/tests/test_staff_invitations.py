"""Staff invitation flow against real PostgreSQL + RLS.

Proves the claims the console depends on: the setup link is built from the configured
app origin, the chosen role is what gets assigned on acceptance, elevated/system roles
cannot be requested through the invitation form, CSRF and staff.manage are enforced,
only the token hash is persisted, duplicate pending invites are refused, reissue
revokes the old link, and a link works exactly once before its 24-hour expiry.
"""
from __future__ import annotations

import os
from datetime import timedelta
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
from app.modules.identity.service import TokenError, consume_staff_invitation
from app.modules.staff import routes as staff_routes
from app.modules.staff.schemas import StaffInvitationCreate

pytestmark = pytest.mark.integration

_PASSWORD = "StaffInvitePass1!"
_CSRF = "staff-invite-csrf-token"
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
        "path": "/api/v1/staff/invitations",
        "headers": [(b"origin", _ORIGIN.encode()), (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 50000),
        "state": {"request_id": str(uuid4())},
    })


def _seed(admin_engine) -> dict:
    """One clinic with an owner (staff.manage) and a receptionist (no staff.manage)."""
    clinic_id, owner_id, viewer_id = uuid4(), uuid4(), uuid4()
    password_hash = hash_password(_PASSWORD)
    owner_token, viewer_token = f"owner-session-{uuid4()}", f"viewer-session-{uuid4()}"
    with admin_engine.begin() as connection:
        connection.execute(
            text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Invite Clinic', :slug, 'active')"),
            {"id": clinic_id, "slug": f"invite-{clinic_id}"[:80]},
        )
        for user_id, email, name in (
            (owner_id, f"owner-{owner_id}@example.test", "Invite Owner"),
            (viewer_id, f"viewer-{viewer_id}@example.test", "Invite Viewer"),
        ):
            connection.execute(text("""
                INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status)
                VALUES (:id, :clinic_id, :email, :name, :pw, 'active')
            """), {"id": user_id, "clinic_id": clinic_id, "email": email, "name": name, "pw": password_hash})
        for user_id, role_name in ((owner_id, "owner"), (viewer_id, "receptionist")):
            role_id = connection.execute(
                text("SELECT id FROM roles WHERE clinic_id IS NULL AND name = :name"), {"name": role_name}
            ).scalar_one()
            connection.execute(
                text("INSERT INTO user_roles (clinic_id, user_id, role_id) VALUES (:cid, :uid, :rid)"),
                {"cid": clinic_id, "uid": user_id, "rid": role_id},
            )
        for user_id, token in ((owner_id, owner_token), (viewer_id, viewer_token)):
            connection.execute(text("""
                INSERT INTO sessions (user_id, token_hash, csrf_token_hash, mfa_verified, ip_hash,
                                      idle_expires_at, absolute_expires_at)
                VALUES (:user_id, :token_hash, :csrf_hash, true, repeat('0', 64), now() + interval '1 hour', now() + interval '1 day')
            """), {"user_id": user_id, "token_hash": hash_token(token), "csrf_hash": hash_token(_CSRF)})
    return {
        "clinic_id": clinic_id,
        "owner_id": owner_id,
        "owner_token": owner_token,
        "viewer_token": viewer_token,
    }


def _runtime_session(runtime_url: str):
    engine = create_engine(runtime_url)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)()


def _cleanup(admin_engine, seed) -> None:
    """Remove only the clinic this test created (users cascade-delete their sessions)."""
    with admin_engine.begin() as connection:
        # Owner-lifecycle triggers reject the deletes in any other order; this test
        # removes a synthetic clinic only, using the same pattern as test_access_requests.
        connection.execute(text("SET LOCAL session_replication_role = 'replica'"))
        connection.execute(text("DELETE FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]})
        connection.execute(text("DELETE FROM audit_events WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]})
        connection.execute(text("DELETE FROM user_roles WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]})
        connection.execute(text("DELETE FROM users WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]})
        connection.execute(text("DELETE FROM clinics WHERE id = :cid"), {"cid": seed["clinic_id"]})


def _invite(db, seed, email="new.staff@example.test", role="receptionist", token=None, csrf=_CSRF):
    return staff_routes.create_invitation(
        StaffInvitationCreate(email=email, role_name=role),
        _request(),
        db=db,
        session_token=token or seed["owner_token"],
        csrf_token=csrf,
    )["data"]


def test_creates_invitation_with_role_origin_and_hashed_token() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        data = _invite(db, seed, email="  Dr.Who@Example.Test ", role="doctor")

        expected_prefix = f"{get_settings().public_app_url.rstrip('/')}/setup/staff?token="
        assert data["setup_url"].startswith(expected_prefix)
        assert data["email"] == "dr.who@example.test"
        assert data["role_name"] == "doctor"
        assert data["expires_in_seconds"] == 24 * 60 * 60
        token = data["setup_url"].split("token=", 1)[1]
        assert len(token) >= 32

        row = db.execute(text("""
            SELECT intended_normalized_email, intended_role, token_hash,
                   expires_at - now() AS ttl, consumed_at, revoked_at
            FROM staff_invitations WHERE clinic_id = :clinic_id
        """), {"clinic_id": seed["clinic_id"]}).mappings().one()
        assert row["intended_normalized_email"] == "dr.who@example.test"
        assert row["intended_role"] == "doctor"
        assert row["token_hash"].strip() == hash_token(token)
        assert token != row["token_hash"].strip(), "the raw token must never be stored"
        assert row["consumed_at"] is None and row["revoked_at"] is None
        assert timedelta(hours=23) < row["ttl"] < timedelta(hours=25)

        # Consuming the link assigns exactly the invited role and works once.
        user_id = consume_staff_invitation(db, token, _PASSWORD, "Dr Who")
        db.commit()
        set_tenant_context(db, seed["clinic_id"])
        assigned = db.execute(text("""
            SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id
            WHERE ur.clinic_id = :clinic_id AND ur.user_id = :user_id
        """), {"clinic_id": seed["clinic_id"], "user_id": user_id}).scalar_one()
        assert assigned == "doctor"
        with pytest.raises(TokenError):
            consume_staff_invitation(db, token, _PASSWORD, "Dr Who Again")
    finally:
        db.close()
        _cleanup(admin, seed)


def test_elevated_and_unknown_roles_cannot_be_requested() -> None:
    for role in ("owner", "manager", "superuser"):
        with pytest.raises(ValidationError):
            StaffInvitationCreate(email="someone@example.test", role_name=role)  # type: ignore[arg-type]


def test_csrf_and_permission_are_enforced() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        with pytest.raises(HTTPException) as bad_csrf:
            _invite(db, seed, csrf="not-the-csrf-token")
        assert bad_csrf.value.status_code == 403
        assert bad_csrf.value.detail["error"]["code"] == "CSRF_INVALID"

        with pytest.raises(HTTPException) as forbidden:
            _invite(db, seed, token=seed["viewer_token"])
        assert forbidden.value.status_code == 403
        assert forbidden.value.detail["error"]["code"] == "FORBIDDEN"

        pending = db.execute(text("SELECT COUNT(*) FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).scalar_one()
        assert pending == 0, "a rejected request must not leave an invitation behind"
    finally:
        db.close()
        _cleanup(admin, seed)


def test_duplicate_pending_invitation_is_refused() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        _invite(db, seed, email="twice@example.test")
        db.commit()
        with pytest.raises(HTTPException) as conflict:
            _invite(db, seed, email="TWICE@example.test")
        assert conflict.value.status_code == 409
        assert conflict.value.detail["error"]["code"] == "CONFLICT"
        count = db.execute(text("SELECT COUNT(*) FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).scalar_one()
        assert count == 1
    finally:
        db.close()
        _cleanup(admin, seed)


def test_expired_invitation_cannot_be_consumed() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        data = _invite(db, seed, email="late@example.test")
        db.commit()
        set_tenant_context(db, seed["clinic_id"])
        db.execute(text("UPDATE staff_invitations SET expires_at = now() - interval '1 minute' WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]})
        with pytest.raises(TokenError):
            consume_staff_invitation(db, data["setup_url"].split("token=", 1)[1], _PASSWORD, "Late Comer")
    finally:
        db.close()
        _cleanup(admin, seed)


def test_reissue_revokes_the_previous_link() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        first = _invite(db, seed, email="replace@example.test")
        db.commit()
        set_tenant_context(db, seed["clinic_id"])
        invitation_id = db.execute(text("SELECT id FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).scalar_one()

        second = staff_routes.reissue_invitation(
            invitation_id, _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF
        )["data"]
        db.commit()

        assert second["email"] == "replace@example.test"
        old_token = first["setup_url"].split("token=", 1)[1]
        new_token = second["setup_url"].split("token=", 1)[1]
        assert old_token != new_token

        rows = db.execute(text("""
            SELECT id, revoked_at FROM staff_invitations
            WHERE clinic_id = :cid ORDER BY created_at
        """), {"cid": seed["clinic_id"]}).mappings().all()
        assert len(rows) == 2
        assert rows[0]["revoked_at"] is not None

        with pytest.raises(TokenError):
            consume_staff_invitation(db, old_token, _PASSWORD, "Replacement Person")
        user_id = consume_staff_invitation(db, new_token, _PASSWORD, "Replacement Person")
        db.commit()
        assert db.execute(text("SELECT COUNT(*) FROM users WHERE id = :id"), {"id": user_id}).scalar_one() == 1
    finally:
        db.close()
        _cleanup(admin, seed)


def test_reissue_requires_manage_and_csrf() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        _invite(db, seed, email="guard@example.test")
        db.commit()
        set_tenant_context(db, seed["clinic_id"])
        invitation_id = db.execute(text("SELECT id FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).scalar_one()

        with pytest.raises(HTTPException) as bad_csrf:
            staff_routes.reissue_invitation(invitation_id, _request(), db=db, session_token=seed["owner_token"], csrf_token="not-the-csrf-token")
        assert bad_csrf.value.status_code == 403 and bad_csrf.value.detail["error"]["code"] == "CSRF_INVALID"

        with pytest.raises(HTTPException) as forbidden:
            staff_routes.reissue_invitation(invitation_id, _request(), db=db, session_token=seed["viewer_token"], csrf_token=_CSRF)
        assert forbidden.value.status_code == 403 and forbidden.value.detail["error"]["code"] == "FORBIDDEN"

        # Neither rejected call issued a replacement or revoked the live link.
        rows = db.execute(text("SELECT revoked_at FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).mappings().all()
        assert len(rows) == 1 and rows[0]["revoked_at"] is None
    finally:
        db.close()
        _cleanup(admin, seed)


def test_reissue_rejects_a_consumed_invitation() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        data = _invite(db, seed, email="done@example.test")
        db.commit()
        set_tenant_context(db, seed["clinic_id"])
        invitation_id = db.execute(text("SELECT id FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).scalar_one()
        consume_staff_invitation(db, data["setup_url"].split("token=", 1)[1], _PASSWORD, "Done Person")
        db.commit()

        set_tenant_context(db, seed["clinic_id"])
        with pytest.raises(HTTPException) as conflict:
            staff_routes.reissue_invitation(invitation_id, _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
        assert conflict.value.status_code == 409 and conflict.value.detail["error"]["code"] == "CONFLICT"
        # The consumed invitation stays the only row; no replacement was issued.
        assert db.execute(text("SELECT COUNT(*) FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).scalar_one() == 1
    finally:
        db.close()
        _cleanup(admin, seed)


def test_reissue_of_another_clinics_invitation_is_not_found() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    other_clinic, other_invite = uuid4(), uuid4()
    with admin.begin() as conn:
        conn.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Other Clinic', :slug, 'active')"),
                     {"id": other_clinic, "slug": f"other-{other_clinic}"[:80]})
        conn.execute(text("""
            INSERT INTO staff_invitations (id, clinic_id, intended_normalized_email, intended_role, token_hash, expires_at)
            VALUES (:id, :cid, 'outsider@example.test', 'receptionist', repeat('a', 64), now() + interval '1 day')
        """), {"id": other_invite, "cid": other_clinic})
    db = _runtime_session(runtime_url)
    try:
        with pytest.raises(HTTPException) as not_found:
            staff_routes.reissue_invitation(other_invite, _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
        assert not_found.value.status_code == 404 and not_found.value.detail["error"]["code"] == "NOT_FOUND"
    finally:
        db.close()
        with admin.begin() as conn:
            # The other clinic's invitation must be untouched (never revoked by a cross-tenant call).
            assert conn.execute(text("SELECT revoked_at FROM staff_invitations WHERE id = :i"), {"i": other_invite}).scalar_one() is None
            conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
            conn.execute(text("DELETE FROM staff_invitations WHERE clinic_id = :c"), {"c": other_clinic})
            conn.execute(text("DELETE FROM clinics WHERE id = :c"), {"c": other_clinic})
        _cleanup(admin, seed)


def test_delete_removes_only_closed_invitations() -> None:
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    db = _runtime_session(runtime_url)
    try:
        _invite(db, seed, email="tidy@example.test")
        db.commit()
        set_tenant_context(db, seed["clinic_id"])
        invitation_id = db.execute(text("SELECT id FROM staff_invitations WHERE clinic_id = :cid"), {"cid": seed["clinic_id"]}).scalar_one()

        # A pending invitation must be cancelled before it can be deleted.
        with pytest.raises(HTTPException) as pending:
            staff_routes.invitation_delete(invitation_id, _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
        assert pending.value.status_code == 409
        db.rollback()

        with pytest.raises(HTTPException) as forbidden:
            staff_routes.invitation_delete(invitation_id, _request(), db=db, session_token=seed["viewer_token"], csrf_token=_CSRF)
        assert forbidden.value.status_code == 403
        db.rollback()

        staff_routes.invitation_revoke(invitation_id, _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
        result = staff_routes.invitation_delete(invitation_id, _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
        assert result["data"]["deleted"] is True

        set_tenant_context(db, seed["clinic_id"])
        assert db.execute(text("SELECT COUNT(*) FROM staff_invitations WHERE id = :id"), {"id": invitation_id}).scalar_one() == 0
        listed = staff_routes.invitation_list(_request(), limit=50, db=db, session_token=seed["owner_token"])["data"]
        assert all(row["id"] != invitation_id for row in listed)
        db.commit()
        with admin.begin() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM audit_events WHERE entity_id = :id AND action = 'staff.invitation_delete'"), {"id": invitation_id}).scalar_one() == 1
    finally:
        db.close()
        _cleanup(admin, seed)
