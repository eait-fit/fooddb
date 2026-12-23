"""Product groups: different barcodes that are the same product, bundled for search (#202).

A merge says "these records are one product" and moves them; a group says "these products are
the same food" and changes nothing they carry — every member keeps its own barcode and label
values, `product.group_id` only folds the set to one entry in search. The audit trail reuses
`merge_log`: kind 'group' when a member joins (into_product = the representative, the lowest
member id, as merges keep), 'ungroup' when it leaves. An undo is one `ungroup` call on the
group — every member's `group_id` clears and the log records the leaving.

`cannot_link` always wins: a pair of records a reviewer split apart can never sit in two
members of one group, and `create` refuses such a set outright.
"""

from sqlalchemy import func, text, update

from fooddb.db import engine, merge_log, product, product_group

class CannotLink(ValueError):
    pass


class NotPending(ValueError):
    pass


class NotAccepted(ValueError):
    pass


def _forbidden(conn, members: list[int]) -> list[tuple[int, int]]:
    """Member pairs whose record sets hold a cannot-link pair — a group must never join them."""
    return [tuple(r) for r in conn.execute(text("""
        select distinct a.product_id, b.product_id
        from cannot_link c
        join food a on a.id = c.food_a
        join food b on b.id = c.food_b
        where a.product_id = any(:m) and b.product_id = any(:m)
          and a.product_id <> b.product_id
    """), {"m": members})]


def _apply(conn, gid: int, members: list[int], kind: str, by: str | None, note: str | None) -> None:
    """Write the membership (`product.group_id`) and one merge_log row per member."""
    rep = members[0]
    conn.execute(update(product).where(product.c.id.in_(members))
                 .values(group_id=gid if kind == "group" else None))
    for pid in members:
        ids = conn.execute(text("select id from food where product_id = :p order by id"),
                           {"p": pid}).scalars().all()
        conn.execute(merge_log.insert().values(kind=kind, from_product=pid, into_product=rep,
                                               food_ids=ids, by=by, note=note))


def create(member_ids: list[int], method: str, *, status: str = "accepted",
           by: str | None = None, note: str | None = None) -> int:
    """Make a group of products. 'accepted' (the default) applies membership at once;
    'pending' only records the proposal — `decide` applies or refuses it."""
    members = sorted(set(member_ids))
    if len(members) < 2:
        raise ValueError("a group needs at least two products")
    with engine().begin() as conn:
        conflicts = _forbidden(conn, members)
        if conflicts:
            raise CannotLink(f"cannot_link pairs between members: {conflicts}")
        gid = conn.execute(product_group.insert().values(
            method=method, status=status, members=members, note=note,
            decided_by=by if status != "pending" else None,
            decided_at=func.now() if status != "pending" else None,
        ).returning(product_group.c.id)).scalar_one()
        if status == "accepted":
            _apply(conn, gid, members, "group", by, note)
    return gid


def decide(group_id: int, verdict: str, by: str, note: str | None = None) -> dict:
    """Decide a pending group: 'accepted' applies it, 'refused' leaves the products alone and
    keeps the row so the same set is not proposed again."""
    if verdict not in ("accepted", "refused"):
        raise ValueError(f"verdict must be 'accepted' or 'refused', not {verdict!r}")
    with engine().begin() as conn:
        row = conn.execute(text("select status, members from product_group where id = :g for update"),
                           {"g": group_id}).first()
        if row is None:
            raise LookupError(f"product_group {group_id} not found")
        if row.status != "pending":
            raise NotPending(f"product_group {group_id} is {row.status}, not pending")
        members = sorted(row.members)
        if verdict == "accepted":
            conflicts = _forbidden(conn, members)
            if conflicts:
                raise CannotLink(f"cannot_link pairs between members: {conflicts}")
            _apply(conn, group_id, members, "group", by, note)
        conn.execute(update(product_group).where(product_group.c.id == group_id)
                     .values(status=verdict, decided_by=by, decided_at=func.now(),
                             note=note if note is not None else product_group.c.note))
    return {"group_id": group_id, "status": verdict, "members": members}


def ungroup(group_id: int, by: str, note: str | None = None) -> dict:
    """Take a live group apart as a whole: every member's `group_id` clears and the members
    keep their own products. The group row stays as 'undone'."""
    with engine().begin() as conn:
        row = conn.execute(text("select status, members from product_group where id = :g for update"),
                           {"g": group_id}).first()
        if row is None:
            raise LookupError(f"product_group {group_id} not found")
        if row.status != "accepted":
            raise NotAccepted(f"product_group {group_id} is {row.status}, not accepted")
        members = sorted(row.members)
        _apply(conn, group_id, members, "ungroup", by, note)
        conn.execute(update(product_group).where(product_group.c.id == group_id)
                     .values(status="undone", decided_by=by, decided_at=func.now(),
                             note=note if note is not None else product_group.c.note))
    return {"group_id": group_id, "status": "undone", "members": members}
