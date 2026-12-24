"""Product groups (#202). Records of different barcodes can be the same product — the same
ketchup re-registered by another shop's app. A `product_group` bundles products search should
show once. Live membership sits on `product.group_id`; `product_group.members` keeps the set
the group was made with (for the undo and for pending/refused groups, whose members carry no
`group_id`). `merge_log` gains kinds 'group' and 'ungroup' so the audit trail and the undo look
exactly like merges and splits: one row per member, `into_product` the representative (lowest
member id).

Revision ID: 0027
Revises: 0026
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0027"
down_revision = "0026"


def upgrade() -> None:
    op.create_table(
        "product_group",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("method", sa.Text(), nullable=False),  # 'rules' | 'llm' | 'admin'
        sa.Column("status", sa.Text(), nullable=False, server_default="accepted"),
        sa.Column("members", ARRAY(sa.BigInteger()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("decided_by", sa.Text()),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("note", sa.Text()),
        sa.CheckConstraint("method in ('rules','llm','admin')", name="product_group_method"),
        sa.CheckConstraint("status in ('accepted','pending','refused','undone')", name="product_group_status"),
    )
    op.add_column("product", sa.Column("group_id", sa.BigInteger(),
                                       sa.ForeignKey("product_group.id")))
    op.create_index("product_group_id_idx", "product", ["group_id"])
    op.drop_constraint("merge_log_kind", "merge_log")
    op.create_check_constraint("merge_log_kind", "merge_log",
                               "kind in ('merge','split','group','ungroup')")


def downgrade() -> None:
    op.execute("delete from merge_log where kind in ('group', 'ungroup')")
    op.drop_constraint("merge_log_kind", "merge_log")
    op.create_check_constraint("merge_log_kind", "merge_log", "kind in ('merge','split')")
    op.drop_index("product_group_id_idx", "product")
    op.drop_column("product", "group_id")
    op.drop_table("product_group")
