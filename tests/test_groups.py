"""Product groups: create, decide, ungroup; cannot_link wins. Database suite."""

import pytest
from sqlalchemy import text

from fooddb.db import engine
from tests.test_db import clean, pytestmark, rec  # noqa: F401


def make(*record_ids: str) -> list[int]:
    """Ingest one record per product; returns the product ids in the order given."""
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id=f"off:{i}", name=f"product {i}") for i in record_ids])
    with engine().connect() as conn:
        rows = dict(conn.execute(text("select id, product_id from food")).all())
    return [rows[f"off:{i}"] for i in record_ids]


def real_merge(loser_rec: str, survivor_rec: str) -> tuple[int, int]:
    """The way match merges: records move, the losing product points at the survivor, and
    merge_log remembers which records came from where (split reads it back as the "home")."""
    from fooddb.db import merge_log

    with engine().begin() as conn:
        lp = conn.execute(text("select product_id from food where id = :r"), {"r": loser_rec}).scalar()
        sp = conn.execute(text("select product_id from food where id = :r"), {"r": survivor_rec}).scalar()
        moved = conn.execute(text("update food set product_id = :s where product_id = :o returning id"),
                             {"s": sp, "o": lp}).scalars().all()
        conn.execute(text("update product set merged_into = :s where id = :o"), {"s": sp, "o": lp})
        conn.execute(merge_log.insert().values(kind="merge", from_product=lp, into_product=sp,
                                               food_ids=sorted(moved), by="t"))
    return lp, sp


def forbid(a: str, b: str) -> None:
    with engine().begin() as conn:
        conn.execute(text("insert into cannot_link (food_a, food_b, by) values (:a, :b, 't')"),
                     {"a": a, "b": b})


def group_rows(sql: str = "select * from product_group order by id") -> list[dict]:
    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text(sql)).mappings()]


def group_ids() -> dict[int, int | None]:
    with engine().connect() as conn:
        return dict(conn.execute(text("select id, group_id from product order by id")).all())


def log(sql: str = "select * from merge_log order by id") -> list[dict]:
    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text(sql)).mappings()]


def test_create_applies_membership_and_logs_each_member():
    from fooddb import groups

    pa, pb, pc = make("a", "b", "c")
    gid = groups.create([pc, pa, pb], "rules", by="match")
    [g] = group_rows()
    assert (g["status"], g["members"], g["method"]) == ("accepted", [pa, pb, pc], "rules")
    assert group_ids() == {pa: gid, pb: gid, pc: gid}
    rows = log()
    assert len(rows) == 3 and {r["kind"] for r in rows} == {"group"}
    assert {r["from_product"] for r in rows} == {pa, pb, pc}
    assert {r["into_product"] for r in rows} == {pa}  # the lowest member id represents
    assert rows[0]["food_ids"] == ["off:a"]


def test_create_needs_two_products():
    from fooddb import groups

    (pa,) = make("a")
    with pytest.raises(ValueError):
        groups.create([pa], "rules")


def test_cannot_link_pair_between_members_refuses_the_group():
    from fooddb import groups

    pa, pb = make("a", "b")
    forbid("off:a", "off:b")
    with pytest.raises(groups.CannotLink):
        groups.create([pa, pb], "rules")
    assert group_rows() == [] and group_ids() == {pa: None, pb: None}


def test_cannot_link_to_an_outsider_does_not_block():
    from fooddb import groups

    pa, pb, pc = make("a", "b", "c")
    forbid("off:a", "off:c")  # c is not a member: the pair never sits inside the group
    gid = groups.create([pa, pb], "rules")
    assert group_ids()[pa] == gid


def test_pending_group_applies_nothing_until_decided():
    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "llm", status="pending")
    assert group_rows()[0]["status"] == "pending" and group_ids() == {pa: None, pb: None}
    assert log() == []


