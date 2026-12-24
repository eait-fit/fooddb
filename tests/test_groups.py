"""Product groups: create, decide, ungroup; cannot_link wins. Database suite."""

from pathlib import Path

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


def _cat(*pairs: tuple[str, int]) -> list[dict]:
    """Prepared catalogue rows (match._prepare's output shape) in one brand+name block,
    all pairwise within the nutrient rule."""
    return [{"unique_id": f"off:{x}", "product_id": p, "brand": "acme", "name_norm": "hummus",
             "kcal": 200.0, "protein": 5.0, "fat": 10.0, "carbs": 20.0, "sodium": 500.0}
            for x, p in pairs]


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


def row(uid: str, pid: int, brand: str = "acme", name: str = "hummus classic", **nutr) -> dict:
    """A prepared catalogue row as _ordered_catalogue yields it (match._prepare's output)."""
    base = dict(kcal=200.0, protein=5.0, fat=10.0, carbs=20.0, sodium=0.5)
    base.update(nutr)
    return {"unique_id": uid, "product_id": pid, "brand": brand, "name_norm": name, **base}


def test_candidate_sets_groups_a_pair_within_three_percent():
    from fooddb import groups

    rs = [row("off:1", 1), row("off:2", 2, fat=10.2), row("off:3", 3, brand="other")]
    assert groups.candidate_sets(iter(rs)) == [[1, 2]]


def test_candidate_sets_needs_kcal_on_both():
    from fooddb import groups

    rs = [row("off:1", 1), row("off:2", 2, kcal=None)]
    assert groups.candidate_sets(iter(rs)) == []


def test_candidate_sets_needs_three_nutrients_known_on_both():
    from fooddb import groups

    a = row("off:1", 1, fat=None, carbs=None)
    b = row("off:2", 2, fat=None, carbs=None)
    assert groups.candidate_sets(iter([a, b])) == [[1, 2]]  # kcal+protein+sodium: exactly 3
    c = row("off:3", 3, fat=None, carbs=None, sodium=None)
    d = row("off:4", 4, fat=None, carbs=None, sodium=None)
    assert groups.candidate_sets(iter([c, d])) == []  # only kcal+protein: 2


def test_candidate_sets_needs_all_five_for_a_weak_name():
    from fooddb import groups

    a = row("off:1", 1, name="knorr", sodium=None)
    b = row("off:2", 2, name="knorr", sodium=None)  # 4 known: a weak name is not enough
    assert groups.candidate_sets(iter([a, b])) == []
    a["sodium"] = b["sodium"] = 0.5
    assert groups.candidate_sets(iter([a, b])) == [[1, 2]]
    c = row("off:3", 3, name="soda", sodium=None)  # a single generic word is weak too
    d = row("off:4", 4, name="soda", sodium=None)
    assert groups.candidate_sets(iter([c, d])) == []


def test_candidate_sets_is_a_clique_never_a_chain():
    from fooddb import groups

    # A~B and B~C pairwise, but A!~C on fat: C must not ride the chain.
    a = row("off:1", 1, fat=10.0)
    b = row("off:2", 2, fat=10.29)   # within 3% of A and of C
    c = row("off:3", 3, fat=10.6)    # within 3% of B, not of A (10.0*1.03+1=11.3 < 10.6? no: |10-10.6|=0.6 <= 1.0!)
    # use a spread that outruns the +1 slack: fat 10 vs 11.2 fails 3%+1? |10-11.2|=1.2 > 1.3? no.
    a["fat"], b["fat"], c["fat"] = 100.0, 102.9, 106.0  # |100-106|=6 > 0.03*106+1=4.18; |102.9-106|=3.1 <= 4.18
    assert groups.candidate_sets(iter([a, b, c])) == [[1, 2]]


def test_candidate_sets_separates_a_forbidden_pair():
    from fooddb import groups

    rs = [row("off:1", 1), row("off:2", 2), row("off:3", 3)]
    # 2 and 3 cannot_link: 3 (the higher) drops out, 1+2 still group
    assert groups.candidate_sets(iter(rs), forbidden={2: {3}, 3: {2}}) == [[1, 2]]
    assert groups.candidate_sets(iter(rs), forbidden={1: {2, 3}, 2: {1}, 3: {1}}) == []


