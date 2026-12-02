from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

from app.core.security import hash_token
from app.modules.identity.service import authenticate, create_manual_reset


def test_platform_admin_uses_short_session_and_must_enroll_mfa(monkeypatch):
    # Platform admins keep short-session enforcement (30min idle / 24h absolute) and an
    # un-enrolled platform admin must enroll MFA: the session starts unverified.
    user_id = uuid4()
    db = Mock()
    db.execute.side_effect = [
        Mock(scalar_one_or_none=lambda: None),  # per-IP lock check
        Mock(scalar_one_or_none=lambda: None),  # per-account lock check
        Mock(mappings=lambda: Mock(one_or_none=lambda: {
            "id": user_id,
            "clinic_id": None,
            "display_name": "Platform Operator",
            "password_hash": "stored",
            "status": "active",
            "is_platform_admin": True,
        })),
        Mock(),  # clear per-IP bucket
        Mock(),  # clear per-account bucket
        Mock(mappings=lambda: Mock(one=lambda: {"mfa_enrolled": False})),
        Mock(),
        Mock(),
    ]
    monkeypatch.setattr("app.modules.identity.service.verify_password", lambda stored, supplied: True)
    monkeypatch.setattr("app.modules.identity.service.set_tenant_context", lambda db, clinic_id, user_id: None)
    monkeypatch.setattr("app.modules.identity.service.new_opaque_token", lambda: "t" * 64)
    monkeypatch.setattr("app.modules.identity.service.new_csrf_token", lambda: "c" * 32)

    result = authenticate(db, "operator@example.test", "StrongPassword1", "192.0.2.1", None)

    assert result.mfa_required is True
    assert result.mfa_enrollment_required is True
    session_params = db.execute.call_args_list[6].args[1]
    assert session_params["mfa_verified"] is False
    assert session_params["absolute_expires_at"] - session_params["idle_expires_at"] == timedelta(hours=23, minutes=30)


def test_clinic_owner_login_sets_context_before_forced_rls_query(monkeypatch):
    # The regression this protects: authenticate() must set tenant context
    # before any clinic-scoped query runs (e.g. the mfa_methods lookup under
    # forced RLS). The owner lookup also runs under that context; an un-enrolled
    # owner must enroll MFA before the session unlocks anything.
    user_id = uuid4()
    clinic_id = uuid4()
    db = Mock()
    db.execute.side_effect = [
        Mock(scalar_one_or_none=lambda: None),  # per-IP lock check
        Mock(scalar_one_or_none=lambda: None),  # per-account lock check
        Mock(mappings=lambda: Mock(one_or_none=lambda: {
            "id": user_id,
            "clinic_id": clinic_id,
            "display_name": "Synthetic Owner",
            "password_hash": "stored",
            "status": "active",
            "is_platform_admin": False,
        })),
        Mock(),  # clear per-IP bucket
        Mock(),  # clear per-account bucket
        Mock(mappings=lambda: Mock(one=lambda: {"mfa_enrolled": False})),
        Mock(scalar_one=lambda: True),
        Mock(),
        Mock(),
    ]
    context = Mock()
    monkeypatch.setattr("app.modules.identity.service.set_tenant_context", context)
    monkeypatch.setattr("app.modules.identity.service.verify_password", lambda stored, supplied: True)
    monkeypatch.setattr("app.modules.identity.service.new_opaque_token", lambda: "t" * 64)
    monkeypatch.setattr("app.modules.identity.service.new_csrf_token", lambda: "c" * 32)

    result = authenticate(db, "owner@example.test", "StrongPassword1", "192.0.2.2", None)

    context.assert_called_once_with(db, clinic_id, user_id)
    assert result.mfa_enrollment_required is True
    assert db.execute.call_args_list[7].args[1]["mfa_verified"] is False


def test_manual_reset_persists_only_a_hashed_single_use_token(monkeypatch):
    user_id = uuid4()
    db = Mock()
    token = "r" * 64
    monkeypatch.setattr("app.modules.identity.service.new_opaque_token", lambda: token)

    assert create_manual_reset(db, user_id) == token
    lock_call, delete_call, insert_call = db.execute.call_args_list
    assert "pg_advisory_xact_lock" in str(lock_call.args[0])
    assert "DELETE FROM password_reset_tokens" in str(delete_call.args[0])
    params = insert_call.args[1]
    assert params["user_id"] == user_id
    assert params["token_hash"] == hash_token(token)
    assert params["token_hash"] != token
