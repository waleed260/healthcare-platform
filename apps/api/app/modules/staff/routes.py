from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, Query, Request, status
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.session import get_db
from app.db.tenant import set_tenant_context
from app.modules.authorization.permissions import PERMISSIONS

# Platform-level admin.* permissions are granted by platform administrators only; a clinic's
# staff.manage holder could otherwise grant itself plan/support powers.
CLINIC_ASSIGNABLE_PERMISSIONS = frozenset(p for p in PERMISSIONS if not p.startswith("admin."))
from app.modules.authorization.service import ForbiddenError, require_permission
from app.modules.identity.routes import _error, _session_or_401, _validate_origin
from app.modules.identity.service import SessionError, create_manual_reset, create_staff_invitation, normalize_email, verify_csrf
from app.modules.audit.service import record_event
from app.modules.staff.schemas import BranchScopeCreate, ManualResetCreate, RoleAssignment, RoleCreate, RoleSetUpdate, RoleUpdate, StaffArchiveCommand, StaffInvitationCreate, StaffStatusUpdate
from app.core.security import decode_cursor, encode_cursor, hash_password, new_opaque_token

router = APIRouter(prefix="/api/v1/staff", tags=["staff"])


def _revoke_user_sessions(db: Session, user_id: UUID) -> None:
    """Force re-authentication after a user's effective clinic privileges change."""
    db.execute(
        text("UPDATE sessions SET revoked_at = now() WHERE user_id = :user_id AND revoked_at IS NULL"),
        {"user_id": user_id},
    )


def _is_owner(db: Session, clinic_id: UUID, user_id: UUID) -> bool:
    return db.execute(text("""
        SELECT 1 FROM user_roles ur JOIN roles r ON r.id = ur.role_id
        WHERE ur.clinic_id = :clinic_id AND ur.user_id = :user_id
          AND r.name = 'owner' AND r.clinic_id IS NULL
    """), {"clinic_id": clinic_id, "user_id": user_id}).scalar_one_or_none() is not None


def _active_owner_count(db: Session, clinic_id: UUID) -> int:
    return db.execute(text("""
        SELECT COUNT(DISTINCT u.id)
        FROM users u
        JOIN user_roles ur ON ur.clinic_id = u.clinic_id AND ur.user_id = u.id
        JOIN roles r ON r.id = ur.role_id AND r.name = 'owner'
        WHERE u.clinic_id = :clinic_id AND u.status = 'active' AND u.archived_at IS NULL
    """), {"clinic_id": clinic_id}).scalar_one()


# A shared system role this clinic has replaced with its own copy (see role_update).
_NOT_OVERRIDDEN = "NOT EXISTS (SELECT 1 FROM roles o WHERE o.clinic_id = :clinic_id AND o.based_on_role_id = r.id)"


def _reserved_role_name(db: Session, name: str) -> bool:
    """Custom roles may not reuse a system role name: owner/manager/doctor carry behaviour by name."""
    return db.execute(text("SELECT 1 FROM roles WHERE clinic_id IS NULL AND lower(name) = lower(:name)"), {"name": name.strip()}).scalar_one_or_none() is not None


@router.get("/roles")
def role_list(request: Request, cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "staff.read")
    cursor_values = decode_cursor(cursor, "staff-roles") if cursor else None
    if cursor and cursor_values is None:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST)
    try:
        after_name = cursor_values["name"] if cursor_values else None
        after_id = UUID(cursor_values["id"]) if cursor_values else None
    except (KeyError, TypeError, ValueError) as exc:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST) from exc
    rows = db.execute(text(f"""
        SELECT r.id, r.name, r.is_system, r.based_on_role_id IS NOT NULL AS customized,
               COALESCE(jsonb_agg(jsonb_build_object('code', p.code) ORDER BY p.code) FILTER (WHERE p.code IS NOT NULL), '[]'::jsonb) AS permissions
        FROM roles r
        LEFT JOIN role_permissions rp ON rp.role_id = r.id
        LEFT JOIN permissions p ON p.code = rp.permission_code
        WHERE (r.clinic_id IS NULL OR r.clinic_id = :clinic_id)
          AND {_NOT_OVERRIDDEN}
          AND (:after_name IS NULL OR r.name > :after_name OR (r.name = :after_name AND r.id > :after_id))
        GROUP BY r.id, r.name, r.is_system, r.based_on_role_id ORDER BY r.name, r.id
        LIMIT :page_size
    """), {"clinic_id": session["clinic_id"], "after_name": after_name, "after_id": after_id, "page_size": limit + 1}).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor("staff-roles", {"name": rows[-1]["name"], "id": str(rows[-1]["id"])}) if has_next and rows else None
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


@router.get("/permissions")
def permission_list(request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "staff.read")
    rows = db.execute(text("SELECT code, description FROM permissions WHERE code NOT LIKE 'admin.%' ORDER BY code")).mappings().all()
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id}}


