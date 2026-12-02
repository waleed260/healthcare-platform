"""Staff removal (archive) and restore against real PostgreSQL + RLS.

Remove = archive + deactivate, never a row delete. Proves: the member leaves the active roster and
appears under removed staff, loses every session and pending reset link, cannot sign in, keeps
roles and history; restore returns them deactivated (no access until a deliberate Reactivate and
a fresh sign-in); self-removal, last-owner, owner-by-non-owner, cross-tenant, CSRF, permission,
stale-version and repeat calls are all rejected without partial writes.
"""
from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.core.security import hash_password, hash_token
from app.db.tenant import set_tenant_context
from app.modules.identity.routes import _session_or_401
from app.modules.identity.service import AuthenticationError, authenticate, create_manual_reset
from app.modules.staff import routes as staff_routes
from app.modules.staff.schemas import StaffArchiveCommand, StaffStatusUpdate

pytestmark = pytest.mark.integration

_PASSWORD = "StaffRemovalPass1!"
_CSRF = "staff-removal-csrf-token"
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
        "path": "/api/v1/staff/users",
        "headers": [(b"origin", _ORIGIN.encode()), (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 50000),
        "state": {"request_id": str(uuid4())},
    })


def _seed_clinic(conn, people: list[tuple[str, str]]) -> dict:
    """A clinic with one user per (key, role); every user gets a live session token."""
    clinic_id = uuid4()
    conn.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Removal Clinic', :slug, 'active')"),
                 {"id": clinic_id, "slug": f"removal-{clinic_id}"[:80]})
    seed: dict = {"clinic_id": clinic_id}
    password_hash = hash_password(_PASSWORD)
    for key, role in people:
        user_id, token = uuid4(), f"{key}-session-{uuid4()}"
        conn.execute(text("""
            INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status)
            VALUES (:id, :cid, :email, :name, :pw, 'active')
        """), {"id": user_id, "cid": clinic_id, "email": f"{key}-{user_id}@example.test", "name": f"Removal {key}", "pw": password_hash})
        if role == "staff_admin":
            # A non-owner custom role that can manage staff.
            role_id = conn.execute(text("INSERT INTO roles (clinic_id, name, is_system) VALUES (:cid, :name, false) RETURNING id"),
                                   {"cid": clinic_id, "name": f"Staff Admin {uuid4().hex[:6]}"}).scalar_one()
            for code in ("staff.read", "staff.manage"):
                conn.execute(text("INSERT INTO role_permissions (role_id, permission_code) VALUES (:r, :c)"), {"r": role_id, "c": code})
        else:
            role_id = conn.execute(text("SELECT id FROM roles WHERE clinic_id IS NULL AND name = :n"), {"n": role}).scalar_one()
        conn.execute(text("INSERT INTO user_roles (clinic_id, user_id, role_id) VALUES (:c, :u, :r)"), {"c": clinic_id, "u": user_id, "r": role_id})
        conn.execute(text("""
            INSERT INTO sessions (user_id, token_hash, csrf_token_hash, mfa_verified, ip_hash, idle_expires_at, absolute_expires_at)
            VALUES (:u, :t, :c, true, repeat('0', 64), now() + interval '1 hour', now() + interval '1 day')
        """), {"u": user_id, "t": hash_token(token), "c": hash_token(_CSRF)})
        seed[key] = {"id": user_id, "token": token, "email": f"{key}-{user_id}@example.test"}
    return seed


@pytest.fixture
def env():
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    with admin.begin() as conn:
        seed = _seed_clinic(conn, [("owner", "owner"), ("recep", "receptionist"), ("admin", "staff_admin"), ("owner2", "owner")])
        other = _seed_clinic(conn, [("owner", "owner"), ("recep", "receptionist")])
    engine = create_engine(runtime_url, connect_args={"cursor_factory": psycopg.ClientCursor})
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)()
    try:
        yield admin, db, seed, other
    finally:
        db.close()
        _cleanup(admin, seed["clinic_id"], other["clinic_id"])


