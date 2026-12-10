"""drop self-serve monitoring rules

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
Create Date: 2026-12-10

The /v1/profile/monitoring endpoints are removed: users can no longer turn
on recording of their own requests. Rules they created (source 'self') would
otherwise keep recording until their TTL lapses, up to 90 days, with no way
left for the user to withdraw them, so they are deleted here. Recording is
now only ever started by a superadmin (source 'admin').
"""

from alembic import op

revision = "b4c5d6e7f8a9"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM user_monitoring_rule WHERE source = 'self'")


def downgrade() -> None:
    # The deleted opt-ins are not restored.
    pass
