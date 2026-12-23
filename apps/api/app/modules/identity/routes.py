from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.tenant import set_tenant_context
from app.modules.audit.service import record_event
from app.db.session import get_db
from app.modules.identity.schemas import InvitationConsumeRequest, InvitationCreateRequest, LoginRequest, ManualResetConsumeRequest, MfaEnrollResponse, MfaRecoveryRequest, MfaVerifyRequest, SessionRevokeRequest
from app.modules.identity.service import (
    AuthenticationError,
    PasswordPolicyError,
    SessionError,
    TokenError,
    authenticate,
    MfaAlreadyEnrolledError,
    begin_mfa_enrollment,
    complete_mfa,
    consume_manual_reset,
    consume_staff_invitation,
    create_staff_invitation,
    get_session,
    recover_mfa,
    revoke_session,
    verify_csrf,
)
from app.core.security import hash_token, new_csrf_token

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _error(code: str, message: str, status_code: int, fields: object | None = None) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error": {"code": code, "message": message, "fields": fields}})


def _set_session_cookies(response: Response, session_token: str, csrf_token: str, clinic_id: UUID | None = None) -> None:
    settings = get_settings()
    secure = settings.app_env in {"staging", "production"}
    max_age = 60 * 60 * 24 if clinic_id is None else 60 * 60 * 24 * 7
    common = {"secure": secure, "httponly": True, "samesite": "lax", "path": "/", "max_age": max_age}
    if settings.cookie_domain:
        common["domain"] = settings.cookie_domain
    response.set_cookie(settings.session_cookie_name, session_token, **common)
    response.set_cookie("csrf_token", csrf_token, secure=secure, httponly=False, samesite="lax", path="/", max_age=max_age, domain=settings.cookie_domain or None)