def test_candidate_sets_claims_a_product_once():
    from fooddb import groups

    a, b = row("off:1", 1), row("off:2", 2)
    c, d = row("off:3", 2), row("off:4", 3)  # second block claims product 2 again — refused
    first = groups.candidate_sets(iter([a, b]))
    claimed = {p for s in first for p in s}
    assert groups.candidate_sets(iter([c, d]), claimed=claimed) == []
    assert groups.candidate_sets(iter([d, row("off:5", 4)]), claimed=claimed) == [[3, 4]]


def test_candidate_sets_two_records_of_one_product_are_not_a_group():
    from fooddb import groups

    rs = [row("off:1", 1), row("off:2", 1), row("off:3", 2)]
    assert groups.candidate_sets(iter(rs)) == [[1, 2]]


def test_sync_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("FOODDB__BACKEND__DUMP_DIR", str(tmp_path))
    from fooddb import groups, ingest

    vals = {"ENERC_KCAL": 200.0, "PROCNT": 5.0, "FAT": 10.0, "CHOCDF": 20.0, "NA": 500.0}
    ingest.run("t", "r1", [
        rec(id="off:1", name="Hummus classic", brand="ACME Foods", values=vals),
        rec(id="off:2", name="ACME Foods Hummus Classic", brand="acme foods", values=dict(vals, FAT=10.1)),
        rec(id="off:3", name="Hummus classic", brand="acme foods", values=dict(vals, FAT=18.0)),
        rec(id="off:4", name="Hummus", values=vals),  # unbranded: stays out
    ])
    stats = groups.sync()
    [g] = group_rows()
    assert stats == {"candidates": 1, "kept": 0, "new": 1, "skipped_decided": 0, "blocked_decided": 0,
                     "dropped": 0, "blocked_live": 0}
    assert g["status"] == "accepted" and len(g["members"]) == 2
    # idempotent: the same run finds the same set already live
    assert groups.sync() == {"candidates": 1, "kept": 1, "new": 0, "skipped_decided": 0,
                             "blocked_decided": 0, "dropped": 0, "blocked_live": 0}
    # dry counts without writing: a human's undo still blocks the set (o-rv204#7)
    groups.ungroup(g["id"], by="admin")
    before = (group_rows(), group_ids(), log())
    dry = groups.sync(dry=True)
    assert dry["candidates"] == 0 and dry["new"] == 0  # the undone pair is forbidden
    assert (group_rows(), group_ids(), log()) == before
    stats = groups.sync()
    assert stats["skipped_decided"] == 0 and stats["new"] == 0
    assert group_rows("select * from product_group where status='accepted'") == []


def test_search_folds_a_group_to_one_entry_but_barcode_stays_exact():
    from fooddb import groups, ingest, search

    vals = {"ENERC_KCAL": 200.0, "PROCNT": 5.0, "FAT": 10.0, "CHOCDF": 20.0, "NA": 500.0}
    ingest.run("t", "r1", [
        rec(id="off:g1", name="Hummus classic", brand="ACME", gtin14="00012345678905", values=vals),
        rec(id="off:g2", name="ACME Hummus Classic", brand="acme", values=vals),
        rec(id="off:g3", name="Hummus natural", brand="acme", values=vals),
    ])
    with engine().connect() as conn:
        pids = dict(conn.execute(text("select id, product_id from food")).all())
    before = search.by_name("hummus")
    assert len(before) == 3
    groups.create([pids["off:g1"], pids["off:g2"]], "rules", by="t")
    after = search.by_name("hummus")
    assert len(after) == 2
    folded = next(i for i in after if set(i["records"]) & {"off:g1", "off:g2"})
    other = next(i for i in after if i is not folded)
    assert other["records"] == ["off:g3"]
    # the member's own barcode still lands on its own product
    found = search.by_barcode("00012345678905")
    assert len(found) == 1 and found[0]["records"] == ["off:g1"]