def _cleanup(admin, *clinic_ids) -> None:
    # 'replica' is needed because the last-owner and append-only audit triggers block teardown; it
    # also skips ON DELETE CASCADE, so every child table is deleted explicitly and checked after.
    with admin.begin() as conn:
        user_ids = conn.execute(text("SELECT id FROM users WHERE clinic_id = ANY(:c)"), {"c": list(clinic_ids)}).scalars().all()
        conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
        for cid in clinic_ids:
            users = "(SELECT id FROM users WHERE clinic_id = :c)"
            conn.execute(text("DELETE FROM audit_events WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text(f"DELETE FROM sessions WHERE user_id IN {users}"), {"c": cid})
            conn.execute(text(f"DELETE FROM password_reset_tokens WHERE user_id IN {users}"), {"c": cid})
            conn.execute(text("DELETE FROM user_branch_scopes WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text("DELETE FROM staff_invitations WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text("DELETE FROM user_roles WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text("DELETE FROM role_permissions WHERE role_id IN (SELECT id FROM roles WHERE clinic_id = :c)"), {"c": cid})
            conn.execute(text("DELETE FROM roles WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text("DELETE FROM users WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text("DELETE FROM clinics WHERE id = :c"), {"c": cid})
    with admin.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM sessions WHERE user_id = ANY(:ids)"), {"ids": user_ids}).scalar_one() == 0


def _version(admin, user_id) -> int:
    with admin.connect() as conn:
        return conn.execute(text("SELECT version FROM users WHERE id = :u"), {"u": user_id}).scalar_one()


def _archive(db, actor, user_id, version, csrf=_CSRF):
    return staff_routes.user_archive(user_id, StaffArchiveCommand(expected_version=version), _request(), db=db, session_token=actor["token"], csrf_token=csrf)["data"]


def _restore(db, actor, user_id, version, csrf=_CSRF):
    return staff_routes.user_restore(user_id, StaffArchiveCommand(expected_version=version), _request(), db=db, session_token=actor["token"], csrf_token=csrf)["data"]


def _roster(db, actor, archived=False) -> set:
    rows = staff_routes.user_list(_request(), cursor=None, limit=100, archived=archived, db=db, session_token=actor["token"])["data"]
    return {row["id"] for row in rows}


def _code(exc_info) -> tuple[int, str]:
    return exc_info.value.status_code, exc_info.value.detail["error"]["code"]


def _state(admin, user_id) -> dict:
    with admin.connect() as conn:
        return dict(conn.execute(text("""
            SELECT u.status, u.archived_at, u.version,
                   (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id AND s.revoked_at IS NULL) AS live_sessions,
                   (SELECT COUNT(*) FROM password_reset_tokens p WHERE p.user_id = u.id AND p.consumed_at IS NULL) AS open_resets,
                   (SELECT COUNT(*) FROM user_roles ur WHERE ur.user_id = u.id) AS roles
            FROM users u WHERE u.id = :u
        """), {"u": user_id}).mappings().one())


def _audit(admin, clinic_id, action) -> int:
    with admin.connect() as conn:
        return conn.execute(text("SELECT COUNT(*) FROM audit_events WHERE clinic_id = :c AND action = :a"), {"c": clinic_id, "a": action}).scalar_one()


def test_archive_then_restore_full_lifecycle(env) -> None:
    admin, db, seed, _ = env
    owner, recep = seed["owner"], seed["recep"]
    set_tenant_context(db, seed["clinic_id"])
    create_manual_reset(db, recep["id"])
    db.commit()
    assert _state(admin, recep["id"])["open_resets"] == 1

    archived = _archive(db, owner, recep["id"], _version(admin, recep["id"]))
    assert archived["status"] == "deactivated" and archived["archived_at"] is not None

    after = _state(admin, recep["id"])
    assert after["live_sessions"] == 0 and after["open_resets"] == 0
    assert after["roles"] == 1, "role assignments are history, not deleted"
    assert recep["id"] not in _roster(db, owner)
    assert recep["id"] in _roster(db, owner, archived=True)
    assert _audit(admin, seed["clinic_id"], "staff.user_archive") == 1

    with pytest.raises(HTTPException) as stale_session:
        _session_or_401(db, recep["token"])
    assert stale_session.value.status_code == 401
    with pytest.raises(AuthenticationError):
        authenticate(db, recep["email"], _PASSWORD, "127.0.0.1", "pytest")
    db.rollback()

    restored = _restore(db, owner, recep["id"], _version(admin, recep["id"]))
    assert restored["archived_at"] is None and restored["status"] == "deactivated"
    assert recep["id"] in _roster(db, owner) and recep["id"] not in _roster(db, owner, archived=True)
    assert _state(admin, recep["id"])["roles"] == 1
    assert _audit(admin, seed["clinic_id"], "staff.user_restore") == 1

    # Restored is not reactivated: still no sign-in, and the old session stays dead.
    with pytest.raises(AuthenticationError):
        authenticate(db, recep["email"], _PASSWORD, "127.0.0.1", "pytest")
    db.rollback()
    with pytest.raises(HTTPException):
        _session_or_401(db, recep["token"])

    # Only the deliberate Reactivate + normal sign-in brings access back.
    staff_routes.user_status(recep["id"], StaffStatusUpdate(expected_version=_version(admin, recep["id"]), status="active"), _request(), db=db, session_token=owner["token"], csrf_token=_CSRF)
    login = authenticate(db, recep["email"], _PASSWORD, "127.0.0.1", "pytest")
    db.commit()
    assert _session_or_401(db, login.session_token)["user_id"] == recep["id"]
    with pytest.raises(HTTPException):
        _session_or_401(db, recep["token"])


def test_self_removal_is_rejected_and_the_last_owner_survives(env) -> None:
    admin, db, seed, _ = env
    owner, owner2 = seed["owner"], seed["owner2"]

    with pytest.raises(HTTPException) as self_remove:
        _archive(db, owner, owner["id"], _version(admin, owner["id"]))
    assert _code(self_remove) == (400, "INVALID_INPUT")
    db.rollback()

    # With two owners one may remove the other; the survivor can then only be removed by
    # nobody: not themselves, and not a non-owner staff manager.
    _archive(db, owner, owner2["id"], _version(admin, owner2["id"]))
    with pytest.raises(HTTPException) as by_admin:
        _archive(db, seed["admin"], owner["id"], _version(admin, owner["id"]))
    assert _code(by_admin) == (403, "FORBIDDEN")
    db.rollback()
    assert _state(admin, owner["id"])["status"] == "active"


def test_two_owners_removing_each_other_at_once_keeps_one(env, monkeypatch) -> None:
    """Both requests pass every check before either writes; the 0043 trigger rejects the second."""
    import threading

    admin, _, seed, _ = env
    owner, owner2 = seed["owner"], seed["owner2"]
    _, runtime_url = _urls()
    engine = create_engine(runtime_url, connect_args={"cursor_factory": psycopg.ClientCursor})
    barrier = threading.Barrier(2, timeout=20)
    original = staff_routes._lifecycle_target

    def checked_then_wait(db, session, user_id):
        target = original(db, session, user_id)
        barrier.wait()
        return target

    monkeypatch.setattr(staff_routes, "_lifecycle_target", checked_then_wait)
    results: dict = {}

    def attempt(actor, target):
        db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
        try:
            results[actor["id"]] = _archive(db, actor, target["id"], _version(admin, target["id"]))["status"]
        except HTTPException as exc:
            results[actor["id"]] = exc.detail["error"]["code"]
        finally:
            db.close()

    threads = [threading.Thread(target=attempt, args=pair) for pair in ((owner, owner2), (owner2, owner))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # One wins; the other gets a controlled 409 (trigger rejection or deadlock abort), never a 500.
    assert sorted(results.values()) in (["LAST_OWNER_REQUIRED", "deactivated"], ["CONFLICT", "deactivated"])
    with admin.connect() as conn:
        active_owners = conn.execute(text("""
            SELECT COUNT(*) FROM users u JOIN user_roles ur ON ur.user_id = u.id JOIN roles r ON r.id = ur.role_id
            WHERE u.clinic_id = :c AND r.name = 'owner' AND u.status = 'active' AND u.archived_at IS NULL
        """), {"c": seed["clinic_id"]}).scalar_one()
    assert active_owners == 1
    assert _audit(admin, seed["clinic_id"], "staff.user_archive") == 1


def test_non_owner_cannot_remove_or_restore_an_owner(env) -> None:
    admin, db, seed, _ = env
    with pytest.raises(HTTPException) as forbidden:
        _archive(db, seed["admin"], seed["owner2"]["id"], _version(admin, seed["owner2"]["id"]))
    assert _code(forbidden) == (403, "FORBIDDEN")
    db.rollback()
    # A staff admin may still remove a receptionist.
    _archive(db, seed["admin"], seed["recep"]["id"], _version(admin, seed["recep"]["id"]))
    # ...but restoring an archived owner needs an owner.
    _archive(db, seed["owner"], seed["owner2"]["id"], _version(admin, seed["owner2"]["id"]))
    with pytest.raises(HTTPException) as restore_forbidden:
        _restore(db, seed["admin"], seed["owner2"]["id"], _version(admin, seed["owner2"]["id"]))
    assert _code(restore_forbidden) == (403, "FORBIDDEN")
    db.rollback()
    assert _state(admin, seed["owner2"]["id"])["archived_at"] is not None


def test_cross_tenant_ids_are_not_found_and_untouched(env) -> None:
    admin, db, seed, other = env
    target = other["recep"]["id"]
    with pytest.raises(HTTPException) as archive_other:
        _archive(db, seed["owner"], target, _version(admin, target))
    assert _code(archive_other) == (404, "NOT_FOUND")
    db.rollback()
    with admin.begin() as conn:
        conn.execute(text("UPDATE users SET archived_at = now(), status = 'deactivated' WHERE id = :u"), {"u": target})
    with pytest.raises(HTTPException) as restore_other:
        _restore(db, seed["owner"], target, _version(admin, target))
    assert _code(restore_other) == (404, "NOT_FOUND")
    db.rollback()
    assert target not in _roster(db, seed["owner"], archived=True)
    assert _state(admin, target)["archived_at"] is not None


def test_csrf_permission_and_stale_version_leave_no_changes(env) -> None:
    admin, db, seed, _ = env
    recep = seed["recep"]
    before = _state(admin, recep["id"])

    with pytest.raises(HTTPException) as missing_csrf:
        staff_routes.user_archive(recep["id"], StaffArchiveCommand(expected_version=before["version"]), _request(), db=db, session_token=seed["owner"]["token"], csrf_token=None)
    assert _code(missing_csrf) == (403, "CSRF_REQUIRED")
    db.rollback()
    with pytest.raises(HTTPException) as bad_csrf:
        _archive(db, seed["owner"], recep["id"], before["version"], csrf="forged")
    assert _code(bad_csrf) == (403, "CSRF_INVALID")
    db.rollback()
    with pytest.raises(HTTPException) as no_permission:
        _archive(db, seed["recep"], seed["admin"]["id"], _version(admin, seed["admin"]["id"]))
    assert _code(no_permission) == (403, "FORBIDDEN")
    db.rollback()
    with pytest.raises(HTTPException) as stale:
        _archive(db, seed["owner"], recep["id"], before["version"] + 7)
    assert _code(stale) == (409, "VERSION_CONFLICT")
    db.rollback()

    assert _state(admin, recep["id"]) == before
    assert _audit(admin, seed["clinic_id"], "staff.user_archive") == 0


def test_repeated_archive_and_restore_are_controlled(env) -> None:
    admin, db, seed, _ = env
    recep = seed["recep"]
    with pytest.raises(HTTPException) as not_removed:
        _restore(db, seed["owner"], recep["id"], _version(admin, recep["id"]))
    assert _code(not_removed) == (409, "CONFLICT")
    db.rollback()

    _archive(db, seed["owner"], recep["id"], _version(admin, recep["id"]))
    with pytest.raises(HTTPException) as again:
        _archive(db, seed["owner"], recep["id"], _version(admin, recep["id"]))
    assert _code(again) == (409, "CONFLICT")
    db.rollback()
    # Status changes cannot touch an archived member (the existing endpoint excludes them).
    with pytest.raises(HTTPException):
        staff_routes.user_status(recep["id"], StaffStatusUpdate(expected_version=_version(admin, recep["id"]), status="active"), _request(), db=db, session_token=seed["owner"]["token"], csrf_token=_CSRF)
    db.rollback()
    assert _state(admin, recep["id"])["status"] == "deactivated"
    assert _audit(admin, seed["clinic_id"], "staff.user_archive") == 1


def test_archive_failing_mid_transaction_revokes_nothing(env, monkeypatch) -> None:
    """The archive UPDATE and session revocation run before the audit write; if that write fails
    the whole transaction rolls back, so the member keeps their account and live session."""
    admin, db, seed, _ = env
    owner, recep = seed["owner"], seed["recep"]
    assert _session_or_401(db, recep["token"])["user_id"] == recep["id"]
    db.rollback()

    def boom(*args, **kwargs):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(staff_routes, "record_event", boom)
    with pytest.raises(RuntimeError):
        _archive(db, owner, recep["id"], _version(admin, recep["id"]))
    db.rollback()

    after = _state(admin, recep["id"])
    assert (after["status"], after["archived_at"], after["live_sessions"]) == ("active", None, 1)
    assert _session_or_401(db, recep["token"])["user_id"] == recep["id"]


def _delete(db, actor, user_id, version, csrf=_CSRF):
    return staff_routes.user_delete(user_id, _request(), expected_version=version, db=db, session_token=actor["token"], csrf_token=csrf)["data"]


def test_delete_only_removed_staff_without_history(env) -> None:
    admin, db, seed, other = env
    owner, recep, staff_admin = seed["owner"], seed["recep"], seed["admin"]

    # Active staff must be removed first.
    with pytest.raises(HTTPException) as active:
        _delete(db, owner, recep["id"], _version(admin, recep["id"]))
    assert _code(active) == (409, "CONFLICT")
    db.rollback()

    # A removed member with no records is deleted with sessions/roles, and the delete is audited.
    _archive(db, owner, recep["id"], _version(admin, recep["id"]))
    assert _delete(db, owner, recep["id"], _version(admin, recep["id"]))["deleted"] is True
    with admin.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM users WHERE id = :u"), {"u": recep["id"]}).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM user_roles WHERE user_id = :u"), {"u": recep["id"]}).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM sessions WHERE user_id = :u"), {"u": recep["id"]}).scalar_one() == 0
    assert _audit(admin, seed["clinic_id"], "staff.user_delete") == 1

    # Someone who left a record (here: an invitation they sent) keeps the row so the record keeps
    # its author, but loses login, roles and sessions and leaves the Removed list.
    with admin.begin() as conn:
        invitation_id = conn.execute(text("""
            INSERT INTO staff_invitations (clinic_id, invited_by, intended_normalized_email, intended_role, token_hash, expires_at)
            VALUES (:c, :u, 'sent@example.test', 'receptionist', repeat('b', 64), now() + interval '1 day') RETURNING id
        """), {"c": seed["clinic_id"], "u": staff_admin["id"]}).scalar_one()
    _archive(db, owner, staff_admin["id"], _version(admin, staff_admin["id"]))
    assert _delete(db, owner, staff_admin["id"], _version(admin, staff_admin["id"]))["mode"] == "anonymized"
    with admin.connect() as conn:
        row = conn.execute(text("SELECT normalized_email, deleted_at, display_name FROM users WHERE id = :u"), {"u": staff_admin["id"]}).mappings().one()
        assert row["deleted_at"] is not None and row["normalized_email"].endswith("@deleted.invalid") and row["display_name"] == "Removal admin"
        assert conn.execute(text("SELECT invited_by FROM staff_invitations WHERE id = :i"), {"i": invitation_id}).scalar_one() == staff_admin["id"]
    state = _state(admin, staff_admin["id"])
    assert state["live_sessions"] == 0 and state["roles"] == 0
    assert staff_admin["id"] not in _roster(db, owner, archived=True)
    with pytest.raises(HTTPException) as again:
        _delete(db, owner, staff_admin["id"], _version(admin, staff_admin["id"]))
    assert _code(again) == (409, "CONFLICT")
    db.rollback()
    with pytest.raises(HTTPException) as restore:
        _restore(db, owner, staff_admin["id"], _version(admin, staff_admin["id"]))
    assert _code(restore) == (409, "CONFLICT")
    db.rollback()

    # Another clinic's removed member is not found and untouched.
    _archive(db, other["owner"], other["recep"]["id"], _version(admin, other["recep"]["id"]))
    with pytest.raises(HTTPException) as foreign:
        _delete(db, owner, other["recep"]["id"], _version(admin, other["recep"]["id"]))
    assert _code(foreign)[0] == 404
    db.rollback()
    assert _state(admin, other["recep"]["id"])["archived_at"] is not None
