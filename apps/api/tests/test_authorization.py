from uuid import uuid4

import pytest

from app.core.config import Settings
from app.modules.authorization.permissions import PERMISSIONS, validate_permission_code
from app.modules.authorization.service import require_permission


def test_permission_catalog_rejects_unknown_codes() -> None:
    assert validate_permission_code("clinic.read") == "clinic.read"
    assert {"patient.private_note.read", "appointment.reschedule", "admin.support.access", "staff.password_reset"}.issubset(PERMISSIONS)
    with pytest.raises(ValueError):
        validate_permission_code("patients.read.all")


def test_require_permission_rejects_unknown_codes_before_database_access() -> None:
    with pytest.raises(ValueError, match="unknown permission code"):
        require_permission(None, uuid4(), uuid4(), "patients.read.all")  # type: ignore[arg-type]


def test_production_configuration_fails_closed_without_secrets(monkeypatch) -> None:
    # conftest.py supplies a development fallback for most tests. This assertion
    # specifically verifies production fails closed when this secret is absent,
    # independent of the invoking shell or CI runner environment.
    monkeypatch.delenv("SESSION_HMAC_KEY", raising=False)
    with pytest.raises(ValueError, match="SESSION_HMAC_KEY"):
        Settings(app_env="production")


@pytest.mark.parametrize("app_env", ["local", "staging", "production"])
def test_tenant_fault_injection_is_rejected_outside_test(monkeypatch, app_env: str) -> None:
    monkeypatch.setenv("BREAK_TENANT_ISOLATION", "1")

    with pytest.raises(ValueError, match="BREAK_TENANT_ISOLATION"):
        Settings(app_env=app_env)


def test_tenant_fault_injection_is_allowed_only_for_test_configuration(monkeypatch) -> None:
    monkeypatch.setenv("BREAK_TENANT_ISOLATION", "1")

    assert Settings(app_env="test").app_env == "test"


def test_production_configuration_requires_sentry_monitoring(monkeypatch) -> None:
    # conftest exports the public dev key; the env alias would otherwise win over the kwarg.
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", "synthetic-encryption-key")
    with pytest.raises(ValueError, match="SENTRY_DSN"):
        Settings(
            app_env="production",
            session_hmac_key="synthetic-session-key",
            field_encryption_key="synthetic-encryption-key",
            database_url="postgresql+psycopg://runtime:secret@db.internal/healthcare",
            database_migration_url="postgresql+psycopg://migrator:secret@db.internal/healthcare",
            cookie_domain=".example.test",
            csrf_allowed_origins="https://app.example.test",
            cors_origins="https://app.example.test",
            public_app_url="https://app.example.test",
            storage_backend="supabase",
            supabase_url="https://storage.example.test",
            supabase_service_role_key="synthetic-service-key",
        )


def test_valid_production_configuration_is_accepted(monkeypatch) -> None:
    # conftest exports the public dev key; the env alias would otherwise win over the kwarg.
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", "synthetic-encryption-key")
    settings = Settings(
        app_env="production",
        session_hmac_key="synthetic-session-key",
        field_encryption_key="synthetic-encryption-key",
        database_url="postgresql+psycopg://runtime:secret@db.internal/healthcare",
        database_migration_url="postgresql+psycopg://migrator:secret@db.internal/healthcare",
        cookie_domain=".example.test",
        csrf_allowed_origins="https://app.example.test",
        cors_origins="https://app.example.test",
        public_app_url="https://app.example.test",
        public_website_domain="example.test",
        storage_backend="supabase",
        supabase_url="https://storage.example.test",
        supabase_service_role_key="synthetic-service-key",
        sentry_dsn="https://synthetic@sentry.example.test/1",
    )

    assert settings.app_env == "production"
    assert settings.cors_allowed_origins == {"https://app.example.test"}


def test_configuration_uses_only_deployed_environment_contract() -> None:
    with pytest.raises(ValueError):
        Settings(app_env="development")


def test_storage_backend_is_allowlisted() -> None:
    with pytest.raises(ValueError, match="STORAGE_BACKEND"):
        Settings(storage_backend="filesystem")


def test_uuid_generation_is_available_for_scope_fixtures() -> None:
    assert uuid4() != uuid4()


_PUBLIC_FERNET = "l9E3deCfohbclkEMS8_mxCcgi-71x5H_f1f8sOmr1Jo="
_PRIVATE_FERNET = "x2Gc4yqkQ0b8L7nWm3V6pT9sR1uZ5eA8dF2hJ4kM6oA="


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_deployed_environments_reject_public_dev_keys(monkeypatch, app_env: str) -> None:
    monkeypatch.delenv("SESSION_HMAC_KEY", raising=False)
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", _PRIVATE_FERNET)
    with pytest.raises(ValueError, match="SESSION_HMAC_KEY"):
        Settings(app_env=app_env)
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", _PUBLIC_FERNET)
    with pytest.raises(ValueError, match="FIELD_ENCRYPTION_KEYS"):
        Settings(app_env=app_env, session_hmac_key="a-private-session-key")


def test_staging_accepts_private_keys_with_public_key_retired_for_rotation(monkeypatch) -> None:
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", f"{_PRIVATE_FERNET},{_PUBLIC_FERNET}")
    settings = Settings(app_env="staging", session_hmac_key="a-private-session-key")
    assert settings.field_encryption_keys == (_PRIVATE_FERNET, _PUBLIC_FERNET)


def test_settings_errors_never_echo_secret_values(monkeypatch) -> None:
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", _PRIVATE_FERNET)
    monkeypatch.delenv("SESSION_HMAC_KEY", raising=False)
    with pytest.raises(ValueError) as error:
        Settings(app_env="staging")
    assert _PRIVATE_FERNET not in str(error.value) and _PRIVATE_FERNET[-12:] not in str(error.value)
