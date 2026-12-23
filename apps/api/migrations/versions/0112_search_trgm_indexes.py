"""Add trigram indexes for the global search box.

Global search runs ILIKE '%term%' on patient names/numbers, lead names,
invoice numbers, and appointment references. Without trigram indexes these
become full scans as a clinic's data grows.
"""
from alembic import op

revision = "0112_search_trgm_indexes"
down_revision = "0111_website_form_share_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("CREATE INDEX IF NOT EXISTS ix_patients_clinic_number_trgm ON patients USING gin (patient_number gin_trgm_ops) WHERE archived_at IS NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_leads_clinic_name_trgm ON leads USING gin (full_name gin_trgm_ops) WHERE archived_at IS NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_invoices_clinic_number_trgm ON invoices USING gin (invoice_number gin_trgm_ops)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_appointments_clinic_reference_trgm ON appointments USING gin (reference gin_trgm_ops) WHERE archived_at IS NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_appointments_clinic_reference_trgm")
    op.execute("DROP INDEX IF EXISTS ix_invoices_clinic_number_trgm")
    op.execute("DROP INDEX IF EXISTS ix_leads_clinic_name_trgm")
    op.execute("DROP INDEX IF EXISTS ix_patients_clinic_number_trgm")
