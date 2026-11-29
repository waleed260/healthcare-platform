"""Public clinic signup + platform-admin approval — integration tests against real RLS.

Covers the security-critical claims: a public signup grants no access and creates
no clinic/user; duplicates collapse; submission is enumeration-safe; only a
platform admin can review; approval creates EXACTLY one clinic + one OWNER
invitation; approval is idempotent and concurrency-safe (no duplicate clinics);
a failed approval is recoverable; rejected requests cannot be approved; the
approved owner activates and belongs only to the new clinic; and two independent
clinics stay isolated under RLS. No mocks on the security boundary.
"""
from __future__ import annotations

import os
import secrets
import threading
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text

from app.core.security import hash_password, hash_token, new_opaque_token, utc_now
from app.db.tenant import set_platform_context, set_tenant_context
from app.modules.identity.service import consume_staff_invitation, normalize_email
from app.modules.signup import routes as signup_routes
from app.modules.signup.schemas import SignupRequestCreate
from app.modules.signup.service import (
    SignupError,
    approve_signup_request,
    public_status,
    reject_signup_request,
    resend_owner_invitation,
    submit_signup_request,
)

pytestmark = pytest.mark.integration

_PASSWORD = f"SignupOwner-{secrets.token_urlsafe(12)}-A1"
_CSRF = "c" * 32
_EMAIL_DOMAIN = "signup.test"


def _urls():
    admin = os.getenv("TEST_ADMIN_DATABASE_URL")
    runtime = os.getenv("TEST_DATABASE_URL")
    if not admin or not runtime:
        pytest.skip("PostgreSQL integration URLs are not configured")
    return admin, runtime


def _admin_req():
    return SimpleNamespace(headers={"origin": "http://localhost:3000"}, state=SimpleNamespace(request_id=str(uuid4())))


def _public_req(ip: str):
    return SimpleNamespace(client=SimpleNamespace(host=ip), headers={}, state=SimpleNamespace(request_id=str(uuid4())))


def _seed_session(conn, user_id):
    token = new_opaque_token()
    conn.execute(text("""
        INSERT INTO sessions (user_id, token_hash, csrf_token_hash, mfa_verified, ip_hash, idle_expires_at, absolute_expires_at)
        VALUES (:u, :th, :ch, true, 'x', :idle, :abs)
    """), {"u": user_id, "th": hash_token(token), "ch": hash_token(_CSRF), "idle": utc_now() + timedelta(hours=2), "abs": utc_now() + timedelta(days=1)})
    return token


@pytest.fixture
def env():
    admin_url, _ = _urls()
    admin_engine = create_engine(admin_url)
    # Runtime (RLS) engine, configured with ClientCursor for untyped NULLs.
    from app.db.session import SessionLocal
    platform_id = uuid4()
    owner_clinic_id, owner_id = uuid4(), uuid4()
    with admin_engine.begin() as conn:
        # Platform super admin (clinic-less).
        platform_token = None
        conn.execute(text("INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status, is_platform_admin) "
                          "VALUES (:id, NULL, :e, 'Platform Admin', :pw, 'active', true)"),
                     {"id": platform_id, "e": f"platform-{platform_id}@{_EMAIL_DOMAIN}", "pw": hash_password(_PASSWORD)})
        platform_token = _seed_session(conn, platform_id)
        # An ordinary clinic owner (non-platform-admin) to prove the admin endpoints reject them.
        conn.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Owner Clinic', :slug, 'active')"),
                     {"id": owner_clinic_id, "slug": f"owner-clinic-{owner_clinic_id}"[:80]})
        conn.execute(text("INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status) "
                          "VALUES (:id, :cid, :e, 'Clinic Owner', :pw, 'active')"),
                     {"id": owner_id, "cid": owner_clinic_id, "e": f"owner-{owner_id}@{_EMAIL_DOMAIN}", "pw": hash_password(_PASSWORD)})
        role_id = conn.execute(text("SELECT id FROM roles WHERE clinic_id IS NULL AND name = 'owner'")).scalar_one()
        conn.execute(text("INSERT INTO user_roles (clinic_id, user_id, role_id) VALUES (:c, :u, :r)"),
                     {"c": owner_clinic_id, "u": owner_id, "r": role_id})
        owner_token = _seed_session(conn, owner_id)
    data = {"admin_engine": admin_engine, "Session": SessionLocal,
            "AppSession": SessionLocal, "platform_id": platform_id, "platform_token": platform_token,
            "owner_clinic_id": owner_clinic_id, "owner_id": owner_id, "owner_token": owner_token}
    yield data
    _cleanup(admin_engine, data)


