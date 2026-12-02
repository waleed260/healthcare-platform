"""Field-encryption key rotation against real PostgreSQL.

Data written with the old key must still decrypt after the rotation script runs with only
the new key configured, and the script must leave nothing behind under the old key.
"""
from __future__ import annotations

import os
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import create_engine, text

from app.core.config import get_settings
from app.core.security import decrypt_field, encrypt_field
from scripts import rotate_field_encryption

pytestmark = pytest.mark.integration


@pytest.fixture
def admin():
    url = os.getenv("TEST_ADMIN_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration URLs are not configured")
    return url


def _use_keys(monkeypatch, keys: str) -> None:
    monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", keys)
    get_settings.cache_clear()


def test_rotation_moves_ciphertext_to_the_new_key(admin, monkeypatch) -> None:
    old_key, new_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    # Other suites leave MFA rows encrypted with the configured test key; the script
    # rotates every row, so that key must stay available as a retired key.
    existing = os.environ.get("FIELD_ENCRYPTION_KEYS", "")
    engine = create_engine(admin)
    clinic_id, user_id = uuid4(), uuid4()
    _use_keys(monkeypatch, old_key)
    secret = "JBSWY3DPEHPK3PXP"
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Rotation Clinic', :slug, 'active')"), {"id": clinic_id, "slug": f"rotation-{clinic_id}"[:80]})
            conn.execute(text("INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status) VALUES (:id, :c, :e, 'Rotation User', 'x', 'active')"), {"id": user_id, "c": clinic_id, "e": f"rotate-{user_id}@example.test"})
            conn.execute(text("INSERT INTO mfa_methods (user_id, secret_ciphertext) VALUES (:u, :s)"), {"u": user_id, "s": encrypt_field(secret)})

        _use_keys(monkeypatch, ",".join(k for k in (new_key, old_key, existing) if k))
        monkeypatch.setenv("DATABASE_MIGRATION_URL", admin)
        rotate_field_encryption.main()

        _use_keys(monkeypatch, ",".join(k for k in (new_key, existing) if k))  # old key retired
        with engine.connect() as conn:
            stored = conn.execute(text("SELECT secret_ciphertext FROM mfa_methods WHERE user_id = :u"), {"u": user_id}).scalar_one()
        assert decrypt_field(stored) == secret
        with pytest.raises(InvalidToken):
            Fernet(old_key.encode()).decrypt(stored.encode())
    finally:
        get_settings.cache_clear()
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
            conn.execute(text("DELETE FROM mfa_methods WHERE user_id = :u"), {"u": user_id})
            conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
            conn.execute(text("DELETE FROM clinics WHERE id = :c"), {"c": clinic_id})
