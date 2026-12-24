"""Product groups review round 4 (#202, o-rv204): the job's own undo — `sync` dropping a set
that no longer holds, `match.run` undoing a group a merge broke — marks the row 'reverted'
instead of 'undone'. 'undone' stays the human act and, with 'refused', keeps its members out
of future rules groups; 'reverted' decides nothing, so a set the rule moved on from can be
proposed again. A partial index on decided member sets serves create's refused-set lookup.

Revision ID: 0028
Revises: 0027
"""

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"


def upgrade() -> None:
    op.drop_constraint("product_group_status", "product_group")
    op.create_check_constraint("product_group_status", "product_group",
                               "status in ('accepted','pending','refused','undone','reverted')")
    # A partial index on id: a btree on the array itself cannot index members past ~700 ids
    # and cannot serve && anyway — decided rows are few, the status filter is what helps.
    op.create_index("product_group_decided_idx", "product_group", ["id"],
                    postgresql_where=sa.text("status in ('refused','undone')"))


def downgrade() -> None:
    op.execute("update product_group set status = 'undone' where status = 'reverted'")
    op.drop_index("product_group_decided_idx", "product_group")
    op.drop_constraint("product_group_status", "product_group")
    op.create_check_constraint("product_group_status", "product_group",
                               "status in ('accepted','pending','refused','undone')")
