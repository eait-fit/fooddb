"""Schema and engine.

`product` is one real-world product or food. `food` is one source record, linked to
the product matching assigned it to. `observation` is append-only: one value per
source record, nutrient and observation time (null = withdrawn). Only a review
decision changes a row: a pending value becomes accepted or rejected, once.
`fooddb.resolve` picks the served value per product and field.
"""

import os
from functools import cache

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    column,
    create_engine,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.engine import Engine

metadata = MetaData()

product = Table(
    "product",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("merged_into", BigInteger, ForeignKey("product.id")),
    Column("group_id", BigInteger, ForeignKey("product_group.id")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("product_merged_into_idx", "merged_into"),
    Index("product_group_id_idx", "group_id"),
)

# Records of different barcodes that are the same product. Members stay products of their own —
# their barcode and label values do not move; `group_id` only folds them in search. `members`
# records the set the group was made with, so pending and refused groups (no `group_id` written)
# and the undo still know who they covered.
product_group = Table(
    "product_group",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("method", Text, nullable=False),  # "rules" | "llm" | "admin"
    Column("status", Text, nullable=False, server_default="accepted"),
    Column("members", ARRAY(BigInteger), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("decided_by", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("note", Text),
    CheckConstraint("method in ('rules','llm','admin')", name="product_group_method"),
    CheckConstraint("status in ('accepted','pending','refused','undone','reverted')", name="product_group_status"),
)

food = Table(
    "food",
    metadata,
    Column("id", Text, primary_key=True),  # "<source>:<code>"
    Column("product_id", BigInteger, ForeignKey("product.id"), nullable=False),
    Column("source", Text, nullable=False),
    Column("layer", Text, nullable=False),  # "core" or "off" (ODbL)
    Column("licence", Text, nullable=False),
    Column("gtin14", Text),
    Column("name", Text, nullable=False),
    Column("brand", Text),
    Column("lang", Text),
    Column("serving_text", Text),
    Column("serving_g", Numeric),
    Column("category", Text),  # fooddb category (checks.CATEGORIES), null when unknown
    Column("flags", ARRAY(Text), nullable=False, server_default="{}"),
    # OFF records only: countries_tags, the markets the product is sold in (?country= ranking).
    Column("markets", ARRAY(Text), nullable=False, server_default="{}"),
    # OFF records only: {kind: {"lang", "rev"}} for the front and nutrition photos, never bytes. {} = checked, OFF has none; null = not checked.
    Column("images", JSONB(none_as_null=True)),
    Column("source_updated_at", DateTime(timezone=True)),
    Column("fetched_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("food_gtin14_idx", "gtin14"),
    Index("food_product_idx", "product_id"),
    # Names match diacritic-free through f_unaccent (migration 0021): "paella" finds "Paëlla".
    Index("food_name_trgm_idx", func.f_unaccent(column("name")).label("un"), postgresql_using="gin",
          postgresql_ops={"un": "gin_trgm_ops"}),
    # The core layer alone (~30k of ~3M records): a search without OFF reads only these names.
    Index("food_core_name_trgm_idx", func.f_unaccent(column("name")).label("un"), postgresql_using="gin",
          postgresql_ops={"un": "gin_trgm_ops"}, postgresql_where=text("layer = 'core'")),
)

# A record's names in other languages than `food.name`: origin 'source' is what its source states
# (BLS German, CIQUAL French, Frida Danish, Matvaretabellen Norwegian — a refetch restates only
# these), 'mt' is an agent-written translation (data/names/mt/*.tsv). Search matches them all.
food_name = Table(
    "food_name",
    metadata,
    Column("food_id", Text, ForeignKey("food.id", ondelete="CASCADE"), primary_key=True),
    Column("lang", Text, primary_key=True),
    Column("origin", Text, primary_key=True, server_default="source"),
    Column("name", Text, nullable=False),
    # Source-stated names ride under the record's licence; agent-written ones under AGPL-3.0.
    Column("licence", Text, nullable=False, server_default=""),
    Index("food_name_name_trgm_idx", func.f_unaccent(column("name")).label("un"), postgresql_using="gin",
          postgresql_ops={"un": "gin_trgm_ops"}),
)

observation = Table(
    "observation",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("food_id", Text, ForeignKey("food.id"), nullable=False),
    Column("nutrient", Text, nullable=False),  # FAO INFOODS tagname
    Column("value_per_100", Numeric),  # null = the source withdrew this field
    Column("unit", Text, nullable=False),
    Column("basis", Text, nullable=False, server_default="100g"),  # "100g" | "100ml"
    Column("status", Text, nullable=False, server_default="accepted"),  # accepted | pending | rejected
    Column("source", Text, nullable=False),
    Column("licence", Text, nullable=False),
    Column("observed_at", DateTime(timezone=True), nullable=False),
    Column("ingested_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("reviewed_by", Text),
    Column("reviewed_at", DateTime(timezone=True)),
    Column("review_note", Text),
    Column("evidence", Text),  # sha256 of the label photo the value was read from; null: the source record
    Index("observation_pending_idx", "food_id", postgresql_where=text("status = 'pending'")),
    # The pending list's filter dropdowns and default sort each read one of these covering indexes:
    # a distinct value list or a top page scans the pending index entries only, never the heap (#207).
    Index("observation_pending_source_idx", "source", postgresql_where=text("status = 'pending'")),
    Index("observation_pending_nutrient_idx", "nutrient", postgresql_where=text("status = 'pending'")),
    Index("observation_pending_basis_idx", "basis", postgresql_where=text("status = 'pending'")),
    Index("observation_pending_observed_at_idx", "observed_at", postgresql_where=text("status = 'pending'")),
)

fetch_run = Table(
    "fetch_run",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("fetcher", Text, nullable=False),
    Column("ref", Text, nullable=False),  # file name or release the run consumed
    Column("code", Text),  # the fetcher's own version (fetcher.CODE); null on runs before the column
    Column("status", Text, nullable=False),  # running | done | failed
    Column("foods", Integer, nullable=False, server_default="0"),
    Column("observations", Integer, nullable=False, server_default="0"),
    Column("error", Text),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
)


# One row per merge (matching) and per split (a reviewer). A run's merges share `at`.
merge_log = Table(
    "merge_log",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("kind", Text, nullable=False),  # "merge" | "split" | "group" | "ungroup"
    Column("from_product", BigInteger, ForeignKey("product.id"), nullable=False),
    Column("into_product", BigInteger, ForeignKey("product.id"), nullable=False),
    Column("food_ids", ARRAY(Text), nullable=False),  # the records that moved
    Column("probability", Float),  # merge: the best match probability that joined from_product
    Column("threshold", Float),
    Column("by", Text),
    Column("note", Text),
    CheckConstraint("kind in ('merge', 'split', 'group', 'ungroup')", name="merge_log_kind"),
    Index("merge_log_food_ids_idx", "food_ids", postgresql_using="gin"),
)

# Products whose resolved values can differ since the last snapshot build. Statement-level
# triggers on observation, food and product write it (migration 0018); each build drains it.
snapshot_dirty = Table(
    "snapshot_dirty",
    metadata,
    Column("product_id", BigInteger, primary_key=True),
)

# Record pairs that matching never puts in one product. A split writes them.
cannot_link = Table(
    "cannot_link",
    metadata,
    Column("food_a", Text, ForeignKey("food.id"), primary_key=True),
    Column("food_b", Text, ForeignKey("food.id"), primary_key=True),
    Column("by", Text, nullable=False),
    Column("note", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("food_a < food_b", name="cannot_link_ordered"),
)

account = Table(
    "account",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("email", Text, nullable=False, unique=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("credits", BigInteger, nullable=False, server_default="0"),
    Column("unlimited", Boolean, nullable=False, server_default=false()),
    Column("stripe_customer_id", Text),
    CheckConstraint("email = lower(email)", name="account_email_lower"),
    CheckConstraint("credits >= 0", name="account_credits"),
)

purchase = Table(
    "purchase",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("account_id", BigInteger, ForeignKey("account.id"), nullable=False),
    Column("stripe_session_id", Text, nullable=False, unique=True),
    Column("amount_cents", Integer, nullable=False),
    Column("currency", Text, nullable=False),
    Column("credits", BigInteger, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


def database_url() -> str:
    # No default: a default is slot 0's database, which a linked worktree must never touch.
    url = os.environ.get("FOODDB__BACKEND__DATABASE_URL")
    if not url:
        raise RuntimeError("FOODDB__BACKEND__DATABASE_URL is unset; run through ./dev (./dev cli …) or export it")
    return url


@cache
def engine() -> Engine:
    return create_engine(database_url(), pool_pre_ping=True)