@router.post("/roles", status_code=status.HTTP_201_CREATED)
def role_create(payload: RoleCreate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    invalid = [p for p in payload.permissions if p not in CLINIC_ASSIGNABLE_PERMISSIONS]
    if invalid:
        raise _error("INVALID_INPUT", f"Unknown or non-assignable permissions: {', '.join(invalid)}", status.HTTP_400_BAD_REQUEST)
    if _reserved_role_name(db, payload.name):
        raise _error("CONFLICT", "That name belongs to a built-in role. Edit the built-in role instead.", status.HTTP_409_CONFLICT)
    try:
        role_id = db.execute(text("""
            INSERT INTO roles (clinic_id, name, is_system) VALUES (:clinic_id, :name, false) RETURNING id
        """), {"clinic_id": session["clinic_id"], "name": payload.name.strip()}).scalar_one()
    except IntegrityError as exc:
        db.rollback()
        raise _error("CONFLICT", "A role with that name already exists.", status.HTTP_409_CONFLICT) from exc
    if payload.permissions:
        for code in payload.permissions:
            db.execute(text("INSERT INTO role_permissions (role_id, permission_code) VALUES (:role_id, :code)"), {"role_id": role_id, "code": code})
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.role_create", entity_type="role", entity_id=role_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"name": payload.name.strip(), "permissions": payload.permissions})
    db.commit()
    return {"data": {"id": role_id, "name": payload.name.strip(), "is_system": False, "permissions": [{"code": c} for c in sorted(payload.permissions)]}, "meta": {"request_id": request.state.request_id}}


@router.patch("/roles/{role_id}")
def role_update(role_id: UUID, payload: RoleUpdate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Rename a custom role and/or replace any role's permissions. A shared system role is
    never edited in place: the clinic gets its own copy and its assignments move onto it."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    clinic_id = session["clinic_id"]
    role = db.execute(text(f"""
        SELECT r.id, r.clinic_id, r.name, r.is_system FROM roles r
        WHERE r.id = :id AND (r.clinic_id = :clinic_id OR (r.clinic_id IS NULL AND {_NOT_OVERRIDDEN}))
    """), {"id": role_id, "clinic_id": clinic_id}).mappings().one_or_none()
    if role is None:
        raise _error("NOT_FOUND", "Role not found.", status.HTTP_404_NOT_FOUND)
    if role["name"] == "owner":
        raise _error("FORBIDDEN", "The owner role always has full access and cannot be edited.", status.HTTP_403_FORBIDDEN)
    new_name = payload.name.strip() if payload.name is not None else role["name"]
    if role["is_system"] and new_name != role["name"]:
        raise _error("FORBIDDEN", "Built-in role names cannot be changed. You can change their permissions.", status.HTTP_403_FORBIDDEN)
    if payload.permissions is not None:
        invalid = [p for p in payload.permissions if p not in CLINIC_ASSIGNABLE_PERMISSIONS]
        if invalid:
            raise _error("INVALID_INPUT", f"Unknown or non-assignable permissions: {', '.join(invalid)}", status.HTTP_400_BAD_REQUEST)
    if new_name != role["name"]:
        if _reserved_role_name(db, new_name):
            raise _error("CONFLICT", "That name belongs to a built-in role.", status.HTTP_409_CONFLICT)
        try:
            db.execute(text("UPDATE roles SET name = :name WHERE id = :id AND clinic_id = :clinic_id"), {"id": role_id, "name": new_name, "clinic_id": clinic_id})
        except IntegrityError as exc:
            db.rollback()
            raise _error("CONFLICT", "A role with that name already exists.", status.HTTP_409_CONFLICT) from exc
    target_id = role_id
    if role["clinic_id"] is None and payload.permissions is not None:
        try:
            target_id = db.execute(text("""
                INSERT INTO roles (clinic_id, name, is_system, based_on_role_id)
                VALUES (:clinic_id, :name, true, :base) RETURNING id
            """), {"clinic_id": clinic_id, "name": role["name"], "base": role_id}).scalar_one()
        except IntegrityError as exc:
            db.rollback()
            raise _error("CONFLICT", "A custom role already uses this built-in role's name. Rename or delete it first.", status.HTTP_409_CONFLICT) from exc
        db.execute(text("UPDATE user_roles SET role_id = :copy WHERE clinic_id = :clinic_id AND role_id = :base"), {"copy": target_id, "clinic_id": clinic_id, "base": role_id})
    if payload.permissions is not None:
        db.execute(text("DELETE FROM role_permissions WHERE role_id = :role_id"), {"role_id": target_id})
        for code in sorted(set(payload.permissions)):
            db.execute(text("INSERT INTO role_permissions (role_id, permission_code) VALUES (:role_id, :code)"), {"role_id": target_id, "code": code})
        affected_users = db.execute(text("SELECT user_id FROM user_roles WHERE clinic_id = :clinic_id AND role_id = :role_id"), {"clinic_id": clinic_id, "role_id": target_id}).scalars().all()
        for uid in affected_users:
            _revoke_user_sessions(db, uid)
    record_event(db, clinic_id=clinic_id, actor_user_id=session["user_id"], action="staff.role_update", entity_type="role", entity_id=target_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"name": new_name, "permissions_changed": payload.permissions is not None, "based_on_role_id": str(role_id) if target_id != role_id else None})
    final_perms = db.execute(text("SELECT permission_code AS code FROM role_permissions WHERE role_id = :role_id ORDER BY permission_code"), {"role_id": target_id}).mappings().all()
    db.commit()
    return {"data": {"id": target_id, "name": new_name, "is_system": role["is_system"], "customized": role["is_system"] and (target_id != role_id or role["clinic_id"] is not None), "permissions": [dict(p) for p in final_perms]}, "meta": {"request_id": request.state.request_id}}


@router.delete("/roles/{role_id}")
def role_delete(role_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Delete a custom role (its holders lose it), or reset a customised built-in role:
    holders move back to the shared default and the clinic copy is removed."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    clinic_id = session["clinic_id"]
    role = db.execute(text("SELECT id, name, is_system, based_on_role_id FROM roles WHERE id = :id AND clinic_id = :clinic_id"), {"id": role_id, "clinic_id": clinic_id}).mappings().one_or_none()
    if role is None:
        raise _error("NOT_FOUND", "Role not found, or it is a built-in role that has not been customised.", status.HTTP_404_NOT_FOUND)
    holders = db.execute(text("SELECT user_id FROM user_roles WHERE clinic_id = :clinic_id AND role_id = :role_id"), {"clinic_id": clinic_id, "role_id": role_id}).scalars().all()
    if role["based_on_role_id"] is not None:
        db.execute(text("""
            INSERT INTO user_roles (clinic_id, user_id, role_id, assigned_by)
            SELECT clinic_id, user_id, :base, :actor FROM user_roles
            WHERE clinic_id = :clinic_id AND role_id = :role_id
            ON CONFLICT DO NOTHING
        """), {"base": role["based_on_role_id"], "actor": session["user_id"], "clinic_id": clinic_id, "role_id": role_id})
    db.execute(text("DELETE FROM user_roles WHERE clinic_id = :clinic_id AND role_id = :role_id"), {"clinic_id": clinic_id, "role_id": role_id})
    db.execute(text("DELETE FROM role_permissions WHERE role_id = :role_id"), {"role_id": role_id})
    db.execute(text("DELETE FROM roles WHERE id = :id AND clinic_id = :clinic_id"), {"id": role_id, "clinic_id": clinic_id})
    for uid in holders:
        _revoke_user_sessions(db, uid)
    action = "staff.role_reset" if role["based_on_role_id"] is not None else "staff.role_delete"
    record_event(db, clinic_id=clinic_id, actor_user_id=session["user_id"], action=action, entity_type="role", entity_id=role_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"name": role["name"], "holders": len(holders)})
    db.commit()
    return {"data": {"id": role_id, "deleted": True, "reset_to": role["based_on_role_id"]}, "meta": {"request_id": request.state.request_id}}


def _issue_invitation(db: Session, session: dict, email: str, role_name: str) -> dict:
    """Insert one pending invitation and return the one-time setup link.

    The raw token is returned exactly once and never persisted; only its hash reaches
    the database. A per-clinic advisory lock plus a pending-row check keeps a
    double-click (or two tabs) from leaving duplicate live invitations for one email.
    """
    normalized = normalize_email(email)
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"staff-invite:{session['clinic_id']}"})
    pending = db.execute(text("""
        SELECT 1 FROM staff_invitations
        WHERE clinic_id = :clinic_id AND intended_normalized_email = :email
          AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now()
    """), {"clinic_id": session["clinic_id"], "email": normalized}).scalar_one_or_none()
    if pending is not None:
        raise _error("CONFLICT", "An invitation for this email is already pending. Cancel it or issue a new link from the pending list.", status.HTTP_409_CONFLICT)
    token = create_staff_invitation(db, session["clinic_id"], session["user_id"], email, role_name=role_name)
    db.execute(text("""
        INSERT INTO notifications (clinic_id, user_id, kind, title, body)
        VALUES (:clinic_id, :user_id, 'staff.invitation_sent', 'Staff invitation created', :body)
    """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"], "body": f"Invitation link created for {normalized}. Share the setup link with them."})
    setup_url = f"{get_settings().public_app_url.rstrip('/')}/setup/staff?token={token}"
    return {"setup_url": setup_url, "email": normalized, "role_name": role_name, "expires_in_seconds": 24 * 60 * 60}


@router.post("/invitations", status_code=status.HTTP_201_CREATED)
def create_invitation(payload: StaffInvitationCreate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _validate_origin(request)
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
        require_permission(db, session["user_id"], session["clinic_id"], "staff.manage")
    except SessionError as exc:
        raise _error("CSRF_INVALID", "The CSRF token is invalid.", status.HTTP_403_FORBIDDEN) from exc
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission to invite staff.", status.HTTP_403_FORBIDDEN) from exc
    data = _issue_invitation(db, session, payload.email, payload.role_name)
    db.commit()
    return {"data": data, "meta": {"request_id": request.state.request_id}}


@router.post("/invitations/{invitation_id}/reissue", status_code=status.HTTP_201_CREATED)
def reissue_invitation(invitation_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Replace a pending/expired invitation: revoke the old row, then issue a fresh link."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    row = db.execute(text("""
        SELECT id, intended_normalized_email, intended_role, consumed_at
        FROM staff_invitations
        WHERE clinic_id = :clinic_id AND id = :id
    """), {"clinic_id": session["clinic_id"], "id": invitation_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Invitation not found.", status.HTTP_404_NOT_FOUND)
    if row["consumed_at"] is not None:
        raise _error("CONFLICT", "This invitation has already been accepted.", status.HTTP_409_CONFLICT)
    db.execute(text("UPDATE staff_invitations SET revoked_at = now() WHERE id = :id AND consumed_at IS NULL AND revoked_at IS NULL"), {"id": invitation_id})
    data = _issue_invitation(db, session, row["intended_normalized_email"], row["intended_role"])
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.invitation_reissue", entity_type="staff_invitation", entity_id=invitation_id, outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": data, "meta": {"request_id": request.state.request_id}}


@router.get("/invitations")
def invitation_list(request: Request, limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    try:
        require_permission(db, session["user_id"], session["clinic_id"], "staff.manage")
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission to view invitations.", status.HTTP_403_FORBIDDEN) from exc
    rows = db.execute(text("""
        SELECT id, intended_normalized_email AS email, intended_role AS role_name,
               CASE
                   WHEN consumed_at IS NOT NULL THEN 'consumed'
                   WHEN revoked_at IS NOT NULL THEN 'revoked'
                   WHEN expires_at <= now() THEN 'expired'
                   ELSE 'pending'
               END AS status,
               created_at, expires_at
        FROM staff_invitations
        WHERE clinic_id = :clinic_id
        ORDER BY created_at DESC
        LIMIT :limit
    """), {"clinic_id": session["clinic_id"], "limit": limit}).mappings().all()
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id}}


def _authorized(db: Session, session_token: str | None, permission: str) -> dict:
    session = _session_or_401(db, session_token)
    if session["clinic_id"] is None:
        raise _error("FORBIDDEN", "A clinic context is required.", status.HTTP_403_FORBIDDEN)
    set_tenant_context(db, session["clinic_id"], session["user_id"])
    try:
        require_permission(db, session["user_id"], session["clinic_id"], permission)
    except ForbiddenError as exc:
        raise _error("FORBIDDEN", "You do not have permission for this operation.", status.HTTP_403_FORBIDDEN) from exc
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


@router.get("/users")
def user_list(request: Request, cursor: str | None = Query(default=None, max_length=512), limit: int = Query(default=50, ge=1, le=100), archived: bool = Query(default=False), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    """Active roster by default; archived=true lists removed staff instead."""
    session = _authorized(db, session_token, "staff.read")
    cursor_values = decode_cursor(cursor, "staff-users") if cursor else None
    if cursor and cursor_values is None:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST)
    try:
        after_name = cursor_values["display_name"] if cursor_values else None
        after_id = UUID(cursor_values["id"]) if cursor_values else None
    except (KeyError, TypeError, ValueError) as exc:
        raise _error("INVALID_INPUT", "The page cursor is invalid.", status.HTTP_400_BAD_REQUEST) from exc
    rows = db.execute(text("""
        SELECT id, normalized_email, display_name, status, last_login_at, version, created_at, updated_at, archived_at
        FROM users
        WHERE clinic_id = :clinic_id AND (archived_at IS NOT NULL) = :archived AND deleted_at IS NULL
          AND (:after_name IS NULL OR display_name > :after_name OR (display_name = :after_name AND id > :after_id))
        ORDER BY display_name, id
        LIMIT :page_size
    """), {"clinic_id": session["clinic_id"], "archived": archived, "after_name": after_name, "after_id": after_id, "page_size": limit + 1}).mappings().all()
    has_next = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor("staff-users", {"display_name": rows[-1]["display_name"], "id": str(rows[-1]["id"])}) if has_next and rows else None
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id, "next_cursor": next_cursor, "limit": limit}}


@router.get("/users/{user_id}")
def user_detail(user_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "staff.read")
    user = db.execute(text("""
        SELECT id, normalized_email, display_name, status, last_login_at, version, created_at, updated_at
        FROM users WHERE clinic_id = :clinic_id AND id = :user_id AND archived_at IS NULL
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().one_or_none()
    if user is None:
        raise _error("NOT_FOUND", "Staff member not found.", status.HTTP_404_NOT_FOUND)
    roles = db.execute(text("""
        SELECT r.id, r.name, r.is_system
        FROM user_roles ur JOIN roles r ON r.id = ur.role_id
        WHERE ur.clinic_id = :clinic_id AND ur.user_id = :user_id ORDER BY r.name
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().all()
    scopes = db.execute(text("""
        SELECT b.id AS branch_id, b.code, b.name
        FROM user_branch_scopes s JOIN branches b ON b.clinic_id = s.clinic_id AND b.id = s.branch_id
        WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id ORDER BY b.name
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().all()
    db.commit()
    return {"data": {**dict(user), "roles": [dict(row) for row in roles], "branch_scopes": [dict(row) for row in scopes]}, "meta": {"request_id": request.state.request_id}}


@router.post("/users/{user_id}/manual-reset", status_code=status.HTTP_201_CREATED)
def manual_reset_create(user_id: UUID, payload: ManualResetCreate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Issue a one-time staff reset link after the owner verifies identity offline."""
    session = _write_authorized(db, request, session_token, "staff.password_reset", csrf_token)
    target = db.execute(text("""
        SELECT u.id, u.status,
               EXISTS (
                   SELECT 1 FROM user_roles ur
                   JOIN roles r ON r.id = ur.role_id
                   WHERE ur.clinic_id = u.clinic_id AND ur.user_id = u.id AND r.name = 'owner'
               ) AS is_owner
        FROM users u
        WHERE u.clinic_id = :clinic_id AND u.id = :user_id AND u.archived_at IS NULL
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().one_or_none()
    if target is None or target["status"] != "active":
        raise _error("NOT_FOUND", "Staff member not found or inactive.", status.HTTP_404_NOT_FOUND)
    if target["is_owner"]:
        raise _error("FORBIDDEN", "Owner recovery requires platform-admin verification.", status.HTTP_403_FORBIDDEN)
    token = create_manual_reset(db, user_id)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="auth.manual_reset_issue", entity_type="user", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"reason_length": len(payload.reason.strip())})
    db.commit()
    setup_url = f"{get_settings().public_app_url.rstrip('/')}/reset-password?token={token}"
    return {"data": {"setup_url": setup_url, "expires_in_seconds": 60 * 60}, "meta": {"request_id": request.state.request_id}}


@router.post("/users/{user_id}/status")
def user_status(user_id: UUID, payload: StaffStatusUpdate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    if user_id == session["user_id"] and payload.status != "active":
        raise _error("INVALID_INPUT", "You cannot deactivate your own current account.", status.HTTP_400_BAD_REQUEST)
    if payload.status != "active":
        owner_state = db.execute(text("""
            SELECT EXISTS (
                SELECT 1 FROM user_roles ur
                JOIN roles r ON r.id = ur.role_id
                WHERE ur.clinic_id = :clinic_id AND ur.user_id = :user_id AND r.name = 'owner'
            ) AS is_owner,
            (
                SELECT COUNT(*)
                FROM users u
                JOIN user_roles ur ON ur.clinic_id = u.clinic_id AND ur.user_id = u.id
                JOIN roles r ON r.id = ur.role_id AND r.name = 'owner'
                WHERE u.clinic_id = :clinic_id AND u.status = 'active' AND u.archived_at IS NULL
            ) AS active_owner_count
        """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().one()
        if owner_state["is_owner"] and owner_state["active_owner_count"] <= 1:
            raise _error("LAST_OWNER_REQUIRED", "A clinic must retain one active owner.", status.HTTP_409_CONFLICT)
    row = db.execute(text("""
        UPDATE users SET status = :status, version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :user_id AND archived_at IS NULL AND version = :expected_version
        RETURNING id, status, version, updated_at
    """), {"clinic_id": session["clinic_id"], "user_id": user_id, "status": payload.status, "expected_version": payload.expected_version}).mappings().one_or_none()
    if row is None:
        raise _error("VERSION_CONFLICT", "The staff record changed before this command.", status.HTTP_409_CONFLICT)
    if payload.status != "active":
        db.execute(text("UPDATE sessions SET revoked_at = now() WHERE user_id = :user_id AND revoked_at IS NULL"), {"user_id": user_id})
        db.execute(text("UPDATE password_reset_tokens SET consumed_at = now() WHERE user_id = :user_id AND consumed_at IS NULL"), {"user_id": user_id})
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.status_change", entity_type="user", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"status": payload.status})
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


def _lifecycle_target(db: Session, session: dict, user_id: UUID) -> dict:
    """Load a staff member of the session's clinic for archive/restore; other clinics' users are 404."""
    target = db.execute(text("""
        SELECT id, status, archived_at, deleted_at, version FROM users
        WHERE clinic_id = :clinic_id AND id = :user_id
        FOR NO KEY UPDATE
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().one_or_none()
    if target is None:
        raise _error("NOT_FOUND", "Staff member not found.", status.HTTP_404_NOT_FOUND)
    if _is_owner(db, session["clinic_id"], user_id) and not _is_owner(db, session["clinic_id"], session["user_id"]):
        raise _error("FORBIDDEN", "Only an owner can remove or restore another owner.", status.HTTP_403_FORBIDDEN)
    return target


@router.post("/users/{user_id}/archive")
def user_archive(user_id: UUID, payload: StaffArchiveCommand, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Remove a staff member from the clinic roster: archive + deactivate, never a row delete,
    so appointments, clinical records and audit history keep their author."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    clinic_id = session["clinic_id"]
    if user_id == session["user_id"]:
        raise _error("INVALID_INPUT", "You cannot remove your own account.", status.HTTP_400_BAD_REQUEST)
    target = _lifecycle_target(db, session, user_id)
    if target["archived_at"] is not None:
        raise _error("CONFLICT", "This staff member has already been removed.", status.HTTP_409_CONFLICT)
    if target["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The staff record changed before this command.", status.HTTP_409_CONFLICT)
    # Only an active owner may archive an owner and nobody archives themselves, so the last
    # active owner can only be lost to two owners removing each other at once; the 0043
    # users_keep_active_owner trigger serializes that race and rejects the second (or Postgres
    # aborts one side as a deadlock, since each also revokes the other's locked session).
    try:
        row = db.execute(text("""
            UPDATE users SET archived_at = now(), status = 'deactivated', version = version + 1, updated_at = now()
            WHERE clinic_id = :clinic_id AND id = :user_id AND archived_at IS NULL
            RETURNING id, status, archived_at, version, updated_at
        """), {"clinic_id": clinic_id, "user_id": user_id}).mappings().one()
        _revoke_user_sessions(db, user_id)
        db.execute(text("UPDATE password_reset_tokens SET consumed_at = now() WHERE user_id = :user_id AND consumed_at IS NULL"), {"user_id": user_id})
        record_event(db, clinic_id=clinic_id, actor_user_id=session["user_id"], action="staff.user_archive", entity_type="user", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"previous_status": target["status"]})
        db.commit()
    except DBAPIError as exc:
        db.rollback()
        if "final active clinic owner" in str(exc):
            raise _error("LAST_OWNER_REQUIRED", "A clinic must retain one active owner.", status.HTTP_409_CONFLICT) from exc
        if getattr(exc.orig, "sqlstate", None) == "40P01":
            raise _error("CONFLICT", "Another staff change happened at the same time. Refresh and try again.", status.HTTP_409_CONFLICT) from exc
        raise
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.post("/users/{user_id}/restore")
def user_restore(user_id: UUID, payload: StaffArchiveCommand, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Return a removed member to the roster as deactivated. Access only comes back through a
    deliberate Reactivate plus a fresh sign-in; roles assigned before removal are kept."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    target = _lifecycle_target(db, session, user_id)
    if target["archived_at"] is None or target["deleted_at"] is not None:
        raise _error("CONFLICT", "This staff member is not removed.", status.HTTP_409_CONFLICT)
    if target["version"] != payload.expected_version:
        raise _error("VERSION_CONFLICT", "The staff record changed before this command.", status.HTTP_409_CONFLICT)
    row = db.execute(text("""
        UPDATE users SET archived_at = NULL, status = 'deactivated', version = version + 1, updated_at = now()
        WHERE clinic_id = :clinic_id AND id = :user_id AND archived_at IS NOT NULL
        RETURNING id, status, archived_at, version, updated_at
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().one()
    _revoke_user_sessions(db, user_id)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.user_restore", entity_type="user", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


# User references without a foreign key; FK'd ones are read from the catalog in _user_has_history.
# audit_events is left out on purpose: its rows are kept and simply outlive the account.
_UNLINKED_USER_COLUMNS = (
    ("appointment_history", "actor_user_id"), ("clinical_tool_states", "updated_by_user_id"),
    ("encounter_forms", "created_by"), ("follow_up_tasks", "assignee_user_id"),
    ("internal_tasks", "assignee_user_id"), ("internal_tasks", "created_by"),
    ("inventory_transfer_lines", "checked_by_user_id"), ("inventory_transfers", "cancelled_by_user_id"),
    ("inventory_transfers", "handed_over_by_user_id"), ("inventory_transfers", "received_by_user_id"),
    ("invoices", "voided_by_user_id"), ("patient_admissions", "created_by"),
    ("reusable_sections", "created_by"), ("theme_instances", "created_by"),
    ("upgrade_requests", "decided_by_user_id"), ("website_posts", "author_user_id"),
    ("website_versions", "created_by"),
)


def _user_has_history(db: Session, user_id: UUID) -> bool:
    """True when any business record points at the user. FKs that cascade (sessions, roles,
    scopes, MFA) don't count; RESTRICT and SET NULL ones do, so a delete never strips authorship."""
    columns = list(_UNLINKED_USER_COLUMNS) + [tuple(row) for row in db.execute(text("""
        SELECT k.conrelid::regclass::text, quote_ident(a.attname)
        FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = ANY(k.conkey)
        WHERE k.contype = 'f' AND k.confrelid = 'users'::regclass AND k.confdeltype IN ('n', 'r', 'a')
          AND a.attname <> 'clinic_id'
    """)).all()]
    return any(
        db.execute(text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {column} = :user_id)"), {"user_id": user_id}).scalar_one()
        for table, column in columns
    )


@router.delete("/users/{user_id}")
def user_delete(user_id: UUID, request: Request, expected_version: int = Query(ge=1), db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Permanently delete a removed staff member. Without history the row is deleted; with history
    (appointments, invoices, notes...) the login is scrubbed and the row kept, so those records
    still show who did them, and the person leaves the Removed staff list."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    target = _lifecycle_target(db, session, user_id)
    if target["archived_at"] is None or target["deleted_at"] is not None:
        raise _error("CONFLICT", "Remove this staff member first; only removed staff can be deleted.", status.HTTP_409_CONFLICT)
    if target["version"] != expected_version:
        raise _error("VERSION_CONFLICT", "The staff record changed before this command.", status.HTTP_409_CONFLICT)
    if db.execute(text("SELECT is_platform_admin FROM users WHERE id = :id"), {"id": user_id}).scalar_one():
        raise _error("FORBIDDEN", "Platform administrators cannot be deleted from a clinic.", status.HTTP_403_FORBIDDEN)
    email = db.execute(text("SELECT normalized_email FROM users WHERE id = :id"), {"id": user_id}).scalar_one()
    params = {"clinic_id": session["clinic_id"], "user_id": user_id}
    mode = "anonymized" if _user_has_history(db, user_id) else "deleted"
    if mode == "deleted":
        db.execute(text("DELETE FROM users WHERE clinic_id = :clinic_id AND id = :user_id AND archived_at IS NOT NULL"), params)
    else:
        for table in ("user_roles", "user_branch_scopes", "user_specialty_scopes", "access_tokens", "browser_push_subscriptions"):
            db.execute(text(f"DELETE FROM {table} WHERE clinic_id = :clinic_id AND user_id = :user_id"), params)
        for table in ("sessions", "password_reset_tokens", "mfa_methods", "recovery_codes"):
            db.execute(text(f"DELETE FROM {table} WHERE user_id = :user_id"), params)
        db.execute(text("""
            UPDATE users SET normalized_email = 'deleted+' || id || '@deleted.invalid', password_hash = :pw,
                   status = 'deactivated', deleted_at = now(), version = version + 1, updated_at = now()
            WHERE clinic_id = :clinic_id AND id = :user_id AND archived_at IS NOT NULL
        """), {**params, "pw": hash_password(new_opaque_token())})
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.user_delete", entity_type="user", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"email": email, "mode": mode})
    db.commit()
    return {"data": {"id": user_id, "deleted": True, "mode": mode}, "meta": {"request_id": request.state.request_id}}


@router.delete("/invitations/{invitation_id}")
def invitation_revoke(invitation_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    row = db.execute(text("UPDATE staff_invitations SET revoked_at = now() WHERE clinic_id = :clinic_id AND id = :id AND consumed_at IS NULL AND revoked_at IS NULL RETURNING id, revoked_at"), {"clinic_id": session["clinic_id"], "id": invitation_id}).mappings().one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Invitation not found or already closed.", status.HTTP_404_NOT_FOUND)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.invitation_revoke", entity_type="staff_invitation", entity_id=invitation_id, outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.delete("/invitations/{invitation_id}/permanent")
def invitation_delete(invitation_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Remove a closed (revoked or expired) invitation from the list. Pending invitations must be
    cancelled first and accepted ones are kept; the audit event preserves the history."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    row = db.execute(text("""
        DELETE FROM staff_invitations
        WHERE clinic_id = :clinic_id AND id = :id AND consumed_at IS NULL
          AND (revoked_at IS NOT NULL OR expires_at <= now())
        RETURNING id, intended_role
    """), {"clinic_id": session["clinic_id"], "id": invitation_id}).mappings().one_or_none()
    if row is None:
        raise _error("CONFLICT", "Only cancelled or expired invitations can be deleted.", status.HTTP_409_CONFLICT)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.invitation_delete", entity_type="staff_invitation", entity_id=invitation_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"role_name": row["intended_role"]})
    db.commit()
    return {"data": {"id": row["id"], "deleted": True}, "meta": {"request_id": request.state.request_id}}


@router.get("/users/{user_id}/roles")
def user_roles(user_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "staff.read")
    rows = db.execute(text("""
        SELECT r.id, r.name, r.is_system FROM user_roles ur JOIN roles r ON r.id = ur.role_id
        WHERE ur.clinic_id = :clinic_id AND ur.user_id = :user_id ORDER BY r.name
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().all()
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id}}


@router.post("/users/{user_id}/roles", status_code=status.HTTP_201_CREATED)
def user_role_add(user_id: UUID, payload: RoleAssignment, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    # An owner may change their own roles (e.g. hand the clinic to a co-owner); the remove and
    # set paths still guarantee one active owner. Everyone else still needs a second person.
    actor_is_owner = _is_owner(db, session["clinic_id"], session["user_id"])
    if user_id == session["user_id"] and not actor_is_owner:
        raise _error("FORBIDDEN", "Only an owner can change their own roles.", status.HTTP_403_FORBIDDEN)
    assigns_owner = db.execute(text("SELECT 1 FROM roles WHERE id = :role_id AND clinic_id IS NULL AND name = 'owner'"), {"role_id": payload.role_id}).scalar_one_or_none() is not None
    if assigns_owner and not actor_is_owner:
        raise _error("FORBIDDEN", "Only an owner can assign the owner role.", status.HTTP_403_FORBIDDEN)
    try:
        inserted = db.execute(text(f"""
            INSERT INTO user_roles (clinic_id, user_id, role_id, assigned_by)
            SELECT :clinic_id, u.id, r.id, :actor
            FROM users u CROSS JOIN roles r
            WHERE u.id = :user_id AND u.clinic_id = :clinic_id
              AND u.status = 'active' AND u.archived_at IS NULL
              AND r.id = :role_id AND (r.clinic_id = :clinic_id OR (r.clinic_id IS NULL AND {_NOT_OVERRIDDEN}))
            RETURNING role_id
        """), {"clinic_id": session["clinic_id"], "user_id": user_id, "role_id": payload.role_id, "actor": session["user_id"]}).scalar_one_or_none()
        if inserted is None:
            raise IntegrityError("role not found", params=None, orig=None)
    except IntegrityError as exc:
        db.rollback()
        raise _error("NOT_FOUND", "User or role not found, or role already assigned.", status.HTTP_409_CONFLICT) from exc
    _revoke_user_sessions(db, user_id)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.role_assign", entity_type="user_role", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"role_id": str(payload.role_id)})
    db.commit()
    return {"data": {"user_id": user_id, "role_id": payload.role_id, "assigned": True}, "meta": {"request_id": request.state.request_id}}


@router.delete("/users/{user_id}/roles/{role_id}")
def user_role_remove(user_id: UUID, role_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    actor_is_owner = _is_owner(db, session["clinic_id"], session["user_id"])
    if user_id == session["user_id"] and not actor_is_owner:
        raise _error("FORBIDDEN", "Only an owner can change their own roles.", status.HTTP_403_FORBIDDEN)
    owner_state = db.execute(text("""
        SELECT r.name = 'owner' AS is_owner
        FROM roles r
        WHERE r.id = :role_id AND (r.clinic_id = :clinic_id OR r.clinic_id IS NULL)
    """), {"clinic_id": session["clinic_id"], "role_id": role_id}).mappings().one_or_none()
    if owner_state and owner_state["is_owner"] and _active_owner_count(db, session["clinic_id"]) <= 1:
        raise _error("LAST_OWNER_REQUIRED", "A clinic must retain one active owner.", status.HTTP_409_CONFLICT)
    deleted = db.execute(text("DELETE FROM user_roles WHERE clinic_id = :clinic_id AND user_id = :user_id AND role_id = :role_id RETURNING role_id"), {"clinic_id": session["clinic_id"], "user_id": user_id, "role_id": role_id}).scalar_one_or_none()
    if deleted is None:
        raise _error("NOT_FOUND", "Role assignment not found.", status.HTTP_404_NOT_FOUND)
    _revoke_user_sessions(db, user_id)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.role_remove", entity_type="user_role", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"role_id": str(role_id)})
    db.commit()
    return {"data": {"user_id": user_id, "role_id": role_id, "assigned": False}, "meta": {"request_id": request.state.request_id}}


@router.put("/users/{user_id}/roles")
def user_roles_set(user_id: UUID, payload: RoleSetUpdate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    """Replace a staff member's whole role set in one transaction, so a move from owner to
    manager never leaves the account briefly without access."""
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    clinic_id = session["clinic_id"]
    target = db.execute(text("""
        SELECT id FROM users
        WHERE clinic_id = :clinic_id AND id = :user_id AND status = 'active' AND archived_at IS NULL
    """), {"clinic_id": clinic_id, "user_id": user_id}).scalar_one_or_none()
    if target is None:
        raise _error("NOT_FOUND", "Staff member not found or inactive.", status.HTTP_404_NOT_FOUND)
    role_names = {row["id"]: row["name"] for row in db.execute(text(f"""
        SELECT r.id, r.name FROM roles r
        WHERE r.clinic_id = :clinic_id OR (r.clinic_id IS NULL AND {_NOT_OVERRIDDEN})
    """), {"clinic_id": clinic_id}).mappings().all()}
    requested = set(payload.role_ids)
    if requested - role_names.keys():
        raise _error("INVALID_INPUT", "One or more roles do not exist in this clinic.", status.HTTP_400_BAD_REQUEST)
    actor_is_owner = _is_owner(db, clinic_id, session["user_id"])
    if user_id == session["user_id"] and not actor_is_owner:
        raise _error("FORBIDDEN", "Only an owner can change their own roles.", status.HTTP_403_FORBIDDEN)
    if "owner" in {role_names[role_id] for role_id in requested} and not actor_is_owner:
        raise _error("FORBIDDEN", "Only an owner can assign the owner role.", status.HTTP_403_FORBIDDEN)
    current = set(db.execute(text("""
        SELECT role_id FROM user_roles WHERE clinic_id = :clinic_id AND user_id = :user_id
    """), {"clinic_id": clinic_id, "user_id": user_id}).scalars().all())
    added, removed = requested - current, current - requested
    owner_role_ids = {role_id for role_id, name in role_names.items() if name == "owner"}
    if removed & owner_role_ids and _active_owner_count(db, clinic_id) <= 1:
        raise _error("LAST_OWNER_REQUIRED", "A clinic must retain one active owner.", status.HTTP_409_CONFLICT)
    for role_id in removed:
        db.execute(text("""
            DELETE FROM user_roles WHERE clinic_id = :clinic_id AND user_id = :user_id AND role_id = :role_id
        """), {"clinic_id": clinic_id, "user_id": user_id, "role_id": role_id})
    for role_id in added:
        db.execute(text("""
            INSERT INTO user_roles (clinic_id, user_id, role_id, assigned_by)
            VALUES (:clinic_id, :user_id, :role_id, :actor)
            ON CONFLICT DO NOTHING
        """), {"clinic_id": clinic_id, "user_id": user_id, "role_id": role_id, "actor": session["user_id"]})
    changed = bool(added or removed)
    if changed:
        _revoke_user_sessions(db, user_id)
        record_event(db, clinic_id=clinic_id, actor_user_id=session["user_id"], action="staff.roles_set", entity_type="user_role", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"role_ids": sorted(str(role_id) for role_id in requested), "added": sorted(str(role_id) for role_id in added), "removed": sorted(str(role_id) for role_id in removed)})
    db.commit()
    return {"data": {"user_id": user_id, "role_ids": sorted(str(role_id) for role_id in requested), "changed": changed}, "meta": {"request_id": request.state.request_id}}


@router.get("/users/{user_id}/branch-scopes")
def branch_scope_list(user_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _authorized(db, session_token, "staff.read")
    rows = db.execute(text("""
        SELECT s.branch_id AS id, b.name, s.branch_id, s.created_at
        FROM user_branch_scopes s
        JOIN branches b ON b.id = s.branch_id AND b.clinic_id = s.clinic_id
        WHERE s.clinic_id = :clinic_id AND s.user_id = :user_id
        ORDER BY b.name
    """), {"clinic_id": session["clinic_id"], "user_id": user_id}).mappings().all()
    db.commit()
    return {"data": [dict(row) for row in rows], "meta": {"request_id": request.state.request_id}}


@router.post("/users/{user_id}/branch-scopes", status_code=status.HTTP_201_CREATED)
def branch_scope_add(user_id: UUID, payload: BranchScopeCreate, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    try:
        row = db.execute(text("""
            INSERT INTO user_branch_scopes (clinic_id, user_id, branch_id)
            SELECT :clinic_id, u.id, b.id
            FROM users u CROSS JOIN branches b
            WHERE u.id = :user_id AND u.clinic_id = :clinic_id
              AND u.status = 'active' AND u.archived_at IS NULL
              AND b.id = :branch_id AND b.clinic_id = :clinic_id
              AND b.status = 'active' AND b.archived_at IS NULL
            RETURNING branch_id, created_at
        """), {"clinic_id": session["clinic_id"], "user_id": user_id, "branch_id": payload.branch_id}).mappings().one_or_none()
        if row is None:
            raise IntegrityError("user or branch is inactive or not found", params=None, orig=None)
    except IntegrityError as exc:
        db.rollback()
        raise _error("NOT_FOUND", "User or branch not found, or scope already exists.", status.HTTP_409_CONFLICT) from exc
    _revoke_user_sessions(db, user_id)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.branch_scope_add", entity_type="user_branch_scope", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"branch_id": str(payload.branch_id)})
    db.commit()
    return {"data": dict(row), "meta": {"request_id": request.state.request_id}}


@router.delete("/users/{user_id}/branch-scopes/{branch_id}")
def branch_scope_remove(user_id: UUID, branch_id: UUID, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    session = _write_authorized(db, request, session_token, "staff.manage", csrf_token)
    deleted = db.execute(text("DELETE FROM user_branch_scopes WHERE clinic_id = :clinic_id AND user_id = :user_id AND branch_id = :branch_id RETURNING branch_id"), {"clinic_id": session["clinic_id"], "user_id": user_id, "branch_id": branch_id}).scalar_one_or_none()
    if deleted is None:
        raise _error("NOT_FOUND", "Branch scope not found.", status.HTTP_404_NOT_FOUND)
    _revoke_user_sessions(db, user_id)
    record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="staff.branch_scope_remove", entity_type="user_branch_scope", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id), metadata={"branch_id": str(branch_id)})
    db.commit()
    return {"data": {"user_id": user_id, "branch_id": branch_id, "scoped": False}, "meta": {"request_id": request.state.request_id}}