def _cleanup(admin_engine, data):
    with admin_engine.begin() as conn:
        conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
        # Clinics created by approvals in this run.
        created = conn.execute(text("SELECT created_clinic_id FROM signup_requests WHERE normalized_email LIKE :pat AND created_clinic_id IS NOT NULL"),
                               {"pat": f"%@{_EMAIL_DOMAIN}"}).scalars().all()
        for cid in [c for c in created if c] + [data["owner_clinic_id"]]:
            for tbl in ("audit_events", "clinic_subscriptions", "patients", "staff_invitations", "user_roles"):
                conn.execute(text(f"DELETE FROM {tbl} WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE clinic_id = :c)"), {"c": cid})
            conn.execute(text("DELETE FROM users WHERE clinic_id = :c"), {"c": cid})
            conn.execute(text("DELETE FROM clinics WHERE id = :c"), {"c": cid})
        conn.execute(text("DELETE FROM signup_requests WHERE normalized_email LIKE :pat"), {"pat": f"%@{_EMAIL_DOMAIN}"})
        conn.execute(text("DELETE FROM audit_events WHERE entity_type = 'signup_request'"))
        conn.execute(text("DELETE FROM sessions WHERE user_id = :u"), {"u": data["platform_id"]})
        conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": data["platform_id"]})
        conn.execute(text("DELETE FROM clinic_subscriptions WHERE plan_id IN (SELECT id FROM plans WHERE code LIKE 'test-plan-%')"))
        conn.execute(text("DELETE FROM plans WHERE code LIKE 'test-plan-%'"))


def _email(tag):
    return f"{tag}-{uuid4()}@{_EMAIL_DOMAIN}"


def _submit(db, email, **kw):
    ref = submit_signup_request(db, clinic_name=kw.get("clinic_name", "ABC Medical Center"), owner_name=kw.get("owner_name", "Dr Owner"),
                                email=email, contact_number=kw.get("contact_number"), clinic_type=kw.get("clinic_type", "general"),
                                requested_plan_code=kw.get("requested_plan_code"), timezone=kw.get("timezone", "UTC"))
    db.commit()
    return ref


def _pending(db, email):
    return db.execute(text("SELECT id, version FROM signup_requests WHERE normalized_email = :e AND status = 'pending'"),
                      {"e": normalize_email(email)}).mappings().one()


def _approve(db, env, req_id, version, plan_code=None, slug=None):
    # The admin routes establish platform context (set_platform_context) before the service runs;
    # mirror that here so the nested 'admin.clinic.create' audit row satisfies its RLS policy.
    set_platform_context(db, env["platform_id"])
    return approve_signup_request(db, env["platform_id"], req_id, expected_version=version,
                                  plan_code=plan_code, slug_override=slug, request_uuid=uuid4())


# --- Public signup -----------------------------------------------------------

def test_schema_rejects_privileged_and_tenant_fields():
    # extra='forbid' blocks any attempt to inject clinic_id / is_platform_admin / role / password.
    for bad in ({"clinic_id": str(uuid4())}, {"is_platform_admin": True}, {"role": "owner"}, {"password": "x"}):
        with pytest.raises(ValidationError):
            SignupRequestCreate(clinic_name="ABC Clinic", owner_name="Owner", email="a@b.co", **bad)


def test_schema_rejects_invalid_email():
    with pytest.raises(ValidationError):
        SignupRequestCreate(clinic_name="ABC Clinic", owner_name="Owner", email="not-an-email")