def test_the_nightly_schedule_rechecks_groups(monkeypatch):
    """#202: the worker keeps groups right when nutrients change between matches — but only
    after the switch: off by default, a deploy alone writes nothing."""
    monkeypatch.setenv("FOODDB__BACKEND__GROUPS", "true")
    from pq import Priority

    from fooddb import jobs
    from tests.test_db import OneOffQueue

    class Recording(OneOffQueue):
        def schedule(self, fn, **kwargs):
            self.scheduled = getattr(self, "scheduled", {}) | {fn.__name__: kwargs}

    q = Recording()
    monkeypatch.setattr(jobs, "queue", lambda: q)
    jobs.schedule()
    assert q.scheduled["group_products"] == {"cron": "0 2 * * *", "priority": Priority.BATCH}
    monkeypatch.delenv("FOODDB__BACKEND__GROUPS")
    q2 = Recording()
    monkeypatch.setattr(jobs, "queue", lambda: q2)
    jobs.schedule()
    assert "group_products" not in q2.scheduled



def test_match_queues_no_group_write_while_the_switch_is_off(monkeypatch):
    """#202: the first write rides on match_products — off by default, queued once the switch is on."""
    from fooddb import jobs, match
    from tests.test_db import OneOffQueue

    q = OneOffQueue()
    monkeypatch.setattr(jobs, "queue", lambda: q)
    monkeypatch.setattr(match, "run", lambda: 0)
    jobs.match_products()
    assert q.tasks == {}
    monkeypatch.setenv("FOODDB__BACKEND__GROUPS", "true")
    jobs.match_products()
    assert "group-products" in q.tasks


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
    the group is reverted as a whole (o-rv204 r2#2: the job's undo, not a human's)."""
    from fooddb import groups, review

    pa, pb, pc = make("a", "b", "c")
    gid = groups.create([pa, pb, pc], "rules")
    real_merge("off:b", "off:a")  # b's product merges into a's; group_id on the dead product stays
    out = review.split(pa, ["off:b"], by="admin")
    assert out["restored"] is True and out["split_into"] == pb
    assert group_rows("select status from product_group") == [{"status": "reverted"}]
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
    with pytest.raises(groups.RefusedSet):
        groups.create([pa, pb, *make("c")], "rules")  # o-rv204#2: two refused members stay apart
    groups.create([pb, *make("d")], "rules")  # sharing only one member is a different proposal


def _product_ids(*record_ids: str) -> dict[str, int]:
    with engine().connect() as conn:
        return dict(conn.execute(text("select id, product_id from food")).all())


def test_sync_ungroups_a_stale_set_before_it_creates(monkeypatch):
    """o-rv203#1: a member moving into a bigger set is freed by the ungroup first — create
    refuses a product inside a live group."""
    from fooddb import groups, ingest

    ingest.run("t", "r1", [rec(id=f"off:{i}", name=f"p{i}") for i in ("a", "b", "c")])
    pids = _product_ids("off:a", "off:b", "off:c")
    groups.create([pids["off:a"], pids["off:b"]], "rules")
    wanted = [[pids["off:a"], pids["off:b"], pids["off:c"]]]
    monkeypatch.setattr(groups, "candidate_sets", lambda *a, **k: wanted)
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter([]))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["new"] == 1 and stats["dropped"] == 1 and stats["blocked_live"] == 0
    [g] = group_rows("select members from product_group where status = 'accepted'")
    assert g["members"] == [pids["off:a"], pids["off:b"], pids["off:c"]]


def test_sync_skips_a_set_an_llm_or_admin_group_owns(monkeypatch):
    """A human-made group outranks the rules: its members are not stolen, the set is skipped."""
    from fooddb import groups, ingest

    ingest.run("t", "r1", [rec(id=f"off:{i}", name=f"p{i}") for i in ("a", "b", "c")])
    pids = _product_ids("off:a", "off:b", "off:c")
    live = groups.create([pids["off:a"], pids["off:b"]], "llm")
    monkeypatch.setattr(groups, "candidate_sets", lambda *a, **k: [[pids["off:a"], pids["off:b"], pids["off:c"]]])
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter([]))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["blocked_live"] == 1 and stats["new"] == 0
    assert group_ids()[pids["off:a"]] == live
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
    assert group_rows("select status from product_group") == [{"status": "reverted"}]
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