def test_decide_rechecks_cannot_link_at_accept_time():
    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "llm", status="pending")
    forbid("off:a", "off:b")  # a split lands after the proposal
    with pytest.raises(groups.CannotLink):
        groups.decide(gid, "accepted", by="admin")
    assert group_ids() == {pa: None, pb: None}


def test_decide_accepted_applies_membership_later():
    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "llm", status="pending")
    out = groups.decide(gid, "accepted", by="admin", note="ok")
    assert out["status"] == "accepted" and group_ids() == {pa: gid, pb: gid}
    g = group_rows()[0]
    assert (g["status"], g["decided_by"]) == ("accepted", "admin") and g["decided_at"]
    assert {r["kind"] for r in log()} == {"group"}
    with pytest.raises(groups.NotPending):
        groups.decide(gid, "accepted", by="admin")


def test_decide_refused_leaves_products_alone_and_blocks_retry():
    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "llm", status="pending")
    out = groups.decide(gid, "refused", by="admin")
    assert out["status"] == "refused" and group_ids() == {pa: None, pb: None}
    assert log() == []  # a refusal moves nothing
    with pytest.raises(groups.NotPending):
        groups.decide(gid, "accepted", by="admin")


def test_ungroup_clears_membership_as_a_whole():
    from fooddb import groups

    pa, pb, pc = make("a", "b", "c")
    gid = groups.create([pa, pb, pc], "rules")
    out = groups.ungroup(gid, by="admin", note="not the same food")
    assert out["status"] == "undone" and out["members"] == [pa, pb, pc]
    assert group_ids() == {pa: None, pb: None, pc: None}
    kinds = [r["kind"] for r in log()]
    assert kinds == ["group"] * 3 + ["ungroup"] * 3
    g = group_rows()[0]
    assert (g["status"], g["decided_by"], g["note"]) == ("undone", "admin", "not the same food")
    with pytest.raises(groups.NotAccepted):
        groups.ungroup(gid, by="admin")


def test_ungroup_missing_group():
    from fooddb import groups

    with pytest.raises(LookupError):
        groups.ungroup(999, by="admin")



def test_a_member_of_a_live_group_is_refused_and_ungroup_clears_only_its_own():
    """o-rv203#1: a group never takes a member out of another live group, and undoing a group
    clears only products that still carry it."""
    from fooddb import groups

    pa, pb, pc, pd = make("a", "b", "c", "d")
    g1 = groups.create([pa, pb], "rules")
    with pytest.raises(groups.AlreadyGrouped):
        groups.create([pa, pb, pc], "rules")
    assert group_ids() == {pa: g1, pb: g1, pc: None, pd: None}
    # whatever moved a member meanwhile is not ungrouped with this group
    g2 = groups.create([pc, pd], "rules")
    with engine().begin() as conn:
        conn.execute(text("update product set group_id = :g where id = :p"), {"g": g2, "p": pa})
    groups.ungroup(g1, by="admin")
    assert group_ids() == {pa: g2, pb: None, pc: g2, pd: g2}
    assert [r["from_product"] for r in log() if r["kind"] == "ungroup"] == [pb]


def test_a_split_takes_the_restored_product_out_of_its_group():
    """o-rv203#2: splitting a member back out leaves no cannot-link pair inside a live group —
    the group is undone as a whole."""
    from fooddb import groups, review

    pa, pb, pc = make("a", "b", "c")
    gid = groups.create([pa, pb, pc], "rules")
    real_merge("off:b", "off:a")  # b's product merges into a's; group_id on the dead product stays
    out = review.split(pa, ["off:b"], by="admin")
    assert out["restored"] is True and out["split_into"] == pb
    assert group_rows("select status from product_group") == [{"status": "undone"}]
    assert group_ids() == {pa: None, pb: None, pc: None}
    assert [r["kind"] for r in log()].count("ungroup") == 3