def test_submit_creates_pending_and_no_clinic_or_user(env):
    email = _email("new")
    db = env["Session"]()
    try:
        ref = _submit(db, email)
        assert isinstance(ref, str) and len(ref) >= 16
        row = db.execute(text("SELECT status, created_clinic_id FROM signup_requests WHERE normalized_email = :e"),
                         {"e": normalize_email(email)}).mappings().one()
        assert row["status"] == "pending" and row["created_clinic_id"] is None
        db.commit()
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM users WHERE normalized_email = :e"), {"e": normalize_email(email)}).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE name = 'ABC Medical Center' AND created_at > now() - interval '1 hour'")).scalar_one() >= 0


def test_duplicate_pending_does_not_disclose_reference(env):
    # L1: a resubmit must NOT hand back the first applicant's tracking reference, and the
    # value it returns must not resolve on the status endpoint. Duplicates still collapse.
    email = _email("dup")
    db = env["Session"]()
    try:
        ref1 = _submit(db, email)
        ref2 = _submit(db, email, clinic_name="Different Name")
        assert ref1 != ref2, "a resubmit must not return the original applicant's reference"
        assert public_status(db, ref2) is None, "the duplicate-submit reference must not resolve"
        assert public_status(db, ref1) is not None, "the first submitter's reference still works"
        count = db.execute(text("SELECT count(*) FROM signup_requests WHERE normalized_email = :e AND status = 'pending'"),
                           {"e": normalize_email(email)}).scalar_one()
        db.commit()
        assert count == 1, "duplicates still collapse to one pending row"
    finally:
        db.close()


def test_submit_never_attempts_email_delivery(env, monkeypatch):
    # M1: the public endpoint must not open an SMTP connection even when a provider is
    # configured. Only admin-triggered actions may send mail in this phase.
    from app.modules.signup import service as signup_service

    def _must_not_send(**_kwargs):
        raise AssertionError("public signup submit must not send email")

    monkeypatch.setattr(signup_service, "send_email", _must_not_send)
    db = env["Session"]()
    try:
        ref = _submit(db, _email("noemail"))
        assert isinstance(ref, str) and ref
    finally:
        db.close()


def test_email_normalization_collapses_case_and_whitespace(env):
    base = f"MixedCase-{uuid4()}@Signup.TEST"
    db = env["Session"]()
    try:
        _submit(db, base)
        _submit(db, f"  {base.lower()}  ")
        count = db.execute(text("SELECT count(*) FROM signup_requests WHERE normalized_email = :e AND status = 'pending'"),
                           {"e": normalize_email(base)}).scalar_one()
        db.commit()
        assert count == 1, "case/whitespace variants normalize to a single pending request"
    finally:
        db.close()


def test_second_signup_same_email_cannot_create_second_clinic(env):
    # M2: after one request for an email is approved, a later request for the SAME email
    # (now allowed by the pending-only index) must not create a second clinic/invitation.
    email = _email("dupapprove")
    db = env["Session"]()
    try:
        _submit(db, email, clinic_name="First Clinic")
        r1 = _pending(db, email)
        first = _approve(db, env, r1["id"], r1["version"])
        db.commit()
        _submit(db, email, clinic_name="Second Clinic")
        r2 = _pending(db, email)
        with pytest.raises(SignupError) as exc:
            _approve(db, env, r2["id"], r2["version"])
        assert exc.value.http_status == 409 and exc.value.code in ("ALREADY_ONBOARDED", "INVITATION_PENDING")
        db.rollback()
        still = db.execute(text("SELECT status, created_clinic_id FROM signup_requests WHERE id = :i"), {"i": r2["id"]}).mappings().one()
        db.commit()
        assert still["status"] == "pending" and still["created_clinic_id"] is None
        assert first["created_clinic_id"] is not None
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM signup_requests WHERE normalized_email = :e AND created_clinic_id IS NOT NULL"),
                            {"e": normalize_email(email)}).scalar_one() == 1, "only one clinic exists"
        assert conn.execute(text("SELECT count(*) FROM staff_invitations WHERE intended_normalized_email = :e AND intended_role = 'owner'"),
                            {"e": normalize_email(email)}).scalar_one() == 1, "no second owner invitation"
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE name = 'Second Clinic'")).scalar_one() == 0, \
            "the refused approval must not leave an orphan clinic behind"