def test_sync_survives_a_merge_that_empties_a_candidate(monkeypatch):
    """o-rv203 r4 note: a merge mid-run leaves a stale candidate — skip it, do not die."""
    from fooddb import groups, ingest

    ingest.run("t", "r1", [rec(id=f"off:{i}", name=f"p{i}") for i in ("a", "b")])
    pids = _product_ids("off:a", "off:b")
    # the candidate said {a, b}; b merged into a between the read and the write
    monkeypatch.setattr(groups, "candidate_sets", lambda *a, **k: [[pids["off:a"], pids["off:b"]]])
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter([]))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    real_merge("off:b", "off:a")
    stats = groups.sync()
    assert stats["blocked_live"] == 1 and stats["new"] == 0
    assert group_rows("select status from product_group") == []


def test_a_set_the_job_reverted_can_be_proposed_again(monkeypatch):
    """o-rv204#1: 'reverted' — the job's own undo — decides nothing; when the rule wants the
    set again it is created again. Only a human's 'undone' blocks."""
    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "rules", by="match")
    groups.ungroup(gid, by="match", note="no longer holds", human=False)
    assert group_rows("select status from product_group") == [{"status": "reverted"}]
    monkeypatch.setattr(groups, "candidate_sets", lambda *a, **k: [[pa, pb]])
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter([]))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["new"] == 1 and stats["skipped_decided"] == 0
    [g] = group_rows("select id from product_group where status = 'accepted'")
    assert group_ids() == {pa: g["id"], pb: g["id"]}


def test_a_human_undone_set_keeps_two_of_its_members_apart():
    """o-rv204#2: a human undo or refusal forbids every pair of the closed set at write
    time too — exact set or superset — but one shared member is a different proposal."""
    from fooddb import groups

    pa, pb, pc = make("a", "b", "c")
    gid = groups.create([pa, pb], "rules")
    groups.ungroup(gid, by="kirill")
    with pytest.raises(groups.RefusedSet):
        groups.create([pa, pb], "rules")
    with pytest.raises(groups.RefusedSet):
        groups.create([pa, pb, pc], "rules")
    groups.create([pa, pc], "rules")  # one shared member is a different proposal


def test_a_claimed_member_leaves_the_smaller_rules_group_alone(monkeypatch):
    """o-rv204#3: c sits in a live llm group, so {a,b,c} cannot be made — {a,b} stays
    wanted and is NOT dropped for the impossible replacement."""
    from fooddb import groups

    pa, pb, pc, pd = make("a", "b", "c", "d")
    rules_gid = groups.create([pa, pb], "rules")
    llm_gid = groups.create([pc, pd], "llm")
    cat = [{"unique_id": f"off:{x}", "product_id": p, "brand": "acme", "name_norm": "hummus",
            "kcal": 200.0, "protein": 5.0, "fat": 10.0, "carbs": 20.0, "sodium": 500.0}
           for x, p in (("a", pa), ("b", pb), ("c", pc))]
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter(cat))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["kept"] == 1 and stats["dropped"] == 0 and stats["new"] == 0
    assert group_ids() == {pa: rules_gid, pb: rules_gid, pc: llm_gid, pd: llm_gid}


def test_sync_counts_a_group_undone_under_it(monkeypatch):
    """o-rv204#4: a group a human undoes between sync's read and its own ungroup call is
    counted as dropped, not raised out of the run."""
    from fooddb import groups

    pa, pb = make("a", "b")
    gid = groups.create([pa, pb], "rules")
    monkeypatch.setattr(groups, "candidate_sets", lambda *a, **k: [])
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter([]))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    real_ungroup = groups.ungroup

    def racing(g, **kw):
        real_ungroup(g, by="kirill")
        return real_ungroup(g, **kw)

    monkeypatch.setattr(groups, "ungroup", racing)
    stats = groups.sync()
    assert stats["dropped"] == 1
    assert group_rows("select status from product_group") == [{"status": "undone"}]


def test_the_groups_workdir_leaves_a_live_match_dir_alone(tmp_path, monkeypatch):
    """o-rv204#5: `run groups --dry` beside the match worker sweeps only its own prefix."""
    monkeypatch.setenv("FOODDB__BACKEND__DUMP_DIR", str(tmp_path))
    from fooddb import groups

    live = tmp_path / "match-work" / "fooddb-match-abc123"
    live.mkdir(parents=True)
    stale = tmp_path / "match-work" / "fooddb-groups-old"
    stale.mkdir(parents=True)
    with groups._workdir() as workdir:
        assert live.is_dir() and not stale.exists()
        assert Path(workdir).name.startswith("fooddb-groups-")


