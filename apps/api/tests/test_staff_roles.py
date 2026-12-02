"""Role editing against real PostgreSQL + RLS.

Built-in roles are shared by every clinic, so editing one must give the clinic its own
copy (other clinics keep the default), move that clinic's holders onto the copy, and be
reversible. The owner role and built-in names stay fixed; custom roles can be renamed,
re-permissioned and deleted even while assigned.
"""
from __future__ import annotations

from uuid import UUID

import psycopg
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.db.tenant import set_tenant_context
from app.modules.identity.service import consume_staff_invitation
from app.modules.staff import routes as staff_routes
from app.modules.staff.schemas import RoleCreate, RoleUpdate
from tests.test_staff_invitations import _CSRF, _PASSWORD, _cleanup, _invite, _request, _seed, _urls

pytestmark = pytest.mark.integration


@pytest.fixture
def ctx():
    admin_url, runtime_url = _urls()
    admin = create_engine(admin_url)
    seed = _seed(admin)
    other = _seed(admin)
    engine = create_engine(runtime_url, connect_args={"cursor_factory": psycopg.ClientCursor})
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        yield admin, seed, other, db
    finally:
        db.close()
        with admin.begin() as conn:
            conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
            for clinic in (seed["clinic_id"], other["clinic_id"]):
                conn.execute(text("DELETE FROM role_permissions WHERE role_id IN (SELECT id FROM roles WHERE clinic_id = :c)"), {"c": clinic})
                conn.execute(text("DELETE FROM user_roles WHERE clinic_id = :c"), {"c": clinic})
                conn.execute(text("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE clinic_id = :c)"), {"c": clinic})
                conn.execute(text("DELETE FROM roles WHERE clinic_id = :c"), {"c": clinic})
        _cleanup(admin, seed)
        _cleanup(admin, other)


def _roles(db, seed) -> dict[str, dict]:
    rows = staff_routes.role_list(_request(), cursor=None, limit=100, db=db, session_token=seed["owner_token"])["data"]
    return {row["name"]: row for row in rows}


def _update(db, seed, role_id, **body):
    return staff_routes.role_update(role_id, RoleUpdate(**body), _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)["data"]


def _codes(role) -> set[str]:
    return {p["code"] for p in role["permissions"]}


def test_editing_a_builtin_role_copies_it_for_this_clinic_only(ctx) -> None:
    admin, seed, other, db = ctx
    receptionist = _roles(db, seed)["receptionist"]
    default_codes = _codes(receptionist)

    updated = _update(db, seed, receptionist["id"], permissions=["patient.read"])
    assert updated["id"] != receptionist["id"] and updated["customized"] is True

    mine = _roles(db, seed)["receptionist"]
    assert mine["id"] == updated["id"] and _codes(mine) == {"patient.read"} and mine["is_system"]
    # Other clinic and the shared default are untouched.
    theirs = _roles(db, other)["receptionist"]
    assert theirs["id"] == receptionist["id"] and _codes(theirs) == default_codes
    # This clinic's receptionist (the seeded viewer) now holds the copy, and was signed out.
    with admin.begin() as conn:
        held = conn.execute(text("SELECT role_id FROM user_roles WHERE clinic_id = :c AND user_id IN (SELECT id FROM users WHERE clinic_id = :c AND normalized_email LIKE 'viewer-%')"), {"c": seed["clinic_id"]}).scalar_one()
        revoked = conn.execute(text("SELECT bool_and(revoked_at IS NOT NULL) FROM sessions WHERE user_id IN (SELECT id FROM users WHERE clinic_id = :c AND normalized_email LIKE 'viewer-%')"), {"c": seed["clinic_id"]}).scalar_one()
    assert held == updated["id"] and revoked is True

    # Editing again changes the copy in place; the stale shared id is no longer editable here.
    again = _update(db, seed, updated["id"], permissions=["patient.read", "appointment.read"])
    assert again["id"] == updated["id"]
    with pytest.raises(HTTPException) as stale:
        _update(db, seed, receptionist["id"], permissions=[])
    assert stale.value.status_code == 404
    db.rollback()

    # Reset: holders move back to the shared default and the copy disappears.
    staff_routes.role_delete(updated["id"], _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
    reset = _roles(db, seed)["receptionist"]
    assert reset["id"] == receptionist["id"] and _codes(reset) == default_codes and not reset["customized"]
    with admin.begin() as conn:
        assert conn.execute(text("SELECT role_id FROM user_roles WHERE clinic_id = :c AND user_id IN (SELECT id FROM users WHERE clinic_id = :c AND normalized_email LIKE 'viewer-%')"), {"c": seed["clinic_id"]}).scalar_one() == receptionist["id"]


def test_owner_role_and_builtin_names_are_fixed(ctx) -> None:
    _admin, seed, _other, db = ctx
    roles = _roles(db, seed)
    for role_id, body in ((roles["owner"]["id"], {"permissions": []}), (roles["doctor"]["id"], {"name": "Physician"})):
        with pytest.raises(HTTPException) as denied:
            _update(db, seed, role_id, **body)
        assert denied.value.status_code == 403
        db.rollback()
    with pytest.raises(HTTPException) as reserved:
        staff_routes.role_create(RoleCreate(name="Manager", permissions=[]), _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
    assert reserved.value.status_code == 409
    db.rollback()
    assert not [p for p in staff_routes.permission_list(_request(), db=db, session_token=seed["owner_token"])["data"] if p["code"].startswith("admin.")]


def test_custom_role_can_be_renamed_and_deleted_while_assigned(ctx) -> None:
    admin, seed, _other, db = ctx
    created = staff_routes.role_create(RoleCreate(name="Lab Tech", permissions=["patient.read"]), _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)["data"]
    renamed = _update(db, seed, created["id"], name="Lab Technician", permissions=["patient.read", "appointment.read"])
    assert renamed["name"] == "Lab Technician" and _codes(renamed) == {"patient.read", "appointment.read"}
    with admin.begin() as conn:
        viewer = conn.execute(text("SELECT id FROM users WHERE clinic_id = :c AND normalized_email LIKE 'viewer-%'"), {"c": seed["clinic_id"]}).scalar_one()
        conn.execute(text("INSERT INTO user_roles (clinic_id, user_id, role_id) VALUES (:c, :u, :r)"), {"c": seed["clinic_id"], "u": viewer, "r": created["id"]})
    staff_routes.role_delete(created["id"], _request(), db=db, session_token=seed["owner_token"], csrf_token=_CSRF)
    assert "Lab Technician" not in _roles(db, seed)
    with admin.begin() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM user_roles WHERE role_id = :r"), {"r": created["id"]}).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM user_roles WHERE user_id = :u"), {"u": viewer}).scalar_one() == 1


def test_manager_invite_lands_on_the_clinics_customised_manager_role(ctx) -> None:
    _admin, seed, _other, db = ctx
    copy = _update(db, seed, _roles(db, seed)["manager"]["id"], permissions=["staff.read", "patient.read"])
    data = _invite(db, seed, email="new.manager@example.test", role="manager")
    db.commit()
    user_id = consume_staff_invitation(db, data["setup_url"].split("token=", 1)[1], _PASSWORD, "New Manager")
    db.commit()
    set_tenant_context(db, seed["clinic_id"])
    held = db.execute(text("SELECT role_id FROM user_roles WHERE user_id = :u"), {"u": user_id}).scalars().all()
    db.commit()
    assert held == [UUID(str(copy["id"]))]
