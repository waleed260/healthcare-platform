from __future__ import annotations

import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.tenant import set_tenant_context
from app.core.security import (
    encrypt_field,
    generate_recovery_codes,
    generate_totp_secret,
    hash_ip,
    hash_recovery_code,
    hash_token,
    hash_password,
    new_csrf_token,
    new_opaque_token,
    utc_now,
    verify_password,
    verify_totp,
)


class AuthenticationError(RuntimeError):
    code = "INVALID_CREDENTIALS"


class SessionError(RuntimeError):
    code = "SESSION_EXPIRED"


class TokenError(RuntimeError):
    code = "INVALID_TOKEN"


class PasswordPolicyError(RuntimeError):
    code = "WEAK_PASSWORD"

    def __init__(self, violations: list[str]):
        self.violations = violations
        super().__init__(", ".join(violations))


def _validate_password_policy(password: str) -> None:
    violations: list[str] = []
    if len(password) < 12:
        violations.append("at least 12 characters")
    if password.lower() == password:
        violations.append("at least one uppercase letter")
    if password.upper() == password:
        violations.append("at least one lowercase letter")
    if not any(c.isdigit() for c in password):
        violations.append("at least one digit")
    if violations:
        raise PasswordPolicyError(violations)


@dataclass(frozen=True)
class LoginResult:
    session_token: str
    csrf_token: str
    user_id: UUID
    clinic_id: UUID | None
    display_name: str
    mfa_required: bool
    mfa_enrollment_required: bool


@dataclass(frozen=True)
class SessionRotation:
    session_token: str
    csrf_token: str


def normalize_email(email: str) -> str:
    return email.strip().casefold()


# Across all IPs: this many failures within the window lock the account for 15 minutes.
ACCOUNT_FAILURE_THRESHOLD = 20
ACCOUNT_FAILURE_WINDOW = timedelta(hours=1)


def _record_failure(bucket_key: str, *, threshold: int = 5, window: timedelta | None = None) -> None:
    """Persist a failed-attempt increment in its OWN short transaction.

    The login route rolls back the request transaction whenever authentication
    fails, so recording the failure on that same session would be undone by the
    rollback and the 5-attempt lockout could never trigger. We therefore commit
    the increment on an independent session. ``auth_rate_limit_buckets`` carries
    no ``clinic_id`` and no RLS policy, so it is safe to touch without tenant
    context. The atomic ``ON CONFLICT ... failure_count + 1`` upsert keeps
    concurrent failures from losing increments. With ``window`` the count restarts
    once the first counted failure is older than the window.
    """
    from app.db.session import SessionLocal

    now = utc_now()
    session = SessionLocal()
    try:
        session.execute(
            text("""
                INSERT INTO auth_rate_limit_buckets (bucket_key, failure_count, first_failure_at, updated_at)
                VALUES (:bucket_key, 1, :now, :now)
                ON CONFLICT (bucket_key) DO UPDATE SET
                    failure_count = CASE WHEN auth_rate_limit_buckets.first_failure_at < :window_start
                                         THEN 1 ELSE auth_rate_limit_buckets.failure_count + 1 END,
                    first_failure_at = CASE WHEN auth_rate_limit_buckets.first_failure_at < :window_start
                                            THEN :now ELSE auth_rate_limit_buckets.first_failure_at END,
                    locked_until = CASE
                        WHEN auth_rate_limit_buckets.first_failure_at >= :window_start
                             AND auth_rate_limit_buckets.failure_count + 1 >= :threshold THEN :locked_until
                        ELSE auth_rate_limit_buckets.locked_until
                    END,
                    updated_at = :now
            """),
            {"bucket_key": bucket_key, "now": now, "locked_until": now + timedelta(minutes=15), "threshold": threshold,
             # No window: every recorded failure counts (window starts at the epoch).
             "window_start": now - window if window else datetime(1970, 1, 1, tzinfo=UTC)},
        )
        session.commit()
    except Exception:
        # Best effort: a hiccup recording the failure must not turn the caller's
        # invalid-credentials 401 into a 500 (which would also be an enumeration
        # signal). The worst case is one un-counted attempt, not a broken login.
        session.rollback()
    finally:
        session.close()


def _is_locked(db: Session, bucket_key: str) -> bool:
    locked_until = db.execute(
        text("SELECT locked_until FROM auth_rate_limit_buckets WHERE bucket_key = :bucket_key"),
        {"bucket_key": bucket_key},
    ).scalar_one_or_none()
    return locked_until is not None and locked_until > utc_now()


