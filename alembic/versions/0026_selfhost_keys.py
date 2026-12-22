"""Free keys for self-hosted Calodex (#198). `account.selfhost` marks an account whose key
request we approved; the portal then mints day-limited keys for it. `api_key.day_limit` is
the requests-per-day cap the key enforces and what makes it free: a day-limited key never
draws a credit. `key_request` is the request queue a signed-in account posts to and an
admin decides; an approved row waits for the account to claim the minted key, recorded in
`delivered_key_id`. At most one pending request per account.

Revision ID: 0026
Revises: 0025
"""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"


def upgrade() -> None:
    op.add_column("account", sa.Column("selfhost", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("api_key", sa.Column("day_limit", sa.Integer()))
    op.create_check_constraint("api_key_day_limit", "api_key", "day_limit > 0")
    op.create_table(
        "key_request",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("account_id", sa.BigInteger, sa.ForeignKey("account.id"), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("decided_by", sa.Text()),
        sa.Column("delivered_key_id", sa.BigInteger, sa.ForeignKey("api_key.id")),
        sa.CheckConstraint("status in ('pending', 'approved', 'rejected')", name="key_request_status"),
    )
    op.create_index("key_request_pending", "key_request", ["account_id"], unique=True,
                    postgresql_where=sa.text("status = 'pending'"))


def downgrade() -> None:
    op.drop_table("key_request")
    op.drop_constraint("api_key_day_limit", "api_key")
    op.drop_column("api_key", "day_limit")
    op.drop_column("account", "selfhost")