def _clear_session_cookies(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(settings.session_cookie_name, domain=settings.cookie_domain or None, path="/")
    response.delete_cookie("csrf_token", domain=settings.cookie_domain or None, path="/")


def _validate_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin or not get_settings().origin_allowed(origin):
        raise _error("CSRF_ORIGIN_REJECTED", "The request origin is not allowed.", status.HTTP_403_FORBIDDEN)


def _session_or_401(db: Session, session_token: str | None, require_mfa: bool = True) -> dict:
    if not session_token:
        raise _error("SESSION_EXPIRED", "Your session has expired.", status.HTTP_401_UNAUTHORIZED)
    try:
        session = get_session(db, session_token)
    except SessionError as exc:
        raise _error(exc.code, "Your session has expired.", status.HTTP_401_UNAUTHORIZED) from exc
    if require_mfa and not session["mfa_verified"]:
        raise _error("MFA_REQUIRED", "Complete MFA before continuing.", status.HTTP_401_UNAUTHORIZED)
    return session


@router.post("/login")
def login(payload: LoginRequest, response: Response, request: Request, db: Session = Depends(get_db)) -> dict:
    import logging
    _validate_origin(request)
    try:
        result = authenticate(db, payload.email, payload.password, request.client.host if request.client else "unknown", request.headers.get("user-agent"))
        if result.clinic_id is not None:
            set_tenant_context(db, result.clinic_id, result.user_id)
            try:
                record_event(db, clinic_id=result.clinic_id, actor_user_id=result.user_id, action="auth.login", entity_type="session", entity_id=None, outcome="success", request_id=UUID(request.state.request_id))
            except Exception:
                logging.getLogger("healthcare.auth").warning("audit_record_failed_during_login request_id=%s user_id=%s", request.state.request_id, result.user_id, exc_info=True)
        _set_session_cookies(response, result.session_token, result.csrf_token, result.clinic_id)
        db.commit()
        return {"data": {"mfa_required": result.mfa_required, "mfa_enrollment_required": result.mfa_enrollment_required, "user_id": result.user_id, "display_name": result.display_name}, "meta": {"request_id": request.state.request_id}}
    except AuthenticationError as exc:
        db.rollback()
        raise _error(exc.code, "The email or password is not correct.", status.HTTP_401_UNAUTHORIZED) from exc
    except Exception as exc:
        logging.getLogger("healthcare.auth").exception("login_transient_failure request_id=%s", request.state.request_id)
        db.rollback()
        raise _error("LOGIN_UNAVAILABLE", "Login is temporarily unavailable. Please try again.", status.HTTP_503_SERVICE_UNAVAILABLE) from exc


@router.post("/logout")
def logout(response: Response, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _validate_origin(request)
    session = _session_or_401(db, session_token, require_mfa=False)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
    except SessionError as exc:
        raise _error("CSRF_INVALID", "The CSRF token is invalid.", status.HTTP_403_FORBIDDEN) from exc
    import logging
    revoke_session(db, session_token or "")
    if session["clinic_id"] is not None:
        set_tenant_context(db, session["clinic_id"], session["user_id"])
        try:
            record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="auth.logout", entity_type="session", entity_id=None, outcome="success", request_id=UUID(request.state.request_id))
        except Exception:
            logging.getLogger("healthcare.auth").warning("audit_record_failed_during_logout request_id=%s", request.state.request_id, exc_info=True)
    db.commit()
    _clear_session_cookies(response)
    return {"data": {"logged_out": True}, "meta": {"request_id": request.state.request_id}}


@router.get("/me")
def me(request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    session = _session_or_401(db, session_token)
    permissions: list[str] = []
    clinic_slug = None
    if session["clinic_id"] is not None:
        row = db.execute(text("""
            SELECT
                c.slug,
                ARRAY(
                    SELECT DISTINCT rp.permission_code
                    FROM user_roles ur
                    JOIN role_permissions rp ON rp.role_id = ur.role_id
                    WHERE ur.clinic_id = :clinic_id AND ur.user_id = :user_id
                ) AS role_permissions,
                ARRAY(
                    SELECT DISTINCT jsonb_object_keys(s.permissions)
                    FROM support_access_sessions s
                    WHERE s.clinic_id = :clinic_id
                      AND s.revoked_at IS NULL
                      AND s.starts_at <= now()
                      AND s.expires_at > now()
                      AND s.permissions IS NOT NULL
                      AND s.id::text = NULLIF(current_setting('app.support_access_id', true), '')
                ) AS support_permissions
            FROM clinics c
            WHERE c.id = :clinic_id
        """), {"clinic_id": session["clinic_id"], "user_id": session["user_id"]}).mappings().one_or_none()
        if row is not None:
            clinic_slug = row["slug"]
            permissions = sorted(set(row["role_permissions"]).union(row["support_permissions"]))
    if not get_settings().can_access_website(session.get("normalized_email")):
        permissions = [code for code in permissions if not code.startswith("website.")]
    db.commit()
    return {"data": {"user_id": session["user_id"], "clinic_id": session["clinic_id"], "clinic_slug": clinic_slug, "display_name": session["display_name"], "email": session["normalized_email"], "is_platform_admin": bool(session.get("is_platform_admin", False)), "permissions": permissions}, "meta": {"request_id": request.state.request_id}}


@router.post("/csrf")
def csrf_refresh(response: Response, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session")) -> dict:
    """Re-issue the CSRF cookie to match the current session, fixing desync."""
    _validate_origin(request)
    session = _session_or_401(db, session_token)
    csrf_token = new_csrf_token()
    db.execute(text("UPDATE sessions SET csrf_token_hash = :csrf_hash WHERE id = :id"), {"csrf_hash": hash_token(csrf_token), "id": session["id"]})
    db.commit()
    settings = get_settings()
    secure = settings.app_env in {"staging", "production"}
    max_age = 60 * 60 * 24 if session["clinic_id"] is None else 60 * 60 * 24 * 7
    response.set_cookie("csrf_token", csrf_token, secure=secure, httponly=False, samesite="lax", path="/", max_age=max_age, domain=settings.cookie_domain or None)
    return {"data": {"refreshed": True, "csrf_token": csrf_token}, "meta": {"request_id": request.state.request_id}}


@router.post("/sessions/revoke")
def sessions_revoke(payload: SessionRevokeRequest, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _validate_origin(request)
    session = _session_or_401(db, session_token)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
    except SessionError as exc:
        raise _error("CSRF_INVALID", "The CSRF token is invalid.", status.HTTP_403_FORBIDDEN) from exc
    revoked = db.execute(text("""
        UPDATE sessions SET revoked_at = now()
        WHERE id = :session_id AND user_id = :user_id AND revoked_at IS NULL
        RETURNING id, revoked_at
    """), {"session_id": payload.session_id, "user_id": session["user_id"]}).mappings().one_or_none()
    if revoked is None:
        raise _error("NOT_FOUND", "Session not found or already revoked.", status.HTTP_404_NOT_FOUND)
    if session["clinic_id"] is not None:
        set_tenant_context(db, session["clinic_id"], session["user_id"])
        record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="auth.session_revoke", entity_type="session", entity_id=payload.session_id, outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return {"data": {"session_id": revoked["id"], "revoked": True}, "meta": {"request_id": request.state.request_id}}


@router.post("/manual-reset/consume")
def manual_reset_consume(payload: ManualResetConsumeRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    try:
        user_id = consume_manual_reset(db, payload.token, payload.new_password)
        clinic_id = db.execute(text("SELECT clinic_id FROM users WHERE id = :user_id"), {"user_id": user_id}).scalar_one_or_none()
        if clinic_id is not None:
            set_tenant_context(db, clinic_id, user_id)
            record_event(db, clinic_id=clinic_id, actor_user_id=user_id, action="auth.password_reset", entity_type="user", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id))
        db.commit()
        return {"data": {"reset": True}, "meta": {"request_id": request.state.request_id}}
    except PasswordPolicyError as exc:
        db.rollback()
        raise _error(exc.code, "Password does not meet policy.", status.HTTP_400_BAD_REQUEST, fields={"new_password": "Must contain " + ", ".join(exc.violations)}) from exc
    except (TokenError, AuthenticationError) as exc:
        db.rollback()
        raise _error(exc.code, "The reset link is invalid or expired.", status.HTTP_400_BAD_REQUEST) from exc


@router.post("/mfa/enroll", response_model=MfaEnrollResponse)
def mfa_enroll(request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> MfaEnrollResponse:
    _validate_origin(request)
    session = _session_or_401(db, session_token, require_mfa=False)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
    except SessionError as exc:
        raise _error("CSRF_INVALID", "The CSRF token is invalid.", status.HTTP_403_FORBIDDEN) from exc
    try:
        secret, codes = begin_mfa_enrollment(db, session["user_id"], mfa_verified=bool(session.get("mfa_verified")))
    except MfaAlreadyEnrolledError as exc:
        db.rollback()
        raise _error(exc.code, "Verify your existing authenticator (or use a recovery code) before enrolling a new one.", status.HTTP_409_CONFLICT) from exc
    if session["clinic_id"] is not None:
        set_tenant_context(db, session["clinic_id"], session["user_id"])
        record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="auth.mfa_enroll", entity_type="mfa_method", entity_id=None, outcome="success", request_id=UUID(request.state.request_id))
    db.commit()
    return MfaEnrollResponse(secret=secret, recovery_codes=codes)


@router.post("/mfa/verify")
def mfa_verify(payload: MfaVerifyRequest, response: Response, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _validate_origin(request)
    session = _session_or_401(db, session_token, require_mfa=False)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
        rotation = complete_mfa(db, session, payload.code)
        if session["clinic_id"] is not None:
            set_tenant_context(db, session["clinic_id"], session["user_id"])
            record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="auth.mfa_verify", entity_type="session", entity_id=None, outcome="success", request_id=UUID(request.state.request_id))
        # Stage the rotated cookies before committing (as /login does): if the
        # commit fails we roll back and the old session stays valid, instead of
        # rotating the session in the DB but never delivering the new token.
        _set_session_cookies(response, rotation.session_token, rotation.csrf_token, session["clinic_id"])
        db.commit()
    except (SessionError, AuthenticationError) as exc:
        db.rollback()
        raise _error("MFA_INVALID", "The MFA code is invalid.", status.HTTP_401_UNAUTHORIZED) from exc
    return {"data": {"verified": True}, "meta": {"request_id": request.state.request_id}}


@router.post("/mfa/recover")
def mfa_recover(payload: MfaRecoveryRequest, response: Response, request: Request, db: Session = Depends(get_db), session_token: str | None = Cookie(default=None, alias="healthcare_session"), csrf_token: str | None = Header(default=None, alias="X-CSRF-Token")) -> dict:
    _validate_origin(request)
    session = _session_or_401(db, session_token, require_mfa=False)
    if not csrf_token:
        raise _error("CSRF_REQUIRED", "A CSRF token is required.", status.HTTP_403_FORBIDDEN)
    try:
        verify_csrf(session, csrf_token)
        rotation = recover_mfa(db, session, payload.code)
        if session["clinic_id"] is not None:
            set_tenant_context(db, session["clinic_id"], session["user_id"])
            record_event(db, clinic_id=session["clinic_id"], actor_user_id=session["user_id"], action="auth.mfa_recover", entity_type="session", entity_id=None, outcome="success", request_id=UUID(request.state.request_id))
        db.commit()
        _set_session_cookies(response, rotation.session_token, rotation.csrf_token, session["clinic_id"])
    except (SessionError, AuthenticationError) as exc:
        db.rollback()
        raise _error("MFA_INVALID", "The recovery code is invalid.", status.HTTP_401_UNAUTHORIZED) from exc
    return {"data": {"verified": True}, "meta": {"request_id": request.state.request_id}}


@router.post("/manual-invite/consume")
def manual_invite_consume(payload: InvitationConsumeRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    try:
        user_id = consume_staff_invitation(db, payload.token, payload.password, payload.display_name)
        clinic_id = db.execute(text("SELECT clinic_id FROM users WHERE id = :user_id"), {"user_id": user_id}).scalar_one_or_none()
        if clinic_id is not None:
            set_tenant_context(db, clinic_id, user_id)
            record_event(db, clinic_id=clinic_id, actor_user_id=user_id, action="auth.invitation_consume", entity_type="user", entity_id=user_id, outcome="success", request_id=UUID(request.state.request_id))
            invite_row = db.execute(text("""
                SELECT si.invited_by, u.display_name AS new_user_name
                FROM staff_invitations si
                JOIN users u ON u.id = :user_id
                WHERE si.clinic_id = :clinic_id
                  AND si.intended_normalized_email = u.normalized_email
                  AND si.consumed_at IS NOT NULL
                ORDER BY si.consumed_at DESC LIMIT 1
            """), {"clinic_id": clinic_id, "user_id": user_id}).mappings().one_or_none()
            if invite_row and invite_row["invited_by"]:
                db.execute(text("""
                    INSERT INTO notifications (clinic_id, user_id, kind, title, body)
                    VALUES (:clinic_id, :user_id, 'staff.invitation_accepted', 'New team member joined', :body)
                """), {"clinic_id": clinic_id, "user_id": invite_row["invited_by"], "body": f"{invite_row['new_user_name']} has accepted the invitation and created their account."})
        db.commit()
        return {"data": {"user_id": user_id, "activated": True}, "meta": {"request_id": request.state.request_id}}
    except PasswordPolicyError as exc:
        db.rollback()
        raise _error(exc.code, "Password does not meet policy.", status.HTTP_400_BAD_REQUEST, fields={"password": "Must contain " + ", ".join(exc.violations)}) from exc
    except (TokenError, AuthenticationError) as exc:
        db.rollback()
        raise _error("INVALID_INVITATION", "The invitation is invalid or expired.", status.HTTP_400_BAD_REQUEST) from exc