def _clear_failure(db: Session, bucket_key: str) -> None:
    db.execute(text("DELETE FROM auth_rate_limit_buckets WHERE bucket_key = :bucket_key"), {"bucket_key": bucket_key})


def authenticate(db: Session, email: str, password: str, ip_address: str, user_agent: str | None) -> LoginResult:
    normalized_email = normalize_email(email)
    bucket_key = hash_token(f"account:{normalized_email}:ip:{ip_address}")
    # Per-account bucket: rotating IPs must not give unlimited guesses at one password.
    account_key = hash_token(f"account:{normalized_email}")
    if _is_locked(db, bucket_key) or _is_locked(db, account_key):
        raise AuthenticationError()
    user = db.execute(
        text("""
            SELECT u.id, u.clinic_id, u.display_name, u.password_hash, u.status, u.is_platform_admin
            FROM users u
            LEFT JOIN clinics c ON c.id = u.clinic_id
            WHERE u.normalized_email = :email
              AND u.status = 'active'
              AND (u.clinic_id IS NULL OR (c.status = 'active' AND c.archived_at IS NULL))
        """),
        {"email": normalized_email},
    ).mappings().one_or_none()
    if user is None or not verify_password(user["password_hash"], password):
        _record_failure(bucket_key)
        _record_failure(account_key, threshold=ACCOUNT_FAILURE_THRESHOLD, window=ACCOUNT_FAILURE_WINDOW)
        raise AuthenticationError()

    _clear_failure(db, bucket_key)
    _clear_failure(db, account_key)
    return _start_session(db, user, ip_address, user_agent)


def authenticate_external(db: Session, email: str, ip_address: str, user_agent: str | None) -> LoginResult:
    """Start a session for an already-provisioned active user whose email an external IdP has verified.

    No account is created here: clinics onboard staff by invitation. MFA policy is unchanged.
    """
    normalized_email = normalize_email(email)
    user = db.execute(
        text("""
            SELECT u.id, u.clinic_id, u.display_name, u.password_hash, u.status, u.is_platform_admin
            FROM users u
            LEFT JOIN clinics c ON c.id = u.clinic_id
            WHERE u.normalized_email = :email
              AND u.status = 'active'
              AND (u.clinic_id IS NULL OR (c.status = 'active' AND c.archived_at IS NULL))
        """),
        {"email": normalized_email},
    ).mappings().one_or_none()
    if user is None:
        raise AuthenticationError()
    return _start_session(db, user, ip_address, user_agent)


def _start_session(db: Session, user: dict, ip_address: str, user_agent: str | None) -> LoginResult:
    now = utc_now()
    # Owner/MFA role discovery is tenant-scoped under forced RLS. Establish the
    # context only after the password has been verified and the user/clinic
    # relationship has been resolved above.
    if user["clinic_id"] is not None:
        set_tenant_context(db, user["clinic_id"], user["id"])
    session_token = new_opaque_token()
    csrf_token = new_csrf_token()
    mfa_state = db.execute(
        text("""
            SELECT EXISTS (
                SELECT 1 FROM mfa_methods
                WHERE user_id = :user_id AND enrolled_at IS NOT NULL
            ) AS mfa_enrolled
        """),
        {"user_id": user["id"]},
    ).mappings().one()
    mfa_enrolled = bool(mfa_state["mfa_enrolled"])
    # Platform admins and clinic owners can reach every patient record of a clinic (or of
    # all clinics), so they must enroll MFA before the session unlocks anything. Other roles
    # keep MFA opt-in: required only once they have enrolled it themselves.
    privileged = bool(user.get("is_platform_admin")) or (user["clinic_id"] is not None and db.execute(
        text("""
            SELECT EXISTS (
                SELECT 1 FROM user_roles ur JOIN roles r ON r.id = ur.role_id
                WHERE ur.clinic_id = :clinic_id AND ur.user_id = :user_id
                  AND r.name = 'owner' AND r.clinic_id IS NULL
            )
        """),
        {"clinic_id": user["clinic_id"], "user_id": user["id"]},
    ).scalar_one())
    mfa_enrollment_required = privileged and not mfa_enrolled
    mfa_required = mfa_enrolled or mfa_enrollment_required
    idle_duration = timedelta(minutes=30) if user["clinic_id"] is None else timedelta(hours=8)
    absolute_duration = timedelta(hours=24) if user["clinic_id"] is None else timedelta(days=7)
    db.execute(
        text("""
            INSERT INTO sessions
              (user_id, token_hash, csrf_token_hash, mfa_verified, ip_hash, user_agent,
               idle_expires_at, absolute_expires_at)
            VALUES (:user_id, :token_hash, :csrf_hash, :mfa_verified, :ip_hash, :user_agent,
                    :idle_expires_at, :absolute_expires_at)
        """),
        {
            "user_id": user["id"],
            "token_hash": hash_token(session_token),
            "csrf_hash": hash_token(csrf_token),
            "mfa_verified": not mfa_required,
            "ip_hash": hash_ip(ip_address),
            "user_agent": user_agent,
            "idle_expires_at": now + idle_duration,
            "absolute_expires_at": now + absolute_duration,
        },
    )
    db.execute(text("UPDATE users SET failed_login_count = 0, last_login_at = :now WHERE id = :id"), {"id": user["id"], "now": now})
    return LoginResult(session_token, csrf_token, user["id"], user["clinic_id"], user["display_name"], mfa_required, mfa_enrollment_required)


