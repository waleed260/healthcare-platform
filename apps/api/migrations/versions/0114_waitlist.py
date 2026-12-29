"""Waitlist entries for freed-slot offers.

A waitlist entry records a patient (or anonymous lead) waiting for a service/doctor/day.
When a matching appointment is cancelled, the freed slot is offered to waiting entries.
"""
from alembic import op


revision = "0114_waitlist"
down_revision = "0113_appointment_series"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE waitlist_entries (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            clinic_id uuid NOT NULL,
            patient_id uuid NULL,
            patient_name text NULL,
            service_id uuid NOT NULL,
            doctor_id uuid NULL,
            branch_id uuid NOT NULL,
            preferred_date date NULL,
            preferred_time time NULL,
            status text NOT NULL DEFAULT 'waiting'
                CHECK (status IN ('waiting', 'offered', 'accepted', 'expired', 'cancelled')),
            offered_starts_at timestamptz NULL,
            offered_appointment_id uuid NULL,
            notes text NULL,
            version integer NOT NULL DEFAULT 1,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            archived_at timestamptz NULL,
            CONSTRAINT uq_waitlist_entries_clinic_id UNIQUE (clinic_id, id),
            FOREIGN KEY (clinic_id, patient_id) REFERENCES patients (clinic_id, id) ON DELETE SET NULL,
            FOREIGN KEY (clinic_id, service_id) REFERENCES services (clinic_id, id) ON DELETE RESTRICT,
            FOREIGN KEY (clinic_id, doctor_id) REFERENCES doctor_profiles (clinic_id, id) ON DELETE SET NULL,
            FOREIGN KEY (clinic_id, branch_id) REFERENCES branches (clinic_id, id) ON DELETE RESTRICT,
            FOREIGN KEY (clinic_id, offered_appointment_id) REFERENCES appointments (clinic_id, id) ON DELETE SET NULL
        )
    """)
    op.execute("ALTER TABLE waitlist_entries ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE waitlist_entries FORCE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY waitlist_entries_tenant_policy ON waitlist_entries "
               "USING (clinic_id = NULLIF(current_setting('app.clinic_id', true), '')::uuid) "
               "WITH CHECK (clinic_id = NULLIF(current_setting('app.clinic_id', true), '')::uuid)")
    op.execute("CREATE INDEX ix_waitlist_entries_branch_service ON waitlist_entries (clinic_id, branch_id, service_id, status)")
    op.execute("CREATE INDEX ix_waitlist_entries_doctor ON waitlist_entries (clinic_id, doctor_id, status) WHERE doctor_id IS NOT NULL")
    op.execute("CREATE INDEX ix_waitlist_entries_preferred_date ON waitlist_entries (clinic_id, preferred_date) WHERE preferred_date IS NOT NULL")
    op.execute("GRANT SELECT, INSERT, UPDATE ON waitlist_entries TO healthcare_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS waitlist_entries")
