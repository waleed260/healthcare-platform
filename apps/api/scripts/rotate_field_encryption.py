"""Re-encrypt every encrypted column with the first key in FIELD_ENCRYPTION_KEYS.

Rotation: put the new key first and keep the old key(s) after it, deploy, run this script,
then remove the old key(s). Safe to re-run. Uses the migration (owner) connection because
the rows span every clinic; it refuses to run as a role that RLS would filter.
"""

from __future__ import annotations

import os

import psycopg

from app.core.security import decrypt_field, encrypt_field

# (table, primary key, ciphertext column) — every column written with encrypt_field.
ENCRYPTED_COLUMNS = (
    ("mfa_methods", "id", "secret_ciphertext"),
    ("patient_documents", "id", "original_filename_ciphertext"),
    ("browser_push_subscriptions", "id", "encrypted_credentials"),
)


def connection_url() -> str:
    value = os.environ.get("DATABASE_MIGRATION_URL")
    if not value:
        raise SystemExit("DATABASE_MIGRATION_URL is required")
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def main() -> None:
    with psycopg.connect(connection_url()) as conn:
        sees_all = conn.execute(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchone()[0]
        if not sees_all:
            raise SystemExit("refusing to run: this role is subject to RLS and would skip rows")
        for table, pk, column in ENCRYPTED_COLUMNS:
            rows = conn.execute(f"SELECT {pk}, {column} FROM {table} WHERE {column} IS NOT NULL").fetchall()
            for row_id, ciphertext in rows:
                conn.execute(
                    f"UPDATE {table} SET {column} = %s WHERE {pk} = %s",
                    (encrypt_field(decrypt_field(ciphertext)), row_id),
                )
            print(f"{table}.{column}: {len(rows)} re-encrypted")
        conn.commit()


if __name__ == "__main__":
    main()