def revoke_session(db: Session, session_token: str) -> None:
    db.execute(text("UPDATE sessions SET revoked_at = :now WHERE token_hash = :token_hash"), {"now": utc_now(), "token_hash": hash_token(session_token)})


def get_session(db: Session, session_token: str) -> dict:
    now = utc_now()
    token_hash = hash_token(session_token)
    # No in-process cache: revocation, suspension and clinic status must take effect on every
    # API worker on the very next request, so the database is the only authority.
    session = db.execute(
        text("""
            SELECT s.id, s.user_id, s.csrf_token_hash, s.mfa_verified, s.idle_expires_at,
                   s.absolute_expires_at, s.ip_hash, s.user_agent, s.support_access_id,
                   u.is_platform_admin, COALESCE(u.clinic_id, support.clinic_id) AS clinic_id,
                   u.display_name, u.normalized_email,
                   set_config('app.support_access_id', COALESCE(s.support_access_id::text, ''), true) AS _cfg1,
                   set_config('app.clinic_id', COALESCE(COALESCE(u.clinic_id, support.clinic_id)::text, ''), true) AS _cfg2
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            LEFT JOIN clinics c ON c.id = u.clinic_id
            LEFT JOIN support_access_sessions support ON support.id = s.support_access_id
            WHERE s.token_hash = :token_hash AND s.revoked_at IS NULL
              AND u.status = 'active'
              AND (u.clinic_id IS NULL OR (c.status = 'active' AND c.archived_at IS NULL))
              AND s.idle_expires_at > :now AND s.absolute_expires_at > :now
              AND (
                  s.support_access_id IS NULL
                  OR (u.is_platform_admin AND support.revoked_at IS NULL AND support.starts_at <= now() AND support.expires_at > now())
              )
        """),
        {"token_hash": token_hash, "now": now},
    ).mappings().one_or_none()
    if session is None:
        raise SessionError()
    result = dict(session)
    idle_duration = timedelta(minutes=30) if result["clinic_id"] is None else timedelta(hours=8)
    remaining = (result["idle_expires_at"] - now).total_seconds()
    if remaining < idle_duration.total_seconds() * 0.5:
        new_idle = min(now + idle_duration, result["absolute_expires_at"])
        db.execute(text("UPDATE sessions SET last_seen_at = :now, idle_expires_at = :idle_expires_at WHERE id = :id"), {"id": result["id"], "now": now, "idle_expires_at": new_idle})
        result["idle_expires_at"] = new_idle
    return result


def verify_csrf(session: dict, csrf_token: str) -> None:
    # Constant-time comparison so a token mismatch cannot be probed by timing.
    if not hmac.compare_digest(hash_token(csrf_token), session["csrf_token_hash"].strip()):
        raise SessionError()


def rotate_session(db: Session, session: dict, *, mfa_verified: bool | None = None, support_access_id: UUID | None = None, clear_support_context: bool = False) -> SessionRotation:
    """Rotate the opaque session and CSRF token without extending absolute lifetime."""
    now = utc_now()
    session_token = new_opaque_token()
    csrf_token = new_csrf_token()
    absolute_expires_at = session["absolute_expires_at"]
    active_support_access_id = None if clear_support_context else (support_access_id or session.get("support_access_id"))
    idle_duration = timedelta(minutes=30) if session.get("clinic_id") is None else timedelta(hours=8)
    idle_expires_at = min(now + idle_duration, absolute_expires_at)
    db.execute(text("""
        INSERT INTO sessions
          (user_id, support_access_id, token_hash, csrf_token_hash, mfa_verified, ip_hash, user_agent, idle_expires_at, absolute_expires_at)
        VALUES (:user_id, :support_access_id, :token_hash, :csrf_hash, :mfa_verified, :ip_hash, :user_agent, :idle_expires_at, :absolute_expires_at)
    """), {"user_id": session["user_id"], "support_access_id": active_support_access_id, "token_hash": hash_token(session_token), "csrf_hash": hash_token(csrf_token), "mfa_verified": session["mfa_verified"] if mfa_verified is None else mfa_verified, "ip_hash": session.get("ip_hash") or hash_ip("unknown"), "user_agent": session.get("user_agent"), "idle_expires_at": idle_expires_at, "absolute_expires_at": absolute_expires_at})
    db.execute(text("UPDATE sessions SET revoked_at = :now WHERE id = :id AND revoked_at IS NULL"), {"now": now, "id": session["id"]})
    return SessionRotation(session_token=session_token, csrf_token=csrf_token)