def test_the_group_products_task_rechecks_the_switch_at_run_time(monkeypatch):
    """o-rv204#7: a task queued while the switch was on writes nothing once it is off."""
    from fooddb import groups, jobs

    calls = []
    monkeypatch.setattr(groups, "sync", lambda **kw: calls.append(kw))
    jobs.group_products()
    assert calls == []
    monkeypatch.setenv("FOODDB__BACKEND__GROUPS", "true")
    jobs.group_products()
    assert calls == [{"dry": False}]


def test_a_closed_pair_leaves_the_rest_of_the_block_grouped(monkeypatch):
    """o-rv204 r2#1: one refused pair forbids only that pair — the rest of the block still
    groups and the live group is replaced by the bigger set that CAN be made."""
    from fooddb import groups

    pa, pb, pc, pd = make("a", "b", "c", "d")
    groups.create([pa, pb], "rules")
    pend = groups.create([pc, pd], "llm", status="pending")
    groups.decide(pend, "refused", by="kirill")
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter(_cat(("a", pa), ("b", pb), ("c", pc), ("d", pd))))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["new"] == 1 and stats["dropped"] == 1 and stats["skipped_decided"] == 0
    [g] = group_rows("select members from product_group where status = 'accepted'")
    assert g["members"] == [pa, pb, pc]  # d drops as the higher id of the refused pair


def test_a_split_reverts_the_group_and_the_rest_may_group_again(monkeypatch):
    """o-rv204 r2#2: a split's undo is 'reverted', not a human's 'undone' — the cannot_link
    rows keep the split records apart; the other members may group again."""
    from fooddb import groups, review

    pa, pb, pc = make("a", "b", "c")
    groups.create([pa, pb, pc], "rules")
    real_merge("off:c", "off:a")
    review.split(pa, ["off:c"], by="kirill")
    assert group_rows("select status from product_group") == [{"status": "reverted"}]
    monkeypatch.setattr(groups, "candidate_sets", lambda *a, **k: [[pa, pb]])
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter([]))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["new"] == 1


def test_a_human_undone_set_still_blocks_after_a_member_merges(monkeypatch):
    """o-rv204 r2#3: closed members resolve through merges — {a,b} undone by hand keeps
    {x,a} out after b merged into x."""
    from fooddb import groups

    pa, pb, px = make("a", "b", "x")
    gid = groups.create([pa, pb], "rules")
    groups.ungroup(gid, by="kirill")
    real_merge("off:b", "off:x")
    with pytest.raises(groups.RefusedSet):
        groups.create([px, pa], "rules")
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter(_cat(("x", px), ("a", pa))))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["candidates"] == 0 and stats["new"] == 0


def test_a_split_locks_every_group_member_before_it_writes():
    """o-rv204 r2#4: split locks all members of the group it may undo, in id order and
    before its first write — a lower member id cannot be grabbed past it."""
    import threading

    from fooddb import groups, review

    pa, pb, pc = make("a", "b", "c")
    groups.create([pa, pb, pc], "rules")
    real_merge("off:c", "off:a")  # so the split restores c's product and undoes the group
    other = engine().connect()
    tx = other.begin()
    other.execute(text("select id from product where id = :p for update"), {"p": pa})
    out: list = []

    def attempt():
        try:
            out.append(review.split(pa, ["off:c"], by="kirill"))
        except Exception as e:
            out.append(e)

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    t.join(timeout=3)
    assert not out
    assert group_rows("select status from product_group")[0]["status"] == "accepted"
    tx.commit()
    t.join(timeout=10)
    other.close()
    assert out[0]["restored"] is True
    assert group_rows("select status from product_group")[0]["status"] == "reverted"


