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

from fooddb import resolve
from fooddb.db import engine, merge_log, product, product_group

class CannotLink(ValueError):
    pass


class AlreadyGrouped(ValueError):
    pass


class RefusedSet(ValueError):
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
    """Write the membership (`product.group_id`) and one merge_log row per member. An ungroup
    clears and logs only products that still carry this group — a member already folded into a
    newer group stays put."""
    rep = members[0]
    if kind == "ungroup":
        live = sorted(conn.execute(text("select id from product where id = any(cast(:m as bigint[])) and group_id = :g"),
                                   {"m": members, "g": gid}).scalars())
        conn.execute(update(product).where(product.c.id.in_(live)).values(group_id=None))
        members = live
    else:
        conn.execute(update(product).where(product.c.id.in_(members)).values(group_id=gid))
    for pid in members:
        ids = conn.execute(text("select id from food where product_id = :p order by id"),
                           {"p": pid}).scalars().all()
        conn.execute(merge_log.insert().values(kind=kind, from_product=pid, into_product=rep,
                                               food_ids=ids, by=by, note=note))


def _require_free(conn, members: list[int]) -> None:
    """A member already inside a live group is refused, never silently moved. Every member row
    is locked in id order first — without that, two overlapping creates both pass the check on a
    free product and one steals the other's member (o-rv203)."""
    # Two statements: after a lock wait Postgres returns the updated product row but the join
    # columns stay stale, so the group's status must be read after the lock, not joined in it.
    rows = conn.execute(text("select id, group_id from product where id = any(cast(:m as bigint[])) "
                             "order by id for update"), {"m": members}).all()
    gids = [r.group_id for r in rows if r.group_id is not None]
    if gids:
        live = dict(conn.execute(text("select id, 1 from product_group where id = any(cast(:g as bigint[])) "
                                      "and status = 'accepted'"), {"g": gids}).all())
        taken = [(r.id, r.group_id) for r in rows if r.group_id in live]
        if taken:
            raise AlreadyGrouped(f"already in a live group: {sorted(taken)}")


def create(member_ids: list[int], method: str, *, status: str = "accepted",
           by: str | None = None, note: str | None = None) -> int:
    """Make a group of products. 'accepted' (the default) applies membership at once;
    'pending' only records the proposal — `decide` applies or refuses it."""
    with engine().begin() as conn:
        # Locks before every check (o-rv203): a merge mid-transaction must not slip a
        # merged-away member or a cannot_link pair past a stale read. The named ids lock
        # first; _require_free locks the resolved members, survivors included.
        conn.execute(text("select id from product where id = any(cast(:m as bigint[])) "
                          "order by id for update"), {"m": list(set(member_ids))})
        members = sorted(set(resolve.canonical(list(set(member_ids)), conn)))
        if len(members) < 2:
            raise ValueError("a group needs at least two products")
        if status == "accepted":
            _require_free(conn, members)
        decided = conn.execute(text("select id from product_group where members = cast(:m as bigint[]) and status = 'refused'"),
                               {"m": members}).scalar()
        if decided is not None:
            raise RefusedSet(f"the same member set was refused as group {decided}")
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
        if verdict == "accepted":
            # Same order as create: member locks first, then resolution and every check.
            conn.execute(text("select id from product where id = any(cast(:m as bigint[])) "
                              "order by id for update"), {"m": list(row.members)})
            members = sorted(set(resolve.canonical(list(row.members), conn)))
            if len(members) < 2:
                raise ValueError("fewer than two products remain after resolving merges")
            _require_free(conn, members)
            conflicts = _forbidden(conn, members)
            if conflicts:
                raise CannotLink(f"cannot_link pairs between members: {conflicts}")
            _apply(conn, group_id, members, "group", by, note)
        else:
            members = sorted(set(resolve.canonical(list(row.members), conn)))
        conn.execute(update(product_group).where(product_group.c.id == group_id)
                     .values(status=verdict, decided_by=by, decided_at=func.now(),
                             members=members,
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
        _undo(conn, group_id, members, by, note)
    return {"group_id": group_id, "status": "undone", "members": members}


def _undo(conn, group_id: int, members: list[int], by: str | None, note: str | None) -> None:
    """The undo half of `ungroup`, on a caller's transaction: clears membership, logs it and
    marks the row undone. `review.split` and `match.run` call it inside their own writes."""
    _apply(conn, group_id, members, "ungroup", by, note)
    conn.execute(update(product_group).where(product_group.c.id == group_id)
                 .values(status="undone", decided_by=by, decided_at=func.now(),
                         note=note if note is not None else product_group.c.note))