def consume_manual_reset(db: Session, token: str, new_password: str) -> UUID:
    _validate_password_policy(new_password)
    now = utc_now()
    row = db.execute(
        text("SELECT id, user_id, expires_at, consumed_at FROM password_reset_tokens WHERE token_hash = :token_hash FOR UPDATE"),
        {"token_hash": hash_token(token)},
    ).mappings().one_or_none()
    if row is None or row["consumed_at"] is not None or row["expires_at"] <= now:
        raise TokenError()
    db.execute(text("UPDATE users SET password_hash = :password_hash, version = version + 1 WHERE id = :user_id"), {"password_hash": hash_password(new_password), "user_id": row["user_id"]})
    db.execute(text("UPDATE password_reset_tokens SET consumed_at = :now WHERE id = :id"), {"now": now, "id": row["id"]})
    db.execute(text("UPDATE sessions SET revoked_at = :now WHERE user_id = :user_id AND revoked_at IS NULL"), {"now": now, "user_id": row["user_id"]})
    return row["user_id"]


def create_manual_reset(db: Session, user_id: UUID) -> str:
    """Create a single-use reset secret; only its hash is persisted."""
    token = new_opaque_token()
    # Serialize issuance per user so concurrent owner actions cannot leave two
    # unconsumed reset links valid at the same time.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:user_id AS text), 0))"), {"user_id": user_id})
    db.execute(text("DELETE FROM password_reset_tokens WHERE user_id = :user_id AND consumed_at IS NULL"), {"user_id": user_id})
    db.execute(text("""
        INSERT INTO password_reset_tokens (user_id, token_hash, expires_at)
        VALUES (:user_id, :token_hash, :expires_at)
    """), {"user_id": user_id, "token_hash": hash_token(token), "expires_at": utc_now() + timedelta(hours=1)})
    return token


class MfaAlreadyEnrolledError(RuntimeError):
    code = "MFA_ALREADY_ENROLLED"


def _mfa_bucket(user_id: UUID) -> str:
    return hash_token(f"mfa:{user_id}")


def _check_mfa_code(db: Session, user_id: UUID, ok: bool) -> None:
    """Shared brute-force guard for TOTP and recovery codes: 5 failures lock the
    user's MFA step for 15 minutes (reuses the login lockout bucket table)."""
    bucket = _mfa_bucket(user_id)
    if _is_locked(db, bucket):
        raise AuthenticationError()
    if not ok:
        _record_failure(bucket)
        raise AuthenticationError()
    _clear_failure(db, bucket)


def begin_mfa_enrollment(db: Session, user_id: UUID, *, mfa_verified: bool = True) -> tuple[str, list[str]]:
    # A password-only session must not be able to replace an enrolled authenticator:
    # that would turn MFA into a password check. Re-enrollment needs a verified session.
    if not mfa_verified:
        enrolled = db.execute(
            text("SELECT EXISTS (SELECT 1 FROM mfa_methods WHERE user_id = :user_id AND enrolled_at IS NOT NULL)"),
            {"user_id": user_id},
        ).scalar_one()
        if enrolled:
            raise MfaAlreadyEnrolledError()
    secret = generate_totp_secret()
    codes = generate_recovery_codes()
    db.execute(text("DELETE FROM mfa_methods WHERE user_id = :user_id"), {"user_id": user_id})
    db.execute(text("INSERT INTO mfa_methods (user_id, secret_ciphertext) VALUES (:user_id, :secret)"), {"user_id": user_id, "secret": encrypt_field(secret)})
    db.execute(text("DELETE FROM recovery_codes WHERE user_id = :user_id"), {"user_id": user_id})
    db.execute(text("INSERT INTO recovery_codes (user_id, code_hash) VALUES (:user_id, :code_hash)"), [{"user_id": user_id, "code_hash": hash_recovery_code(code)} for code in codes])
    return secret, codes


