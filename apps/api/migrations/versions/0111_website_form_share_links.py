"""Give every website form an unguessable public share link.

Clinic owners hand these links to their own patients, so the link must carry the
clinic identity and must be revocable. The slug is a capability URL: rotating it
invalidates the previous link without touching the form itself.
"""
from alembic import op


revision = "0111_website_form_share_links"
down_revision = "0110_clinic_branding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE website_forms ADD COLUMN public_slug text NULL")
    op.execute("CREATE UNIQUE INDEX uq_website_forms_public_slug ON website_forms (public_slug)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_website_forms_public_slug")
    op.execute("ALTER TABLE website_forms DROP COLUMN IF EXISTS public_slug")
