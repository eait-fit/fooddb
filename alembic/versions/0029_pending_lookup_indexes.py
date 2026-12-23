"""Covering partial indexes for the pending-value list (#207). The admin's pending page asks
Postgres, per render, for `distinct source | nutrient | basis where status = 'pending'` (the
filter dropdowns) and `... order by observed_at desc limit 25` (the default sort). The only
pending index was on `food_id`, so each of those scanned every pending index entry and
heap-fetched the row for its value: ~1.3 s per dropdown, ~0.5 s per sort on production.

One single-column `where status = 'pending'` index per column turns each into an index-only
scan of the ~600 k pending entries (measured 0.1–0.15 s at that scale; the sort reads the
index in order and stops at the page). `concurrently` keeps writes open while building, at
two costs. A build scans the heap twice — a `count(*)` scan of `observation` (6.1 GB, 26.8 M
rows) measures ~3 s on production-size data, so each build is well under a minute — but it
first has to wait out every transaction older than itself, such as a snapshot export or the
matcher's catalogue read: a migrate that appears stuck is waiting, and cancelling it is the
bad outcome, not the fix. A cancelled build leaves an INVALID index behind, which is why each
create drops `if exists` first: `create ... if not exists` would skip the invalid index and
stamp the version anyway.

Revision ID: 0029
Revises: 0027
"""

from alembic import op

revision = "0029"
down_revision = "0027"

_COLUMNS = ("source", "nutrient", "basis", "observed_at")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for col in _COLUMNS:
            op.execute(f"drop index concurrently if exists observation_pending_{col}_idx")
            op.execute(f"create index concurrently observation_pending_{col}_idx "
                       f"on observation ({col}) where status = 'pending'")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for col in _COLUMNS:
            op.execute(f"drop index concurrently if exists observation_pending_{col}_idx")