def complete_mfa(db: Session, session: dict, code: str) -> SessionRotation:
    from app.core.security import decrypt_field

    if _is_locked(db, _mfa_bucket(session["user_id"])):
        raise AuthenticationError()
    secret = db.execute(text("SELECT secret_ciphertext FROM mfa_methods WHERE user_id = :user_id AND method = 'totp'"), {"user_id": session["user_id"]}).scalar_one_or_none()
    _check_mfa_code(db, session["user_id"], bool(secret) and verify_totp(decrypt_field(secret), code))
    db.execute(text("UPDATE mfa_methods SET enrolled_at = COALESCE(enrolled_at, :now), last_used_at = :now WHERE user_id = :user_id"), {"now": utc_now(), "user_id": session["user_id"]})
    session["mfa_verified"] = True
    return rotate_session(db, session, mfa_verified=True)


def recover_mfa(db: Session, session: dict, code: str) -> SessionRotation:
    if _is_locked(db, _mfa_bucket(session["user_id"])):
        raise AuthenticationError()
    row = db.execute(text("""
        SELECT id FROM recovery_codes
        WHERE user_id = :user_id AND code_hash = :code_hash AND used_at IS NULL
        FOR UPDATE
    """), {"user_id": session["user_id"], "code_hash": hash_recovery_code(code)}).mappings().one_or_none()
    _check_mfa_code(db, session["user_id"], row is not None)
    db.execute(text("UPDATE recovery_codes SET used_at = :now WHERE id = :id"), {"now": utc_now(), "id": row["id"]})
    session["mfa_verified"] = True
    return rotate_session(db, session, mfa_verified=True)


def create_staff_invitation(db: Session, clinic_id: UUID, invited_by: UUID | None, email: str, *, role_name: str = "receptionist") -> str:
    token = new_opaque_token()
    db.execute(text("""
        INSERT INTO staff_invitations (clinic_id, invited_by, intended_normalized_email, token_hash, expires_at, intended_role)
        VALUES (:clinic_id, :invited_by, :email, :token_hash, :expires_at, :role_name)
    """), {"clinic_id": clinic_id, "invited_by": invited_by, "email": normalize_email(email), "token_hash": hash_token(token), "expires_at": utc_now() + timedelta(hours=24), "role_name": role_name})
    return token


def consume_staff_invitation(db: Session, token: str, password: str, display_name: str) -> UUID:
    _validate_password_policy(password)
    row = db.execute(text("""
        SELECT id, clinic_id, intended_normalized_email, intended_role, expires_at, consumed_at, revoked_at
        FROM staff_invitations WHERE token_hash = :token_hash
    """), {"token_hash": hash_token(token)}).mappings().one_or_none()
    now = utc_now()
    if row is None or row["consumed_at"] is not None or row["revoked_at"] is not None or row["expires_at"] <= now:
        raise TokenError()
    set_tenant_context(db, row["clinic_id"])
    locked = db.execute(text("""
        SELECT id FROM staff_invitations
        WHERE id = :id AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > :now
        FOR UPDATE
    """), {"id": row["id"], "now": now}).scalar_one_or_none()
    if locked is None:
        raise TokenError()
    user_id = db.execute(text("""
        INSERT INTO users (clinic_id, normalized_email, display_name, password_hash)
        VALUES (:clinic_id, :email, :display_name, :password_hash)
        RETURNING id
    """), {"clinic_id": row["clinic_id"], "email": row["intended_normalized_email"], "display_name": display_name.strip(), "password_hash": hash_password(password)}).scalar_one()
    # Prefer the clinic's customised copy of the built-in role over the shared default.
    role_id = db.execute(text("""
        SELECT id FROM roles
        WHERE name = :role_name AND (clinic_id IS NULL OR (clinic_id = :clinic_id AND based_on_role_id IS NOT NULL))
        ORDER BY clinic_id NULLS LAST LIMIT 1
    """), {"role_name": row["intended_role"], "clinic_id": row["clinic_id"]}).scalar_one()
    db.execute(text("INSERT INTO user_roles (clinic_id, user_id, role_id) VALUES (:clinic_id, :user_id, :role_id)"), {"clinic_id": row["clinic_id"], "user_id": user_id, "role_id": role_id})
    db.execute(text("UPDATE staff_invitations SET consumed_at = :now WHERE id = :id"), {"now": now, "id": row["id"]})
    return user_id
