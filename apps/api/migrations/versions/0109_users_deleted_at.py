"""Mark staff deleted after removal while their records keep pointing at them.

A removed staff member with clinic history (appointments, invoices, notes...) cannot be
row-deleted without breaking authorship. Deleting such a person scrubs their login (email,
password, sessions, roles) and sets deleted_at so they leave the Removed staff list.
"""
from alembic import op


revision = "0109_users_deleted_at"
down_revision = "0108_clinic_role_overrides"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN deleted_at timestamptz NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS deleted_at")