def test_match_run_locks_group_members_before_it_writes(monkeypatch):
    """o-rv204 r2#4: match.run locks members of the groups its undo can touch, in id order,
    before its first merge write."""
    import threading

    from fooddb import groups, match

    pa, pb, px = make("a", "b", "x")
    groups.create([pa, pb], "rules")
    forbid("off:b", "off:x")
    monkeypatch.setattr(match, "_record_reader", lambda: None)
    monkeypatch.setattr(match, "links", lambda records, threshold: [("off:x", "off:a", 0.99)])
    other = engine().connect()
    tx = other.begin()
    other.execute(text("select id from product where id = :p for update"), {"p": pb})
    out: list = []

    def attempt():
        try:
            out.append(match.run())
        except Exception as e:
            out.append(e)

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    t.join(timeout=3)
    assert not out  # waits on pb's member lock before the first write
    tx.commit()
    t.join(timeout=10)
    other.close()
    assert out == [1]
    assert group_rows("select status from product_group") == [{"status": "reverted"}]


def test_closed_pairs_sharing_a_member_do_not_chain_drops(monkeypatch):
    """o-rv204 r3#1: {a,b} and {b,c} refused — b drops for a, but c stays: only KEPT ids
    forbid. The live {a,c} group survives."""
    from fooddb import groups

    pa, pb, pc = make("a", "b", "c")
    keep_gid = groups.create([pa, pc], "rules")
    for pair in ([pa, pb], [pb, pc]):
        pend = groups.create(pair, "llm", status="pending")
        groups.decide(pend, "refused", by="kirill")
    monkeypatch.setattr(groups, "_ordered_catalogue", lambda: iter(_cat(("a", pa), ("b", pb), ("c", pc))))
    monkeypatch.setattr(groups, "_forbidden_products", lambda: {})
    stats = groups.sync()
    assert stats["kept"] == 1 and stats["dropped"] == 0 and stats["new"] == 0
    assert stats["blocked_decided"] == 1  # only b is held back
    assert group_ids() == {pa: keep_gid, pb: None, pc: keep_gid}


def test_create_locks_resolved_survivors_with_the_named_members():
    """o-rv204 r3#2: create locks named and resolved ids in one id-ordered statement —
    a survivor with a lower id than every named member is taken before the first write."""
    import threading

    from fooddb import groups

    pa, pb, pc = make("a", "b", "c")
    real_merge("off:b", "off:a")  # named b resolves to the lower survivor pa
    other = engine().connect()
    tx = other.begin()
    other.execute(text("select id from product where id = :p for update"), {"p": pa})
    out: list = []

    def attempt():
        try:
            out.append(groups.create([pb, pc], "rules"))
        except Exception as e:
            out.append(e)

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    t.join(timeout=3)
    assert not out
    tx.commit()
    t.join(timeout=10)
    other.close()
    [g] = group_rows("select members from product_group")
    assert g["members"] == [pa, pc]


def test_search_ties_keep_id_order_without_groups():
    """o-rv205 #205: the fold must not move ties — with nothing grouped, ascending product id."""
    from fooddb import ingest, search

    ingest.run("t", "r1", [rec(id=f"off:t{i:02}", name="Hummus tie", brand=f"B{i}")
                           for i in range(12)])
    for limit in (5, 20):
        got = [e["records"][0] for e in search.by_name("hummus tie", limit=limit)]
        assert got == sorted(got)
        assert len(got) == min(limit, 12)


def test_search_group_entry_does_not_depend_on_limit():
    """Tied members fold to the lowest product id, the same at every page size."""
    from fooddb import groups, ingest, search

    ingest.run("t", "r1", [rec(id=f"off:g{i:02}", name="Hummus entry", brand="ACME")
                           for i in range(4)]
                        + [rec(id="off:u0", name="Hummus entry", brand="BETA")])
    with engine().connect() as conn:
        pids = dict(conn.execute(text("select id, product_id from food")).all())
    groups.create([pids[f"off:g{i:02}"] for i in range(4)], "rules", by="t")
    for limit in (1, 5, 20):
        first = search.by_name("hummus entry", limit=limit)[0]
        assert first["records"] == ["off:g00"]


