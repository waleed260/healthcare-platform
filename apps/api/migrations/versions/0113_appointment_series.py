"""Recurring appointment series linkage.

Each occurrence in a recurring series shares a series_id and stores the rule
that produced it. Single appointments keep both columns NULL.
"""
from alembic import op


revision = "0113_appointment_series"
down_revision = "0112_search_trgm_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE appointments ADD COLUMN series_id uuid NULL")
    op.execute("ALTER TABLE appointments ADD COLUMN recurrence_rule text NULL")
    op.execute(
        "ALTER TABLE appointments ADD CONSTRAINT ck_appointments_recurrence_rule "
        "CHECK (recurrence_rule IS NULL OR recurrence_rule IN ('weekly', 'monthly'))"
    )
    op.execute(
        "CREATE INDEX ix_appointments_series_id ON appointments (clinic_id, series_id) "
        "WHERE series_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_appointments_series_id")
    op.execute("ALTER TABLE appointments DROP CONSTRAINT IF EXISTS ck_appointments_recurrence_rule")
    op.execute("ALTER TABLE appointments DROP COLUMN IF EXISTS recurrence_rule")
    op.execute("ALTER TABLE appointments DROP COLUMN IF EXISTS series_id")