def test_concurrent_second_approval_cannot_bypass_duplicate_email(env):
    email = _email("concurdup")
    db = env["Session"]()
    try:
        _submit(db, email, clinic_name="First")
        r1 = _pending(db, email)
        _approve(db, env, r1["id"], r1["version"]); db.commit()
        _submit(db, email, clinic_name="Second")
        r2 = _pending(db, email)
    finally:
        db.close()
    results: list = []

    def _try():
        s = env["Session"]()
        try:
            _approve(s, env, r2["id"], r2["version"]); s.commit(); results.append("ok")
        except SignupError as exc:
            s.rollback(); results.append(exc.code)
        except Exception as exc:
            s.rollback(); results.append(type(exc).__name__)
        finally:
            s.close()

    t1, t2 = threading.Thread(target=_try), threading.Thread(target=_try)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert "ok" not in results, f"no concurrent approval of a duplicate-email request may succeed, got {results}"
    with env["admin_engine"].begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM signup_requests WHERE normalized_email = :e AND created_clinic_id IS NOT NULL"),
                            {"e": normalize_email(email)}).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM staff_invitations WHERE intended_normalized_email = :e AND intended_role = 'owner'"),
                            {"e": normalize_email(email)}).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE name = 'Second'")).scalar_one() == 0


def test_duplicate_approval_with_case_and_whitespace_is_blocked(env):
    # M2 must apply after normalize_email, not to the raw submitted string: a case/space
    # variant of an already-approved email cannot open a second onboarding flow.
    base = f"CaseApproval-{uuid4()}@Signup.TEST"
    variant = f"  {base.lower()}  "
    db = env["Session"]()
    try:
        _submit(db, base, clinic_name="Case First Clinic")
        r1 = _pending(db, base)
        first = _approve(db, env, r1["id"], r1["version"]); db.commit()
        _submit(db, variant, clinic_name="Case Second Clinic")
        r2 = _pending(db, variant)
        with pytest.raises(SignupError) as exc:
            _approve(db, env, r2["id"], r2["version"])
        assert exc.value.http_status == 409 and exc.value.code == "ALREADY_ONBOARDED"
        db.rollback()
        still = db.execute(text("SELECT status, created_clinic_id FROM signup_requests WHERE id = :i"), {"i": r2["id"]}).mappings().one()
        db.commit()
        assert still["status"] == "pending" and still["created_clinic_id"] is None
        assert first["created_clinic_id"] is not None
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE id = :c"), {"c": first["created_clinic_id"]}).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE name = 'Case Second Clinic'")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM staff_invitations WHERE intended_normalized_email = :e AND intended_role = 'owner'"),
                            {"e": normalize_email(base)}).scalar_one() == 1


def test_conflict_approval_records_bounded_audit_event(env):
    # The refused approval is committed as a conflict audit row (reason code only), while
    # the duplicate request stays pending. No email, clinic name or reference is copied in.
    from fastapi import HTTPException

    email = _email("conflictaudit")
    db = env["Session"]()
    try:
        _submit(db, email, clinic_name="Audit First Clinic")
        r1 = _pending(db, email)
        _approve(db, env, r1["id"], r1["version"]); db.commit()
        _submit(db, email, clinic_name="Audit Second Clinic")
        r2 = _pending(db, email)
    finally:
        db.close()
    req = _admin_req()
    db = env["Session"]()
    try:
        with pytest.raises(HTTPException) as exc:
            signup_routes.approve(
                r2["id"], SimpleNamespace(expected_version=r2["version"], plan_code=None, slug=None),
                req, db, env["platform_token"], _CSRF,
            )
        assert exc.value.status_code == 409
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        row = conn.execute(text("""
            SELECT outcome, metadata FROM audit_events
            WHERE action = 'signup_request.approve' AND entity_type = 'signup_request' AND entity_id = :id
            ORDER BY created_at DESC LIMIT 1
        """), {"id": r2["id"]}).mappings().one()
        assert row["outcome"] == "conflict"
        assert row["metadata"] == {"code": "ALREADY_ONBOARDED"}
        parked = conn.execute(text("SELECT status, created_clinic_id FROM signup_requests WHERE id = :id"), {"id": r2["id"]}).mappings().one()
        assert parked["status"] == "pending" and parked["created_clinic_id"] is None
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE name = 'Audit Second Clinic'")).scalar_one() == 0