def test_search_page_stays_full_with_a_group_bigger_than_the_cut():
    """o-rv205 #205: a group larger than the candidate cut must not short the page — the
    fold retries on a deeper cut until the page fills."""
    from fooddb import groups, ingest, search

    members = 130  # > 2 * limit * CANDIDATES at limit=3: two deepenings still do not hold it
    ingest.run("t", "r1", [rec(id=f"off:k{i:03}", name="Tomato ketchup", brand="HEINZ")
                           for i in range(members)]
                        + [rec(id=f"off:u{i}", name=f"Tomato ketchup {i}", brand="BETA")
                           for i in range(6)])
    with engine().connect() as conn:
        pids = dict(conn.execute(text("select id, product_id from food")).all())
    groups.create([pids[f"off:k{i:03}"] for i in range(members)], "rules", by="t")
    for limit in (3, 5):
        entries = search.by_name("tomato ketchup", limit=limit)
        assert len(entries) == limit
        assert entries[0]["records"] == ["off:k000"]


def test_search_fold_in_the_stems_fallback():
    """_by_stems folds too: a compound query reaching two grouped members returns one entry."""
    from fooddb import groups, ingest, search, stems

    stems.reset()  # the compound vocabulary reads live data
    ingest.run("t", "r1", [rec(id="mat:1", source="matvaretabellen", name="Salmon",
                               names={"nb": "Laks, filet, rå"}),
                           rec(id="mat:2", source="matvaretabellen", name="Salmon",
                               names={"nb": "Laks, filet"}),
                           rec(id="mat:3", source="matvaretabellen", name="Carrot",
                               names={"nb": "Gulrot, kokt"})])
    with engine().connect() as conn:
        pids = dict(conn.execute(text("select id, product_id from food")).all())
    groups.create([pids["mat:1"], pids["mat:2"]], "rules", by="t")
    entries = search.by_name("laksefilet", country="no")
    assert len(entries) == 1
    assert entries[0]["records"] in (["mat:1"], ["mat:2"])


def test_country_picks_the_group_entry():
    """Inside a tied group, the member ranked better for the country names the entry."""
    from fooddb import groups, ingest, search

    ingest.run("t", "r1", [rec(id="fdc:k1", name="Tomato ketchup"),
                           rec(id="bls:k1", source="bls", licence="CC-BY-4.0",
                               name="Tomato ketchup")])
    with engine().connect() as conn:
        pids = dict(conn.execute(text("select id, product_id from food")).all())
    groups.create([pids["fdc:k1"], pids["bls:k1"]], "rules", by="t")
    tied = min(pids, key=pids.get)  # no country: the lower product id names the group
    assert search.by_name("tomato ketchup")[0]["records"] == [tied]
    assert search.by_name("tomato ketchup", country="de")[0]["records"] == ["bls:k1"]


def test_search_group_entry_is_stable_when_ties_exceed_the_cut():
    """o-rv205 r2: the cut breaks ties on product_id like _folded does — record ids run
    opposite to product ids here (z-products were ingested first), and the group's entry
    still does not move with `limit`."""
    from fooddb import groups, ingest, search

    ingest.run("t", "r1", [rec(id=f"off:z{i:02}", name="Tie group") for i in range(38)])
    ingest.run("t", "r2", [rec(id=f"off:a{i:02}", name="Tie group") for i in range(38)])
    with engine().connect() as conn:
        pids = dict(conn.execute(text("select id, product_id from food")).all())
    groups.create([pids[f"off:z{i:02}"] for i in range(38)], "rules", by="t")
    first = {lim: search.by_name("tie group", limit=lim)[0]["records"] for lim in (1, 5, 20)}
    assert first == {1: ["off:z00"], 5: ["off:z00"], 20: ["off:z00"]}


def test_search_a_short_page_runs_one_query_without_a_full_cut():
    """o-rv205 r2: with no branch filling the cut there is nothing deeper to find —
    a short page is ONE search, not a retry."""
    from sqlalchemy import event

    from fooddb import ingest, search

    ingest.run("t", "r1", [rec(id="off:s1", name="Rare hummus"),
                           rec(id="off:s2", name="Rare hummus, alt")])
    stmts = []
    def count(conn, cursor, stmt, params, ctx, many):
        if "folded" in stmt:
            stmts.append(stmt)
    event.listen(engine(), "before_cursor_execute", count)
    try:
        assert len(search.by_name("rare hummus", limit=20)) == 2
    finally:
        event.remove(engine(), "before_cursor_execute", count)
    assert len(stmts) == 1
