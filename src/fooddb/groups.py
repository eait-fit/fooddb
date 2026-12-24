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

import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import func, select, text, update

from fooddb import resolve
from fooddb.db import engine, merge_log, product, product_group

NUTRIENTS = ("kcal", "protein", "fat", "carbs", "sodium")


def enabled() -> bool:
    """Group writes are off until $FOODDB__BACKEND__GROUPS=true (#202): a deploy alone writes
    nothing — the post-match task and the nightly run start only after the rule's groups were
    reviewed. A dry `sync` never writes either way."""
    return os.environ.get("FOODDB__BACKEND__GROUPS", "false").lower() == "true"

# The rule (#202): same brand and same name words is a candidate block; a group inside it must be
# a CLIQUE — every member within 3% (+1 absolute, match._near's slack) of every other on each
# nutrient known on both. kcal must be known on both. At least 3 of the 5 nutrients must be known
# on both — a weak name (only the brand's words, e.g. "Knorr" vs "Knorr", or a single word) needs
# all 5, because the name itself carried no information. No chains; unbranded records stay out.


def _near(a: float, b: float) -> bool:
    return abs(a - b) <= 0.03 * max(a, b) + 1


def _pair_ok(a: dict, b: dict, need: int) -> bool:
    if a["kcal"] is None or b["kcal"] is None:
        return False
    known = [c for c in NUTRIENTS if a[c] is not None and b[c] is not None]
    return len(known) >= need and all(_near(a[c], b[c]) for c in known)


def _block_cliques(members: list[dict], weak: bool) -> list[list[dict]]:
    """Greedy clique partition of one (brand, name) block: each record joins the first clique it
    is pairwise-compatible with in full, else starts a new one. Deterministic in unique_id order."""
    need = 5 if weak else 3
    cliques: list[list[dict]] = []
    for m in members:
        for c in cliques:
            if all(_pair_ok(m, o, need) for o in c):
                c.append(m)
                break
        else:
            cliques.append([m])
    return cliques


def candidate_sets(records: Iterator[dict], claimed: set[int] | None = None,
                   forbidden: dict[int, set[int]] | None = None,
                   dropped: list[tuple[int, int]] | None = None) -> list[list[int]]:
    """Prepared records (match._prepare's output) ordered by (brand, name_norm) -> member
    product-id sets, one per group. A product already `claimed` (by an earlier block) is passed
    over. A `forbidden` product pair keeps only the first id in order — kept ids are what a
    later id must not conflict with, so a member whose own blocker was dropped still groups
    (o-rv204 r3#1). `dropped`, when given, collects (kept id, dropped id) per refusal."""
    claimed = claimed if claimed is not None else set()
    forbidden = forbidden or {}
    out: list[list[int]] = []
    block: list[dict] = []
    key: tuple[str, str] | None = None

    def flush() -> None:
        if key is None or len(block) < 2:
            return
        brand, name_norm = key
        weak = set(name_norm.split()) <= set(brand.split()) or len(name_norm.split()) <= 1
        for clique in _block_cliques(sorted(block, key=lambda m: m["unique_id"]), weak):
            if len(clique) < 2:
                continue
            kept: list[int] = []
            for p in sorted({m["product_id"] for m in clique} - claimed):
                conflict = next((q for q in kept if q in forbidden.get(p, ())), None)
                if conflict is None:
                    kept.append(p)
                elif dropped is not None:
                    dropped.append((conflict, p))
            if len(kept) < 2:
                continue
            claimed.update(kept)
            out.append(kept)

    for r in records:
        if r["brand"] and r["name_norm"]:
            k = (r["brand"], r["name_norm"])
            if k != key:
                flush()
                key, block = k, []
            block.append(r)
    flush()
    return out


def _workdir() -> tempfile.TemporaryDirectory:
    """Same scratch parent as match but an own prefix: `fooddb run groups --dry` driven by hand
    runs beside the match worker, and sweeping `fooddb-match-*` on the way in would delete a
    live match's open dir (o-rv204#5). Only stale dirs of THIS prefix are swept."""
    from fooddb import dump

    parent = dump.directory() / "match-work"
    parent.mkdir(parents=True, exist_ok=True)
    for stale in parent.glob("fooddb-groups-*"):
        if stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
    return tempfile.TemporaryDirectory(prefix="fooddb-groups-", dir=parent)


def _ordered_catalogue() -> Iterator[dict]:
    """The catalogue ordered by (brand, name_norm), streamed out of a file-backed DuckDB the same
    way match materialises it: the ordered scan never coexists as Python objects."""
    import duckdb

    from fooddb import match

    cols = ("unique_id", "product_id", "brand", "name_norm") + NUTRIENTS
    with _workdir() as workdir:
        con = duckdb.connect(str(Path(workdir) / "groups.duckdb"))
        con.execute(f"set memory_limit = '{match.MEMORY_LIMIT}'")
        con.execute(f"set temp_directory = '{Path(workdir) / 'spill'}'")
        con.register("_stream", match._record_reader())
        con.execute("create table catalogue as select * from _stream")
        cur = con.execute(f"""select {', '.join(cols)} from catalogue
                              where brand is not null and name_norm <> ''
                              order by brand, name_norm""")
        while batch := cur.fetchmany(match.LOAD_BATCH):
            for row in batch:
                yield dict(zip(cols, row, strict=True))


