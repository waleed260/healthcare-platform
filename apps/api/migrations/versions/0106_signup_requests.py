"""Public clinic signup requests: a platform-level approval queue that feeds the
existing clinic-creation + owner-invitation flow.

A pending request grants NO access and creates NO clinic or user. A Platform
Super Admin approves it (which creates exactly one clinic and issues a normal
OWNER staff invitation) or rejects it. Reuses the existing invitation, RBAC,
tenant-isolation (RLS) and audit systems — no new auth model.

Why no clinic_id / no RLS: a signup request exists BEFORE any tenant does, so it
cannot be clinic-scoped. It follows the same pre-tenant convention as
``password_reset_tokens`` and ``auth_rate_limit_buckets`` (no clinic_id, no RLS):
public access is restricted at the route to an unguessable ``public_reference``
and returns no PII, and all review endpoints require platform-admin
authorization. The RLS contract checker only requires FORCE RLS on tables that
carry a clinic_id, so this adds nothing to the tenant-isolation surface and
weakens nothing.
"""
from alembic import op

revision = "0106_signup_requests"
down_revision = "0105_fix_theme_instances_nullif"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE signup_requests (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            public_reference text NOT NULL,          -- unguessable token for the public status lookup
            clinic_name text NOT NULL,
            owner_name text NOT NULL,
            normalized_email text NOT NULL,
            contact_number text NULL,
            clinic_type text NULL,
            requested_plan_code text NULL,           -- soft reference to plans.code (plans may change)
            timezone text NOT NULL DEFAULT 'UTC',
            default_currency char(3) NOT NULL DEFAULT 'PKR',
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
            reviewed_by_user_id uuid NULL REFERENCES users (id) ON DELETE SET NULL,
            reviewed_at timestamptz NULL,
            rejection_reason text NULL,              -- shown to the applicant only if email is configured
            created_clinic_id uuid NULL REFERENCES clinics (id) ON DELETE SET NULL,
            invitation_id uuid NULL,                 -- soft reference to the owner staff_invitations row
            invitation_delivery text NOT NULL DEFAULT 'pending'
                CHECK (invitation_delivery IN ('pending', 'manual', 'sent', 'failed')),
            version integer NOT NULL DEFAULT 1,
            submitted_at timestamptz NOT NULL DEFAULT now(),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    # Unguessable public reference → one row; the public status endpoint looks up by this only.
    op.execute("CREATE UNIQUE INDEX uq_signup_requests_reference ON signup_requests (public_reference)")
    # At most one OPEN (pending) request per email, so a resubmit collapses instead of duplicating.
    op.execute("CREATE UNIQUE INDEX uq_signup_requests_pending_email "
               "ON signup_requests (normalized_email) WHERE status = 'pending'")
    # Review-queue ordering for the admin list.
    op.execute("CREATE INDEX ix_signup_requests_status ON signup_requests (status, submitted_at DESC)")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON signup_requests TO healthcare_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS signup_requests")
