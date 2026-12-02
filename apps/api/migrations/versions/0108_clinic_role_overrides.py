"""Let a clinic customise a shared system role without touching other clinics.

System roles (clinic_id IS NULL) are shared by every clinic, and role_permissions
has no RLS, so editing one in place would change it for all tenants. Instead the
staff API copies the role into the clinic (same name, is_system = true) and moves
that clinic's assignments onto the copy; based_on_role_id links the copy to the
shared role it replaces so the shared one is hidden for that clinic only.
"""
from alembic import op


revision = "0108_clinic_role_overrides"
down_revision = "0107_admin_delete_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE roles ADD COLUMN based_on_role_id uuid NULL REFERENCES roles(id) ON DELETE CASCADE")
    op.execute(
        "CREATE UNIQUE INDEX uq_roles_clinic_based_on ON roles (clinic_id, based_on_role_id) "
        "WHERE based_on_role_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_roles_clinic_based_on")
    op.execute("ALTER TABLE roles DROP COLUMN IF EXISTS based_on_role_id")