def _forbidden_products() -> dict[int, set[int]]:
    """Product pairs a cannot_link food pair sits between — the constraint at group level."""
    with engine().connect() as conn:
        rows = conn.execute(text("""
            select distinct a.product_id, b.product_id
            from cannot_link c
            join food a on a.id = c.food_a
            join food b on b.id = c.food_b
            where a.product_id <> b.product_id
        """)).all()
    out: dict[int, set[int]] = {}
    for a, b in rows:
        out.setdefault(a, set()).add(b)
        out.setdefault(b, set()).add(a)
    return out


def _decided_sets(conn) -> list[set[int]]:
    """Member sets a HUMAN closed: refused, or undone by hand — a rules group may never again
    hold two of their members (o-rv204#2). Stored ids resolve through merges, so a member
    merged into another product still counts (o-rv204 r2#3). The job's own undo writes
    'reverted', not 'undone', so a set the rule moved on from stays proposable (o-rv204#1)."""
    return [m for _, m in _closed_sets(conn, ("refused", "undone"))]


def _closed_sets(conn, statuses: tuple[str, ...]) -> list[tuple[int, set[int]]]:
    """(group id, resolved member set) for closed rows of the given statuses. Stored ids
    resolve in ONE canonical query — one per set would cost a query per set on every create
    (o-rv204 r3#3)."""
    rows = conn.execute(text("select id, members from product_group "
                             "where status = any(cast(:s as text[]))"), {"s": list(statuses)}).all()
    if not rows:
        return []
    canon = resolve.canonical_map(sorted({p for r in rows for p in r.members}), conn)
    return [(r.id, {canon.get(p, p) for p in r.members}) for r in rows]


def _claimed(conn) -> set[int]:
    """Products inside a live group the rules did not make (llm/admin). They are passed to
    candidate_sets as claimed, so a rules group differing only by a claimed member stays wanted
    — dropping it for a replacement create cannot make would lose it for good (o-rv204#3)."""
    return set(conn.execute(text("""
        select p.id from product p
        join product_group g on g.id = p.group_id
        where g.status = 'accepted' and g.method <> 'rules'""")).scalars())


def sync(*, dry: bool = False, by: str = "match") -> dict:
    """Recompute the 'rules' groups and bring the live set to them: create the new, ungroup the
    gone, leave the unchanged. A set a human refused or undid is forbidden pair by pair — at
    most one of its members per rules group, the rest still group — while a set the job
    itself reverted can come back whole. `dry` counts without writing — the production dry run."""
    with engine().connect() as conn:
        rows = conn.execute(select(product_group.c.id, product_group.c.method,
                                   product_group.c.status, product_group.c.members)).all()
        decided, claimed = _decided_sets(conn), _claimed(conn)
    existing = {tuple(sorted(r.members)): (r.id, r.status)
                for r in rows if r.method == "rules" and r.status != "reverted"}
    # A set a human closed is forbidden pair by pair — at most one of its members per group —
    # so the rest of the block still groups and a live group is not dropped for a set that
    # cannot be made (o-rv204 r2#1).
    forbidden = _forbidden_products()
    for d in decided:
        for x in d:
            forbidden.setdefault(x, set()).update(d - {x})
    drops: list[tuple[int, int]] = []
    wanted = {tuple(m) for m in candidate_sets(_ordered_catalogue(), claimed=set(claimed),
                                             forbidden=forbidden, dropped=drops)}
    keep = {m for m, (_, st) in existing.items() if st == "accepted"} & wanted
    skipped = sorted(m for m in wanted - keep if m in existing)
    new = sorted(wanted - keep - set(skipped))
    stale = sorted(gid for m, (gid, st) in existing.items()
                   if st == "accepted" and m not in wanted)
    # Members a closed set kept out, so the dry run shows what human decisions hold back;
    # skipped_decided is only a pending rules set seen again.
    blocked = sum(1 for q, p in drops if any(q in d and p in d for d in decided))
    stats = {"candidates": len(wanted), "kept": len(keep), "new": len(new) if dry else 0,
             "skipped_decided": len(skipped), "blocked_decided": blocked,
             "dropped": len(stale), "blocked_live": 0}
    if not dry:
        # A member can move between a stale set and a new one: the old group goes first, or the
        # create would refuse a product still inside a live group (o-rv203#1).
        for gid in stale:
            try:
                ungroup(gid, by=by, note="no longer holds", human=False)
            except NotAccepted:
                pass  # decided or undone between the read and the lock: dropped already
        for members in new:
            try:
                create(list(members), "rules", by=by)
                stats["new"] += 1
            except (AlreadyGrouped, CannotLink, ValueError):
                # A merge mid-run can steal a member (AlreadyGrouped), land a cannot_link pair
                # (CannotLink), merge members into one product or into a set a human closed
                # (ValueError): the set is stale and tonight's run proposes it fresh.
                stats["blocked_live"] += 1
    return stats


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