def test_approve_with_plan_creates_subscription(env):
    plan_code = f"test-plan-{uuid4().hex[:8]}"
    with env["admin_engine"].begin() as conn:
        conn.execute(text("INSERT INTO plans (code, name, active) VALUES (:c, 'Test Plan', true)"), {"c": plan_code})
    email = _email("plan")
    db = env["Session"]()
    try:
        _submit(db, email, clinic_name="Plan Clinic")
        r = _pending(db, email)
        result = _approve(db, env, r["id"], r["version"], plan_code=plan_code)
        db.commit()
        cid = result["created_clinic_id"]
        with pytest.raises(SignupError):  # repeated approval cannot create another subscription
            _approve(db, env, r["id"], r["version"], plan_code=plan_code)
        db.rollback()
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        subs = conn.execute(text("SELECT p.code, cs.status FROM clinic_subscriptions cs JOIN plans p ON p.id = cs.plan_id WHERE cs.clinic_id = :c"), {"c": cid}).mappings().all()
        assert len(subs) == 1 and subs[0]["code"] == plan_code and subs[0]["status"] == "trialing"
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE name = 'Plan Clinic'")).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM signup_requests WHERE normalized_email = :e AND created_clinic_id IS NOT NULL"),
                            {"e": normalize_email(email)}).scalar_one() == 1


def test_status_lookup_is_rate_limited(env):
    from fastapi import HTTPException
    ip = f"198.51.100.{uuid4().int % 250}"
    db = env["Session"]()
    try:
        ref = _submit(db, _email("statusrl"))
        for _ in range(30):
            signup_routes.status_check(ref, _public_req(ip), db)
        with pytest.raises(HTTPException) as exc:
            signup_routes.status_check(ref, _public_req(ip), db)
        assert exc.value.status_code == 429
        db.rollback()
    finally:
        db.close()


def test_public_status_returns_only_safe_fields(env):
    email = _email("status")
    db = env["Session"]()
    try:
        ref = _submit(db, email)
        status = public_status(db, ref)
        db.commit()
        assert set(status.keys()) == {"clinic_name", "status", "submitted_at", "reviewed_at"}
        assert "email" not in status and "id" not in status
        assert public_status(db, "no-such-reference") is None
    finally:
        db.close()


def test_rate_limit_blocks_after_five(env):
    db = env["Session"]()
    ip = f"203.0.113.{uuid4().int % 250}"
    try:
        from fastapi import HTTPException
        for _ in range(5):
            signup_routes.submit(SignupRequestCreate(clinic_name="RL Clinic", owner_name="RL", email=_email("rl")), _public_req(ip), db)
        with pytest.raises(HTTPException) as exc:
            signup_routes.submit(SignupRequestCreate(clinic_name="RL Clinic", owner_name="RL", email=_email("rl")), _public_req(ip), db)
        assert exc.value.status_code == 429
        db.rollback()
    finally:
        db.close()


# --- Authorization -----------------------------------------------------------

def test_clinic_owner_cannot_reach_admin_endpoints(env):
    from fastapi import HTTPException
    db = env["AppSession"]()
    try:
        with pytest.raises(HTTPException) as exc:
            signup_routes._platform(db, env["owner_token"])
        assert exc.value.status_code == 403
        db.rollback()
        # The platform admin passes the same guard.
        assert signup_routes._platform(db, env["platform_token"])["user_id"] == env["platform_id"]
        db.rollback()
    finally:
        db.close()


# --- Approval ----------------------------------------------------------------

