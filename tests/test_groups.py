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

