"""Let platform admins delete a plan that no clinic subscription references.

Migration 0064 deliberately granted only SELECT/INSERT/UPDATE on plans and
feature_limits because nothing deleted plans. The console now exposes a Delete
action, so the runtime role needs DELETE on those two tables. The API still
refuses to delete a plan that any clinic_subscriptions row points at
(plan_id is ON DELETE RESTRICT), so billing history can never lose its plan.
"""
from alembic import op

revision = "0107_admin_delete_grants"
down_revision = "0106_signup_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("GRANT DELETE ON plans, feature_limits TO healthcare_runtime")


def downgrade() -> None:
    op.execute("REVOKE DELETE ON plans, feature_limits FROM healthcare_runtime")