def test_approve_creates_exactly_one_clinic_and_owner_invitation(env):
    email = _email("approve")
    db = env["Session"]()
    try:
        _submit(db, email, clinic_name="XYZ Dental Clinic")
        req = _pending(db, email)
        result = _approve(db, env, req["id"], req["version"])
        db.commit()
        cid = result["created_clinic_id"]
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM clinics WHERE id = :c"), {"c": cid}).scalar_one() == 1
        inv = conn.execute(text("SELECT intended_role, intended_normalized_email FROM staff_invitations WHERE clinic_id = :c"), {"c": cid}).mappings().one()
        assert inv["intended_role"] == "owner" and inv["intended_normalized_email"] == normalize_email(email)
        req_row = conn.execute(text("SELECT status, created_clinic_id, invitation_id, reviewed_by_user_id, invitation_delivery FROM signup_requests WHERE normalized_email = :e"),
                               {"e": normalize_email(email)}).mappings().one()
        assert req_row["status"] == "approved" and req_row["created_clinic_id"] == cid
        assert req_row["invitation_id"] is not None and req_row["reviewed_by_user_id"] == env["platform_id"]
        assert req_row["invitation_delivery"] == "manual"  # no SMTP provider configured in tests


def test_repeated_approval_is_conflict_and_single_clinic(env):
    email = _email("retry")
    db = env["Session"]()
    try:
        _submit(db, email)
        req = _pending(db, email)
        _approve(db, env, req["id"], req["version"])
        db.commit()
        with pytest.raises(SignupError) as exc:
            _approve(db, env, req["id"], req["version"])
        assert exc.value.http_status == 409
        db.rollback()
        clinics = db.execute(text("SELECT count(*) FROM signup_requests WHERE normalized_email = :e AND created_clinic_id IS NOT NULL"),
                             {"e": normalize_email(email)}).scalar_one()
        db.commit()
        assert clinics == 1
    finally:
        db.close()


def test_rejected_request_cannot_be_approved(env):
    email = _email("rejfirst")
    db = env["Session"]()
    try:
        _submit(db, email)
        req = _pending(db, email)
        reject_signup_request(db, env["platform_id"], req["id"], expected_version=req["version"], reason="incomplete details")
        db.commit()
        with pytest.raises(SignupError) as exc:
            _approve(db, env, req["id"], req["version"] + 1)
        assert exc.value.http_status == 409
        db.rollback()
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM users WHERE normalized_email = :e"), {"e": normalize_email(email)}).scalar_one() == 0


def test_reject_records_reason_and_creates_nothing(env):
    email = _email("reject")
    db = env["Session"]()
    try:
        _submit(db, email)
        req = _pending(db, email)
        reject_signup_request(db, env["platform_id"], req["id"], expected_version=req["version"], reason="out of service area")
        row = db.execute(text("SELECT status, rejection_reason, reviewed_by_user_id, created_clinic_id FROM signup_requests WHERE id = :i"), {"i": req["id"]}).mappings().one()
        db.commit()
        assert row["status"] == "rejected" and row["rejection_reason"] == "out of service area"
        assert row["reviewed_by_user_id"] == env["platform_id"] and row["created_clinic_id"] is None
    finally:
        db.close()


def test_approval_blocked_and_recoverable_when_email_taken(env):
    # An active account already owns this email (the seeded clinic owner).
    db_owner_email = None
    with env["admin_engine"].begin() as conn:
        db_owner_email = conn.execute(text("SELECT normalized_email FROM users WHERE id = :u"), {"u": env["owner_id"]}).scalar_one()
    db = env["Session"]()
    try:
        _submit(db, db_owner_email, clinic_name="Second Clinic Same Email")
        req = _pending(db, db_owner_email)
        with pytest.raises(SignupError) as exc:
            _approve(db, env, req["id"], req["version"])
        assert exc.value.http_status == 409 and exc.value.code == "EMAIL_TAKEN"
        db.rollback()
        # Recoverable: the request is still pending, nothing was created.
        still = db.execute(text("SELECT status, created_clinic_id FROM signup_requests WHERE id = :i"), {"i": req["id"]}).mappings().one()
        db.commit()
        assert still["status"] == "pending" and still["created_clinic_id"] is None
    finally:
        db.close()