def _decided_overlap(conn, members: list[int]) -> list[int]:
    """Members shared two-or-more with a set a human closed (refused or undone by hand): a
    rules group must not rejoin them (o-rv204#2). Admin/llm creates are a human's own call
    and skip this check."""
    shared: set[int] = set()
    for prev in _decided_sets(conn):
        common = prev & set(members)
        if len(common) >= 2:
            shared |= common
    return sorted(shared)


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
        # merged-away member or a cannot_link pair past a stale read. Named and resolved ids
        # lock in ONE id-ordered statement — a survivor can be a lower id than every named
        # member, and taking it in a second statement inverts the order every writer keeps
        # (o-rv204 r3#2). Members re-resolve under the locks.
        named = sorted(set(member_ids))
        resolved = set(resolve.canonical(named, conn))
        conn.execute(text("select id from product where id = any(cast(:m as bigint[])) "
                          "order by id for update"), {"m": sorted(set(named) | resolved)})
        members = sorted(set(resolve.canonical(named, conn)))
        if len(members) < 2:
            raise ValueError("a group needs at least two products")
        if status == "accepted":
            _require_free(conn, members)
        for gid, decided in _closed_sets(conn, ("refused",)):
            if decided == set(members):
                raise RefusedSet(f"the same member set was refused as group {gid}")
        if method == "rules":
            overlap = _decided_overlap(conn, members)
            if overlap:
                raise RefusedSet(f"members {overlap} belong to a set a human closed")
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
        row = conn.execute(text("select status, method, members from product_group where id = :g"),
                           {"g": group_id}).first()
        if row is None:
            raise LookupError(f"product_group {group_id} not found")
        # Member products lock in id order BEFORE the group row — every writer's order — or a
        # decide holding the group row and waiting on a product deadlocks a match that holds
        # that product and touches the group (o-rv204#4). Named and resolved ids lock in ONE
        # statement: a merge survivor can be a lower id than every named member, and taking it
        # after the group lock is the same inversion (o-rv204 r2#4). Members are re-resolved
        # under the lock, since they cannot merge while their locks are held.
        resolved = set(resolve.canonical(list(row.members), conn))
        conn.execute(text("select id from product where id = any(cast(:m as bigint[])) "
                          "order by id for update"), {"m": sorted(set(row.members) | resolved)})
        row = conn.execute(text("select status, method, members from product_group where id = :g for update"),
                           {"g": group_id}).first()
        if row.status != "pending":
            raise NotPending(f"product_group {group_id} is {row.status}, not pending")
        if verdict == "accepted":
            conn.execute(text("select id from product where id = any(cast(:m as bigint[])) "
                              "order by id for update"), {"m": list(row.members)})
            members = sorted(set(resolve.canonical(list(row.members), conn)))
            if len(members) < 2:
                raise ValueError("fewer than two products remain after resolving merges")
            _require_free(conn, members)
            if row.method == "rules":
                overlap = _decided_overlap(conn, members)
                if overlap:
                    raise RefusedSet(f"members {overlap} belong to a set a human closed")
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


def ungroup(group_id: int, by: str, note: str | None = None, *, human: bool = True) -> dict:
    """Take a live group apart as a whole: every member's `group_id` clears and the members
    keep their own products. `human=False` is the job's own undo (`sync`, `match.run`) — the
    row stays as 'reverted' and does not block the set the way a human's 'undone' does."""
    with engine().begin() as conn:
        row = conn.execute(text("select status, members from product_group where id = :g"),
                           {"g": group_id}).first()
        if row is None:
            raise LookupError(f"product_group {group_id} not found")
        # Products lock before the group row, in id order like every writer (o-rv204#4);
        # status and members are re-read under the group-row lock.
        conn.execute(text("select id from product where id = any(cast(:m as bigint[])) "
                          "order by id for update"), {"m": list(row.members)})
        row = conn.execute(text("select status, members from product_group where id = :g for update"),
                           {"g": group_id}).first()
        if row.status != "accepted":
            raise NotAccepted(f"product_group {group_id} is {row.status}, not accepted")
        members = sorted(row.members)
        _undo(conn, group_id, members, by, note, human=human)
    return {"group_id": group_id, "status": "undone" if human else "reverted", "members": members}


def _undo(conn, group_id: int, members: list[int], by: str | None, note: str | None,
          *, human: bool = True) -> None:
    """The undo half of `ungroup`, on a caller's transaction: clears membership, logs it and
    marks the row undone — 'reverted' when the job itself caused it (`match.run` passes
    human=False), so the set can be proposed again. Callers hold the member product locks."""
    _apply(conn, group_id, members, "ungroup", by, note)
    conn.execute(update(product_group).where(product_group.c.id == group_id)
                 .values(status="undone" if human else "reverted",
                         decided_by=by, decided_at=func.now(),
                         note=note if note is not None else product_group.c.note))
