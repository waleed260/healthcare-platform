"""Give a clinic its own printable identity: logo, address, phone, email.

Encounters, invoices, and public forms all render a clinic letterhead. Keeping the
branding on ``clinics`` (rather than duplicating it in each website brand document)
means one value is used everywhere and tenant isolation is unchanged.

The composite foreign key ``(id, logo_media_id)`` reuses the existing
``website_media (clinic_id, id)`` unique constraint, so a clinic can only point its
logo at media it already owns.
"""
from alembic import op


revision = "0110_clinic_branding"
down_revision = "0109_users_deleted_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE clinics ADD COLUMN logo_media_id uuid NULL")
    op.execute("ALTER TABLE clinics ADD COLUMN address_line text NULL")
    op.execute("ALTER TABLE clinics ADD COLUMN phone text NULL")
    op.execute("ALTER TABLE clinics ADD COLUMN email text NULL")
    op.execute(
        """
        ALTER TABLE clinics
        ADD CONSTRAINT fk_clinics_logo_media
        FOREIGN KEY (id, logo_media_id)
        REFERENCES website_media (clinic_id, id)
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE clinics DROP CONSTRAINT IF EXISTS fk_clinics_logo_media")
    op.execute("ALTER TABLE clinics DROP COLUMN IF EXISTS email")
    op.execute("ALTER TABLE clinics DROP COLUMN IF EXISTS phone")
    op.execute("ALTER TABLE clinics DROP COLUMN IF EXISTS address_line")
    op.execute("ALTER TABLE clinics DROP COLUMN IF EXISTS logo_media_id")