def test_create_resolves_merged_away_members():
    """o-rv203#3: a merged-away id stands for the product it merged into."""
    from fooddb import groups
    from tests.test_db import merge

    pa, pb, pc = make("a", "b", "c")
    merge("off:a", "off:b")
    with pytest.raises(ValueError, match="at least two"):
        groups.create([pa, pb], "rules")  # both resolve to a
    gid = groups.create([pa, pb, pc], "rules")
    assert group_rows("select members from product_group") == [{"members": [pa, pc]}]
    assert group_ids() == {pa: gid, pb: None, pc: gid}


def test_a_refused_member_set_cannot_be_created_again():
    """o-rv203#4: 'refused' blocks re-proposal — in create too, not only in sync."""
    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "rules", status="pending")
    groups.decide(gid, "refused", by="admin")
    with pytest.raises(groups.RefusedSet):
        groups.create([pa, pb], "rules")
    with pytest.raises(groups.RefusedSet):
        groups.create([pb, pa], "llm", status="pending")
    groups.create([pa, pb, *make("c")], "rules")  # a different set is a different proposal


def test_a_merge_undoes_a_group_spanning_a_cannot_link_pair(monkeypatch):
    """o-rv203 r2#1: a merge carrying a cannot_link record into a member undoes the live group."""
    from fooddb import groups, match

    pa, pb, px = make("a", "b", "x")
    groups.create([pa, pb], "rules")
    forbid("off:b", "off:x")
    monkeypatch.setattr(match, "_record_reader", lambda: None)
    monkeypatch.setattr(match, "links", lambda records, threshold: [("off:x", "off:a", 0.99)])
    assert match.run() == 1
    # x's records moved into a's product: the group now spans the (b, x) pair a reviewer split
    assert group_rows("select status from product_group") == [{"status": "undone"}]
    assert group_ids() == {pa: None, pb: None, px: None}
    assert [r["kind"] for r in log()].count("ungroup") == 2


def test_create_locks_member_products_against_a_second_create():
    """o-rv203 r2#2: _require_free locks every member row — a free product cannot be stolen by
    a create that started before another assigned it."""
    import threading

    from fooddb import groups

    pa, pb, pc, pd = make("a", "b", "c", "d")
    g2 = groups.create([pc, pd], "rules")
    other = engine().connect()
    tx = other.begin()
    other.execute(text("select id from product where id = :p for update"), {"p": pb})
    other.execute(text("update product set group_id = :g where id = :p"), {"g": g2, "p": pb})
    out: list = []

    def attempt():
        try:
            out.append(groups.create([pa, pb], "rules"))
        except Exception as e:
            out.append(e)

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    t.join(timeout=3)
    assert not out  # waits on the row lock, even though pb looked free when the call began
    tx.commit()
    t.join(timeout=10)
    other.close()
    assert isinstance(out[0], groups.AlreadyGrouped)


def test_decide_during_a_merge_sees_the_merged_member(monkeypatch):
    """o-rv203 r3: an accept racing match.run waits on the member lock, then resolves b→a —
    the pair it checked must be the pair it groups."""
    import threading

    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "rules", status="pending")
    other = engine().connect()
    tx = other.begin()
    # the same writes match.run makes, mid-transaction: b's product row stays locked
    other.execute(text("update food set product_id = :a where product_id = :b"), {"a": pa, "b": pb})
    other.execute(text("update product set merged_into = :a where id = :b"), {"a": pa, "b": pb})
    out: list = []

    def attempt():
        try:
            out.append(groups.decide(gid, "accepted", by="admin"))
        except Exception as e:
            out.append(e)

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    t.join(timeout=3)
    assert not out  # waits on the member lock instead of checking stale rows
    tx.commit()
    t.join(timeout=10)
    other.close()
    assert isinstance(out[0], ValueError) and "two products" in str(out[0])
    assert group_rows("select status from product_group") == [{"status": "pending"}]
    assert group_ids() == {pa: None, pb: None}
