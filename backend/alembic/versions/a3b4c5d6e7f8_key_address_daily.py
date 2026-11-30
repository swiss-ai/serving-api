"""key_address_daily — network addresses an API key was used from

Revision ID: a3b4c5d6e7f8
Revises: e2f3a4b5c6d7
Create Date: 2026-11-30

Backs the "Where your key was used" section of the usage page: an
account-activity view, like a list of recent sign-in locations, that lets a
user see where their own key has been used from. Keyed by (day, user,
address) like usage_daily, so it grows with distinct combinations rather
than requests. IPv6 is stored as a /64 prefix and distinct addresses per
user per day are capped, both in backend/services/address_service.py, which
also deletes rows older than 90 days.
"""

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision = "a3b4c5d6e7f8"
down_revision = "e2f3a4b5c6d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "key_address_daily",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("owner_email", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("address", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("requests", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("first_seen", sa.DateTime(), nullable=False),
        sa.Column("last_seen", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("day", "owner_email", "address"),
    )
    # The read pattern is one user's recent history. Retention deletes by
    # day, which the primary key (day first) already serves.
    op.create_index(
        "ix_key_address_daily_owner_day", "key_address_daily", ["owner_email", "day"]
    )


def downgrade() -> None:
    op.drop_index("ix_key_address_daily_owner_day", table_name="key_address_daily")
    op.drop_table("key_address_daily")