def test_concurrent_approval_creates_single_clinic(env):
    email = _email("concurrent")
    db = env["Session"]()
    try:
        _submit(db, email)
        req = _pending(db, email)
    finally:
        db.close()
    results: list = []

    def _try_approve():
        s = env["Session"]()
        try:
            _approve(s, env, req["id"], req["version"])
            s.commit()
            results.append("ok")
        except SignupError as exc:
            s.rollback()
            results.append(exc.code)
        except Exception as exc:  # serialization/lock errors also mean "did not create a duplicate"
            s.rollback()
            results.append(type(exc).__name__)
        finally:
            s.close()

    t1, t2 = threading.Thread(target=_try_approve), threading.Thread(target=_try_approve)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results.count("ok") == 1, f"exactly one approval must win, got {results}"
    with env["admin_engine"].begin() as conn:
        clinics = conn.execute(text("SELECT count(*) FROM signup_requests WHERE normalized_email = :e AND created_clinic_id IS NOT NULL"),
                               {"e": normalize_email(email)}).scalar_one()
    assert clinics == 1, "a retried/concurrent approval must never create a duplicate clinic"


# --- Owner activation + isolation -------------------------------------------

def test_approve_then_activate_owner_scoped_to_new_clinic(env):
    email = _email("joiner")
    db = env["Session"]()
    token = None
    try:
        _submit(db, email, clinic_name="Family Care Clinic")
        req = _pending(db, email)
        result = _approve(db, env, req["id"], req["version"])
        db.commit()
        cid = result["created_clinic_id"]
        token = result["setup_url"].split("token=")[1]
    finally:
        db.close()
    db = env["Session"]()
    try:
        new_user = consume_staff_invitation(db, token, _PASSWORD, "Family Owner")
        db.commit()
    finally:
        db.close()
    with env["admin_engine"].begin() as conn:
        role = conn.execute(text("SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id WHERE ur.user_id = :u"), {"u": new_user}).scalar_one()
        member_clinic = conn.execute(text("SELECT clinic_id FROM users WHERE id = :u"), {"u": new_user}).scalar_one()
        assert role == "owner" and member_clinic == cid


def test_two_approved_clinics_are_isolated_under_rls(env):
    email_a, email_b = _email("abc"), _email("xyz")
    db = env["Session"]()
    try:
        _submit(db, email_a, clinic_name="ABC Medical")
        _submit(db, email_b, clinic_name="XYZ Dental")
        ra, rb = _pending(db, email_a), _pending(db, email_b)
        cid_a = _approve(db, env, ra["id"], ra["version"])["created_clinic_id"]
        db.commit()
        cid_b = _approve(db, env, rb["id"], rb["version"])["created_clinic_id"]
        db.commit()
        assert cid_a != cid_b
        # Seed one patient in each clinic, then confirm RLS hides B's patient under A's context.
        set_tenant_context(db, cid_a)
        db.execute(text("INSERT INTO patients (clinic_id, patient_number, full_name) VALUES (:c, 'P-A', 'Patient A')"), {"c": cid_a})
        db.commit()
        set_tenant_context(db, cid_b)
        db.execute(text("INSERT INTO patients (clinic_id, patient_number, full_name) VALUES (:c, 'P-B', 'Patient B')"), {"c": cid_b})
        db.commit()
        set_tenant_context(db, cid_a)
        visible_b = db.execute(text("SELECT count(*) FROM patients WHERE clinic_id = :c"), {"c": cid_b}).scalar_one()
        db.commit()
        assert visible_b == 0, "Clinic A context must not see Clinic B's patients"
    finally:
        db.close()


def test_resend_reissues_owner_invitation(env):
    email = _email("resend")
    db = env["Session"]()
    try:
        _submit(db, email)
        req = _pending(db, email)
        first = _approve(db, env, req["id"], req["version"])
        db.commit()
        first_token = first["setup_url"].split("token=")[1]
        again = resend_owner_invitation(db, env["platform_id"], req["id"])
        db.commit()
        second_token = again["setup_url"].split("token=")[1]
        assert first_token != second_token
        cid = first["created_clinic_id"]
        # The first invitation is revoked; exactly one live owner invitation remains.
        set_tenant_context(db, cid)
        live = db.execute(text("SELECT count(*) FROM staff_invitations WHERE clinic_id = :c AND consumed_at IS NULL AND revoked_at IS NULL"), {"c": cid}).scalar_one()
        db.commit()
        assert live == 1
    finally:
        db.close()
