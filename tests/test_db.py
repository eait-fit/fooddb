"""Ingest → resolver → API against a real Postgres. Runs only under `./dev test`, which points
FOODDB__BACKEND__DATABASE_URL at this worktree's __test database; skipped otherwise, loudly."""

import os
import re
import sys
from datetime import UTC, date, datetime, timedelta

import pytest

TEST_URL = os.environ.get("FOODDB_TEST_DATABASE_URL")
os.environ.setdefault("FOODDB__BACKEND__SECRET_KEY", "test-only-secret")  # before fooddb.api mounts the admin
# The suite truncates tables, so it runs only against a database whose name says it is a test one.
pytestmark = pytest.mark.skipif(
    not TEST_URL or os.environ.get("FOODDB__BACKEND__DATABASE_URL") != TEST_URL or not TEST_URL.endswith("__test"),
    reason="database suite: run `./dev test` (needs this worktree's test database)",
)


@pytest.fixture(autouse=True)
def clean():
    from sqlalchemy import text

    from fooddb.db import engine

    with engine().begin() as conn:
        conn.execute(text("truncate food, observation, fetch_run, product, product_group, snapshot, snapshot_value, snapshot_dirty, fetcher_check, merge_log, cannot_link, api_key, rate_limit, account, purchase, login_token, usage_month, request_log, admin_action restart identity cascade"))


def client(key: str | None = None):
    from fastapi.testclient import TestClient

    from fooddb.api import app

    return TestClient(app, headers={"Authorization": f"Bearer {key}"} if key else {})


def key(*scopes: str, name: str | None = None, **kw) -> str:
    from fooddb import auth

    return auth.create(name or f"test-{'-'.join(scopes)}", list(scopes), **kw)


def product(record_id: str, include: str | None = None) -> dict:
    r = client().get(f"/v1/records/{record_id}", params={"include": include} if include else {})
    assert r.status_code == 200, r.text
    return r.json()


def rec(**kw):
    from fooddb.ingest import Record

    base = dict(id="fdc:1", source="fdc", layer="core", licence="CC0-1.0", name="Hummus, commercial",
                observed_at=datetime(2026, 1, 1, tzinfo=UTC), values={"ENERC_KCAL": 229.0, "PROCNT": 7.4})
    return Record(**base | kw)


def test_ingest_is_idempotent_and_logged():
    from fooddb import ingest

    assert ingest.run("t", "r1", [rec()]) == (1, 2)
    assert ingest.run("t", "r1", [rec()]) == (1, 0)  # same observations again: nothing new
    assert ingest.already_done("t", "r1")


def test_a_fetcher_code_change_reloads_a_ref_it_already_loaded():
    """#63: `already_done` compares the fetcher's code beside the publisher's ref, so a parser
    change re-ingests a file that did not change."""
    from fooddb import ingest

    ingest.run("t", "r1", [rec()], code="1")
    assert ingest.already_done("t", "r1", code="1")
    assert not ingest.already_done("t", "r1", code="2")
    ingest.run("t", "r1", [rec()], code="2")
    assert ingest.already_done("t", "r1", code="2")


def test_a_run_without_a_code_is_never_done_for_a_versioned_fetcher():
    """Runs stored before `fetch_run.code` existed have it null: a fetcher that declares a code
    re-ingests them once."""
    from fooddb import ingest

    ingest.run("t", "r1", [rec()])
    assert ingest.already_done("t", "r1")
    assert not ingest.already_done("t", "r1", code="1")


def test_resolver_serves_newest_value_with_its_source_and_licence():
    from fooddb import ingest

    ingest.run("t", "r1", [rec()])
    ingest.run("t", "r2", [rec(observed_at=datetime(2026, 6, 1, tzinfo=UTC), values={"ENERC_KCAL": 230.0, "PROCNT": 7.5})])
    kcal = product("fdc:1")["per_100"]["ENERC_KCAL"]
    assert (kcal["value"], kcal["basis"], kcal["source"], kcal["licence"]) == (230, "100g", "fdc", "CC0-1.0")


def test_api_keeps_off_layer_out_unless_asked():
    from fastapi.testclient import TestClient

    from fooddb import ingest
    from fooddb.api import app

    ingest.run("t", "r1", [rec(), rec(id="off:04006381333931", source="off", layer="off", licence="ODbL-1.0",
                                      gtin14="04006381333931", name="Hummus classic")])
    c = TestClient(app)
    names = [i["name"]["value"] for i in c.get("/v1/foods", params={"q": "hummus"}).json()["items"]]
    assert names == ["Hummus, commercial"]
    assert c.get("/v1/products/4006381333931").status_code == 404
    item = c.get("/v1/products/4006381333931", params={"include": "off"}).json()["items"][0]
    assert item["per_100"]["ENERC_KCAL"]["licence"] == "ODbL-1.0"
    assert c.get("/v1/products/123").status_code == 422


def test_product_and_record_lookups_keep_off_layer_out_unless_asked():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="off:04006381333931", source="off", layer="off", licence="ODbL-1.0",
                               gtin14="04006381333931", name="Hummus classic")])
    c = client()
    assert c.get("/v1/records/off:04006381333931").status_code == 404
    p = product("off:04006381333931", include="off")
    assert p["per_100"]["ENERC_KCAL"]["licence"] == "ODbL-1.0"
    assert c.get(f"/v1/foods/{p['id']}").status_code == 404
    assert c.get(f"/v1/foods/{p['id']}", params={"include": "off"}).status_code == 200


def test_run_that_ingests_nothing_fails_and_is_retried():
    from fooddb import ingest

    with pytest.raises(ingest.EmptyRun):
        ingest.run("t", "empty", [])
    assert not ingest.already_done("t", "empty")


def test_older_record_does_not_roll_food_back():
    from fooddb import ingest

    ingest.run("t", "new", [rec(name="Hummus, new recipe", observed_at=datetime(2026, 6, 1, tzinfo=UTC))])
    ingest.run("t", "old", [rec(name="Hummus, old recipe", observed_at=datetime(2026, 1, 1, tzinfo=UTC),
                                values={"ENERC_KCAL": 100.0, "PROCNT": 1.0})])
    p = product("fdc:1")
    assert p["name"]["value"] == "Hummus, new recipe"
    assert p["per_100"]["ENERC_KCAL"]["value"] == 229


def test_search_finds_a_word_inside_a_long_name():
    from fastapi.testclient import TestClient

    from fooddb import ingest
    from fooddb.api import app

    ingest.run("t", "r1", [rec(id="fdc:2", name="Beans, snap, green, canned, regular pack, drained solids")])
    c = TestClient(app)
    assert [i["records"] for i in c.get("/v1/foods", params={"q": "beans"}).json()["items"]] == [["fdc:2"]]
    assert c.get("/v1/foods", params={"q": "beans", "limit": 0}).status_code == 422


def test_cli_search_prints_what_the_route_returns():
    import json

    from typer.testing import CliRunner

    from fooddb import ingest
    from fooddb.cli import app

    ingest.run("t", "r1", [rec(id="fdc:2", name="Beans, snap, green, canned, regular pack, drained solids")])
    r = CliRunner().invoke(app, ["search", "beans", "--limit", "1"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["items"][0]["records"] == ["fdc:2"]


def names(c, params: dict) -> list[str]:
    r = c.get("/v1/foods", params=params)
    assert r.status_code == 200, r.text
    return [i["records"][0] for i in r.json()["items"]]


def test_search_finds_a_record_by_its_name_in_the_tables_own_language():
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    ingest.run("t", "r1", [rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Wholemeal bread",
                               names={"de": "Vollkornbrot"}),
                           rec(id="fdc:2", name="Bread, whole-wheat"),
                           rec(id="ciqual:1", source="ciqual", licence="etalab-2.0", name="Camembert cheese",
                               names={"fr": "Camembert au lait cru"})])
    c = client()
    assert names(c, {"q": "Vollkornbrot"}) == ["bls:1"]
    assert names(c, {"q": "vollkornbrot", "country": "de"}) == ["bls:1"]
    assert names(c, {"q": "lait cru"}) == ["ciqual:1"]
    assert names(c, {"q": "camembert"}) == ["ciqual:1"]  # one product, once, though both names match
    # A later load restates the set: a name the source dropped goes; a load stating none keeps it.
    ingest.run("t", "r2", [rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Wholemeal bread",
                               names={"de": "Vollkornbrot, Weizen"})])
    ingest.run("t", "r3", [rec(id="ciqual:1", source="ciqual", licence="etalab-2.0", name="Camembert cheese")])
    with engine().connect() as conn:
        assert dict(conn.execute(text("select food_id, name from food_name order by 1")).all()) == {
            "bls:1": "Vollkornbrot, Weizen", "ciqual:1": "Camembert au lait cru"}


def test_search_finds_a_record_by_an_agent_written_name_and_a_refetch_keeps_it(tmp_path):
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine
    from fooddb.names import load_mt

    ingest.run("t", "r1", [rec()])
    (tmp_path / "ru.tsv").write_text("fdc:1\tHummus, commercial\tхумус\nmissing:1\tGone\tпропал\n",
                                   encoding="utf-8")
    assert load_mt(tmp_path) == {"ru": 1}  # the TSV's second record is not held: skipped
    c = client()
    assert names(c, {"q": "хумус"}) == ["fdc:1"]
    # A table load restates only the source's own names: the agent-written row survives.
    ingest.run("t", "r2", [rec(name="Hummus, commercial", names={"de": "Hummus, Kichererbsen"})])
    assert names(c, {"q": "хумус"}) == ["fdc:1"]
    with engine().connect() as conn:
        assert conn.execute(text(
            "select licence from food_name where food_id = 'fdc:1' and lang = 'ru' and origin = 'mt'"
        )).scalar() == "AGPL-3.0"  # agent-written names ride under the code's licence, not the source's
    # Idempotent, and a line gone from the TSV drops its row.
    assert load_mt(tmp_path) == {"ru": 1}
    (tmp_path / "ru.tsv").write_text("", encoding="utf-8")
    assert load_mt(tmp_path) == {"ru": 0}
    assert names(c, {"q": "хумус"}) == []


def test_load_mt_scales_past_the_pg_parameter_limit(tmp_path):
    """More TSV rows than 65,535/5 bind parameters (13,107) — the old one-statement
    load died at ~13k names; chunked inserts and array-param id lists must not."""
    from sqlalchemy import text

    from fooddb.db import engine
    from fooddb.names import load_mt

    n = 14_000
    with engine().begin() as conn:
        # `clean` restarted identity, so these products are ids 1..n.
        conn.execute(text("insert into product (created_at) select now() from generate_series(1, :n)"), {"n": n})
        conn.execute(text("insert into food (id, product_id, source, layer, licence, name) "
                          "select 'bulk:' || g, g, 't', 'core', 'X', 'food ' || g "
                          "from generate_series(1, :n) g"), {"n": n})
    (tmp_path / "ru.tsv").write_text(
        "".join(f"bulk:{i}\tfood {i}\tблюдо {i}\n" for i in range(1, n + 1)), encoding="utf-8")
    assert load_mt(tmp_path) == {"ru": n}
    assert load_mt(tmp_path) == {"ru": n}  # idempotent
    with engine().connect() as conn:
        assert conn.execute(text(
            "select count(*) from food_name where origin = 'mt' and lang = 'ru'")).scalar() == n
    (tmp_path / "ru.tsv").write_text("bulk:1\tfood 1\tблюдо 1\n", encoding="utf-8")
    assert load_mt(tmp_path) == {"ru": 1}
    with engine().connect() as conn:
        assert conn.execute(text(
            "select count(*) from food_name where origin = 'mt' and lang = 'ru'")).scalar() == 1


def test_health_names_is_advisory_and_flags_a_short_or_failed_mt_load(tmp_path, monkeypatch):
    """`names` in the health JSON is never part of `ok` — a translation gap must not 503 the
    API — but it says not-ok when fewer rows are held than the TSVs can cover, or when the
    last load_mt run died."""
    from sqlalchemy import text

    from fooddb import health, ingest
    from fooddb import names as names_mod
    from fooddb.db import engine
    from fooddb.names import load_mt

    now = datetime.now(UTC)
    for f in health.watched():
        if f != "snapshot":
            health.checked(f, at=now)
    with engine().begin() as conn:  # and a fresh snapshot: the report is green without names
        conn.execute(text("insert into snapshot (day, built_at, products) values (current_date, :t, 0)"),
                     {"t": now})
    ingest.run("t", "r1", [rec()])
    (tmp_path / "ru.tsv").write_text("fdc:1\tHummus, commercial\tхумус\n", encoding="utf-8")
    monkeypatch.setattr(names_mod, "MT_DIR", tmp_path)

    r = health.report(now=now)
    assert r["ok"] is True and r["names"]["ok"] is False  # never loaded: held 0 < expected 1
    assert r["names"]["languages"]["ru"] == {"expected": 1, "held": 0, "ok": False}
    assert r["names"]["last_ok"] is None

    load_mt(tmp_path)
    r = health.report(now=now)
    assert r["names"]["ok"] is True and r["names"]["languages"]["ru"]["held"] == 1
    assert r["names"]["last_ok"] is not None and r["names"]["last_failed"] is None

    with engine().begin() as conn:  # held drops below what the TSV can cover
        conn.execute(text("delete from food_name where origin = 'mt'"))
    r = health.report(now=now)
    assert r["ok"] is True and r["names"]["ok"] is False

    real_load = names_mod._load  # the load dies mid-run -> last run failed marks names not-ok
    monkeypatch.setattr(names_mod, "_load", lambda dir: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        load_mt(tmp_path)
    r = health.report(now=now)
    assert r["ok"] is True and r["names"]["ok"] is False and r["names"]["last_failed"] is not None

    monkeypatch.setattr(names_mod, "_load", real_load)
    load_mt(tmp_path)  # the next good run clears the flag
    r = health.report(now=now)
    assert r["names"]["ok"] is True
    assert client().get("/healthz").status_code == 200


def test_no_two_records_share_an_mt_name_with_different_kcal():
    """Two records that collapse to one mt name must be the same food for energy: a shared name
    whose newest accepted ENERC_KCAL differ by more than 10 % means a qualifier that changes the
    numbers (fat %, state, lean) was dropped in translation."""
    from sqlalchemy import text

    from fooddb.db import engine
    from fooddb.names import MT_DIR, _tsv

    for f in sorted(MT_DIR.glob("*.tsv")):
        by_name: dict[str, list[str]] = {}
        for rid, n in _tsv(f).items():
            by_name.setdefault(n, []).append(rid)
        for n, ids in by_name.items():
            if len(ids) < 2:
                continue
            with engine().connect() as conn:
                kcal = dict(conn.execute(text(
                    "select distinct on (food_id) food_id, value_per_100::float from observation "
                    "where food_id = any(:ids) and nutrient = 'ENERC_KCAL' and status = 'accepted' "
                    "and basis = '100g' order by food_id, observed_at desc, id desc"),
                    {"ids": ids}).all())
            vals = [kcal[i] for i in ids if i in kcal]
            assert len(vals) < 2 or max(vals) <= min(vals) * 1.1, (
                f"{f.name}: {ids} share mt name {n!r} but kcal {sorted(vals)} differ by >10%")


def test_search_skips_a_record_with_only_pending_values_and_still_fills_the_page():
    from fooddb import ingest

    # The best name match waits for review in full: it is not found, and the cut of ranked candidates
    # taken before the visibility check still leaves room for the visible ones behind it.
    ingest.run("t", "r1", [rec(id="fdc:9", name="Apple", review_all=True),
                           rec(id="fdc:2", name="Apple pie"),
                           rec(id="fdc:3", name="Apple strudel")])
    assert names(client(), {"q": "apple", "limit": 2}) == ["fdc:2", "fdc:3"]


def test_search_first_result_does_not_depend_on_limit():
    from fooddb import ingest

    # One product whose long name matches the query well and whose deeper short name only enters the
    # candidate cut (limit * CANDIDATES rows per name index) at a bigger limit: twenty food_name rows
    # tie above "oranges", which is row 21 at limit=1 and inside at limit=5. Ordering the product by
    # independent max(sim)/min(len) aggregates let that deeper row shorten it and flip the first
    # result ("orange" → Candied orange peel at limit=5); ordering by the best tuple cannot.
    filler = {f"l{i:02}": "Orange bonbon" for i in range(20)}
    ingest.run("t", "r1", [rec(id="fdc:1", name="Candied orange peel", group="g"),
                           rec(id="fdc:2", name="Zest filler", group="g",
                               names={"fi": "oranges"} | filler),
                           rec(id="fdc:3", name="Orange, raw")])
    c = client()
    first = {limit: names(c, {"q": "orange", "limit": limit})[0] for limit in (1, 5, 20)}
    assert first == {1: "fdc:3", 5: "fdc:3", 20: "fdc:3"}


def test_a_plain_query_prefers_the_plain_food_to_a_salted_sweetened_or_breaded_one():
    from fooddb import ingest

    foods = ["Chicken patty, breaded", "Chicken patty, frozen, cooked", "Sprouts, cooked, drained, with salt",
             "Sprouts, cooked, drained, without salt", "Coconut water, sweetened", "Coconut water, unsweetened",
             "Peanuts, salted", "Peanuts, unsalted", "Soy milk, chocolate", "Soy milk, unsweetened"]
    ingest.run("t", "r1", [rec(id=f"fdc:{i}", name=n) for i, n in enumerate(foods, 1)])
    c = client()

    def first(q):
        return foods[int(names(c, {"q": q})[0].removeprefix("fdc:")) - 1]

    assert first("chicken patty") == "Chicken patty, frozen, cooked"
    assert first("sprouts cooked") == "Sprouts, cooked, drained, without salt"
    assert first("coconut water") == "Coconut water, unsweetened"
    assert first("peanuts") == "Peanuts, unsalted"
    assert first("soy milk") == "Soy milk, unsweetened"
    # Asked for, the variant comes first; the query's case does not matter.
    assert first("Breaded chicken patty") == "Chicken patty, breaded"
    assert first("sprouts cooked with salt") == "Sprouts, cooked, drained, with salt"
    assert first("SALTED peanuts") == "Peanuts, salted"
    assert first("chocolate soy milk") == "Soy milk, chocolate"


@pytest.mark.parametrize("variant, plain, query, first", [
    ("Brussels sprouts, boiled, with salt", "Brussels sprouts, boiled, without salt", "brussels sprouts", "plain"),
    ("Brussels sprouts, boiled, with salt", "Brussels sprouts, boiled, without salt", "salted brussels sprouts", "variant"),
    ("Brussels sprouts, boiled, with salt", "Brussels sprouts, boiled, without salt", "unsalted brussels sprouts", "plain"),
    ("Yoghurt, flavoured", "Yoghurt, whole milk", "yoghurt", "plain"),
    ("Yoghurt, flavored", "Yoghurt, whole milk", "flavoured yoghurt", "variant"),
])
def test_a_query_may_name_the_variant_in_other_words(variant, plain, query, first):
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="fdc:1", name=variant), rec(id="fdc:2", name=plain)])
    assert names(client(), {"q": query})[0] == {"variant": "fdc:1", "plain": "fdc:2"}[first]


def test_search_without_country_is_unchanged():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="fdc:2", name="Apple pie"),
                           rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Apple strudel"),
                           rec(id="bls:2", source="bls", licence="CC-BY-4.0", name="Applesauce")])
    # Similarity first (a whole-word match is 1.0), then the shortest name, whatever the source.
    assert names(client(), {"q": "apple"}) == ["fdc:2", "bls:1", "bls:2"]


def test_search_country_prefers_the_countrys_sources():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="fdc:2", name="Apple pie"),
                           rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Apple strudel")])
    c = client()
    # Both names match "apple" equally (1.0): today the shorter name wins, with country=de the
    # bls record does. The code is case-insensitive.
    assert names(c, {"q": "apple", "country": "de"}) == ["bls:1", "fdc:2"]
    assert names(c, {"q": "apple", "country": "DE"}) == ["bls:1", "fdc:2"]
    assert names(c, {"q": "apple", "country": "us"}) == ["fdc:2", "bls:1"]


def test_search_country_does_not_prefer_a_different_food():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="fdc:2", name="Apple"),
                           rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Applesauce")])
    # "Apple" is the better name match (1.0 against 0.83): a preference never outranks it.
    assert names(client(), {"q": "apple", "country": "de"}) == ["fdc:2", "bls:1"]


def test_search_country_ranks_the_whole_list(monkeypatch):
    from fooddb import countries, ingest

    # A country maps to an ordered list: adding a second source is one entry, no code change.
    monkeypatch.setitem(countries.PREFERRED, "de", ("ciqual", "bls"))
    ingest.run("t", "r1", [rec(id="fdc:2", name="Apple pie"),
                           rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Apple strudel"),
                           rec(id="ciqual:1", source="ciqual", licence="etalab-2.0", name="Apple turnover")])
    assert names(client(), {"q": "apple", "country": "de"}) == ["ciqual:1", "bls:1", "fdc:2"]


def test_search_country_prefers_an_off_record_sold_there():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="off:04006381333931", source="off", layer="off", licence="ODbL-1.0",
                               gtin14="04006381333931", name="Apple compote",
                               markets=["en:germany", "en:spain"]),
                           rec(id="fdc:2", name="Apple butter")])
    c, params = client(), {"q": "apple", "include": "off"}
    assert names(c, params | {"country": "de"}) == ["off:04006381333931", "fdc:2"]
    assert names(c, params | {"country": "us"}) == ["fdc:2", "off:04006381333931"]
    # A country with no preferred table still gets the OFF-layer preference.
    assert names(c, params | {"country": "es"}) == ["off:04006381333931", "fdc:2"]


def test_search_ignores_diacritics_in_the_query_and_the_name():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="ciqual:1", source="ciqual", licence="etalab-2.0", name="Paëlla"),
                           rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Käse"),
                           rec(id="fdc:2", name="Paella pan"),
                           rec(id="ciqual:2", source="ciqual", licence="etalab-2.0", name="Burnt cream",
                               names={"fr": "Crème brûlée"})])
    c = client()
    # Both sides pass through f_unaccent: the query may have the marks or lack them, so may the name.
    assert names(c, {"q": "paella"}) == ["ciqual:1", "fdc:2"]
    assert names(c, {"q": "Paëlla"}) == ["ciqual:1", "fdc:2"]
    assert names(c, {"q": "kase"}) == ["bls:1"]
    # The other-language names too (food_name): "creme brulee" finds "Crème brûlée".
    assert names(c, {"q": "creme brulee"}) == ["ciqual:2"]


def test_search_without_off_reads_names_through_the_core_index(monkeypatch):
    from sqlalchemy import text

    from fooddb import ingest, search
    from fooddb.db import engine

    ingest.run("t", "r1", [rec(id="fdc:2", name="Apple pie")])
    seen, run = [], search._rows
    monkeypatch.setattr(search, "_rows", lambda stmt: seen.append(stmt) or run(stmt))
    search.by_name("apple")
    sql = str(seen[0].compile(engine(), compile_kwargs={"literal_binds": True}))
    with engine().connect() as conn:
        conn.execute(text("set local enable_seqscan = off"))
        # exec_driver_sql: the compiled statement's <% operator must reach Postgres unescaped.
        plan = "\n".join(conn.exec_driver_sql(f"explain {sql}").scalars())
    assert "food_core_name_trgm_idx" in plan


def test_country_refuses_an_unknown_code():
    c = client()
    assert c.get("/v1/foods", params={"q": "apple", "country": "xx"}).status_code == 422
    assert c.get("/v1/foods", params={"q": "apple", "country": "de2"}).status_code == 422
    assert c.get("/v1/products/4006381333931", params={"country": "xx"}).status_code == 422


def test_search_expands_austrian_food_words_for_country_at():
    from fooddb import ingest

    # BLS names its records in English; the German name rides in `names` (food_name).
    ingest.run("t", "r1", [rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Potatoes, raw",
                               names={"de": "Kartoffeln, roh"}),
                           rec(id="bls:2", source="bls", licence="CC-BY-4.0", name="Tomatoes, raw",
                               names={"de": "Tomaten, frisch"})])
    c = client()
    assert names(c, {"q": "Erdäpfel", "country": "at"}) == ["bls:1"]
    assert names(c, {"q": "Paradeiser", "country": "at"}) == ["bls:2"]
    # A compound rewrites its stem (erdäpfel in erdäpfelsalat), and a false friend keeps its
    # Austrian sense: Hörnchen is the pasta here, not the croissant.
    ingest.run("t", "r2", [rec(id="bls:3", source="bls", licence="CC-BY-4.0", name="Egg pasta, raw",
                               names={"de": "Eiernudeln, roh"}),
                           rec(id="bls:4", source="bls", licence="CC-BY-4.0", name="Potato salad",
                               names={"de": "Kartoffelsalat"})])
    assert names(c, {"q": "Erdäpfelsalat", "country": "at"})[0] == "bls:4"
    assert names(c, {"q": "Hörnchen", "country": "at"})[0] == "bls:3"
    # Without country=at an Austrian word rewrites nothing and finds no German name.
    assert names(c, {"q": "Erdäpfel"}) == []
    assert names(c, {"q": "Erdäpfel", "country": "de"}) == []


def test_search_finds_inflected_and_compound_forms():
    """#161 class 2: an empty trigram result retries on language stems. Every word of the
    query must appear among the name's lexemes; a compounding country also splits long
    tokens on the corpus's own stems."""
    from fooddb import ingest, stems

    stems.reset()  # the compound vocabulary reads live data
    ingest.run("t", "r1", [rec(id="mat:1", source="matvaretabellen", name="Salmon",
                               names={"nb": "Laks, filet, rå"}),
                           rec(id="mat:2", source="matvaretabellen", name="Carrot",
                               names={"nb": "Gulrot, kokt"}),
                           rec(id="frida:1", source="frida", name="Egg yolk",
                               names={"da": "Æg, høne, blomme, rå"}),
                           rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Walnut",
                               names={"de": "Walnuss"})])
    c = client()
    # A compound the source writes as two words ("laksefilet" ~ "Laks, filet", 0.57 < 0.6).
    assert names(c, {"q": "laksefilet", "country": "no"}) == ["mat:1"]
    # Both words inflected: "kokte gulrøtter" meets "Gulrot, kokt" ({kokt, gulrot}).
    assert names(c, {"q": "kokte gulrøtter", "country": "no"}) == ["mat:2"]
    # A linking-letter compound: "æggeblomme" splits to {aeg, blom}.
    assert names(c, {"q": "æggeblomme", "country": "dk"}) == ["frida:1"]
    # A plural under the trigram threshold ("walnüsse" ~ "Walnuss", 0.44 < 0.6).
    assert names(c, {"q": "walnüsse", "country": "de"}) == ["bls:1"]


def test_search_falls_back_to_stems_only_when_the_trigram_path_is_empty():
    """#161: the stem path adds recall; it never reorders an answer the trigram path had."""
    from fooddb import ingest, stems

    stems.reset()
    ingest.run("t", "r1", [rec(id="fdc:2", name="Beans, snap, green, raw"),
                           rec(id="mat:1", source="matvaretabellen", name="Salmon",
                               names={"nb": "Laks, filet, rå"})])
    c = client()
    assert names(c, {"q": "beans"}) == ["fdc:2"]  # the usual path, unchanged
    # Nothing matches "laksefilet" on the stem side either: still empty, never a guess.
    assert names(c, {"q": "blåbær", "country": "no"}) == []


def test_stems_segment_splits_on_corpus_stems():
    """Longest corpus-stem match per position, left to right; linkers stay uncovered."""
    from fooddb import stems

    voc = frozenset({"laks", "fil", "svin", "kjott", "aeg", "blom", "hvet", "boll"})
    assert stems.segment("laksefilet", voc) == ["laks", "fil"]
    assert stems.segment("svinekjott", voc) == ["svin", "kjott"]
    assert stems.segment("aeggeblomme", voc) == ["aeg", "blom"]
    assert stems.segment("hveteboller", voc) == ["hvet", "boll"]
    assert stems.segment("solsikkekjerner", voc) == []  # no corpus stems inside
    assert stems.segment("egg", voc) == []  # shorter than the split needs


def test_barcode_country_orders_by_preferred_source():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="fdc:2", name="Apple pie", gtin14="04006381333931"),
                           rec(id="bls:1", source="bls", licence="CC-BY-4.0", name="Apple strudel",
                               gtin14="04006381333931")])
    items = client().get("/v1/products/4006381333931", params={"country": "de"}).json()["items"]
    assert [i["records"] for i in items] == [["bls:1"], ["fdc:2"]]


@pytest.mark.parametrize("barcode", [
    "²²²²²²²²",       # unicode digits: used to crash with a 500
    "0400000000008",  # GTIN-13 prefix 04: restricted, in-store use
    "9800000000007",  # GTIN-13 prefix 98: coupons
])


def test_product_lookup_rejects_non_global_barcodes(barcode):
    from fastapi.testclient import TestClient

    from fooddb.api import app

    assert TestClient(app).get(f"/v1/products/{barcode}").status_code == 422


def test_hard_killed_run_is_marked_failed_on_the_next_attempt():
    import subprocess
    import sys

    from fooddb import ingest

    # pq kills a timed-out task with os._exit: no except/finally runs, the row stays "running".
    code = (
        "import os\nfrom tests.test_db import rec\nfrom fooddb import ingest\n"
        "def recs():\n    yield rec()\n    os._exit(124)\n"
        "ingest.run('t', 'killed', recs(), batch=1)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], env=os.environ).returncode == 124
    assert [r["status"] for r in ingest.runs("t", "killed")] == ["running"]

    ingest.run("t", "killed", [rec()])
    assert [r["status"] for r in ingest.runs("t", "killed")] == ["failed", "done"]


def test_full_batch_with_many_nutrients_stays_under_postgres_parameter_limit():
    from fooddb import ingest

    many = {f"N{i}": float(i) for i in range(25)}  # vitamins and minerals will get us here
    records = [rec(id=f"fdc:{i}", values=many) for i in range(500)]
    assert ingest.run("t", "wide", records) == (500, 500 * 25)


def test_nul_bytes_are_stripped_from_every_string_before_a_record_is_stored():
    # Postgres text and jsonb both refuse NUL: one OFF product carrying ^@ killed the dump at 2.88M.
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    assert ingest.run("t", "nul", [rec(
        name="Hum\x00mus, commercial", brand="Ac\x00me", lang="d\x00e",
        serving_text="2 EL (30 g\x00)", categories=["en:bev\x00erages"],
        labels=["en:organic\x00"], markets=["en:german\x00y"], extra_flags=["fla\x00g"],
        images={"front": {"lang": "i\x00t", "rev": 12}},
    )]) == (1, 2)
    p = product("fdc:1")
    assert p["name"]["value"] == "Hummus, commercial"
    assert p["brand"]["value"] == "Acme"
    assert p["lang"]["value"] == "de"
    assert p["serving_text"]["value"] == "2 EL (30 g)"
    assert p["category"]["value"] == "beverages"  # the tag only matches once clean
    assert p["flags"]["value"] == ["flag"]
    with engine().connect() as conn:
        row = dict(conn.execute(
            text("select markets, images from food where id = 'fdc:1'")).mappings().one())
    assert row["markets"] == ["en:germany"]
    assert row["images"] == {"front": {"lang": "it", "rev": 12}}


def test_values_failing_checks_wait_for_review_while_the_last_good_ones_serve():
    from fooddb import ingest

    ingest.run("t", "good", [rec()])
    typo = {"ENERC_KCAL": 2290.0, "PROCNT": 7.4, "FAT": 17.1, "CHOCDF": 14.9}  # 10x kcal typo
    ingest.run("t", "typo", [rec(observed_at=datetime(2026, 6, 1, tzinfo=UTC), values=typo)])
    p = product("fdc:1")
    assert p["per_100"]["ENERC_KCAL"]["value"] == 229
    from fooddb import review

    assert ("fdc:1", "ENERC_KCAL", 2290) in [
        (i["record"], v["nutrient"], v["value"]) for i in review.queue() for v in i["pending"]]


def test_unchanged_values_are_not_stored_again_and_dropped_fields_are_withdrawn():
    from fooddb import ingest

    ingest.run("t", "v1", [rec(values={"ENERC_KCAL": 229.0, "NA": 438.0})])
    # A newer edit (say, a photo) that keeps kcal and drops sodium: one row, the withdrawal.
    assert ingest.run("t", "v2", [rec(observed_at=datetime(2026, 6, 1, tzinfo=UTC), values={"ENERC_KCAL": 229.0})]) == (1, 1)
    per_100 = product("fdc:1")["per_100"]
    assert per_100["ENERC_KCAL"]["value"] == 229
    assert "NA" not in per_100


def observation_count() -> int:
    from sqlalchemy import text

    from fooddb.db import engine

    with engine().connect() as conn:
        return conn.execute(text("select count(*) from observation")).scalar_one()


def test_a_field_dropped_when_the_record_is_seen_again_at_the_same_time_is_withdrawn():
    from fooddb import ingest

    ingest.run("t", "v1", [rec(values={"ENERC_KCAL": 229.0, "NA": 438.0})])
    assert ingest.run("t", "v2", [rec(values={"ENERC_KCAL": 229.0})]) == (1, 1)  # same observed_at: the withdrawal
    assert "NA" not in product("fdc:1")["per_100"] and product("fdc:1")["per_100"]["ENERC_KCAL"]["value"] == 229
    stored = observation_count()
    assert ingest.run("t", "v3", [rec(values={"ENERC_KCAL": 229.0})]) == (1, 0)  # unchanged: nothing stored
    assert ingest.run("t", "v4", [rec(values={"ENERC_KCAL": 229.0, "NA": 438.0})]) == (1, 1)  # and it can come back
    assert observation_count() == stored + 1 and product("fdc:1")["per_100"]["NA"]["value"] == 438


HUMMUS = {"ENERC_KCAL": 229.0, "PROCNT": 7.35, "FAT": 17.1, "CHOCDF": 14.9}


def test_matching_merges_records_of_one_food_across_sources_and_keeps_others_apart():
    from fooddb import ingest, jobs

    ingest.run("t", "r1", [
        rec(id="fdc:1", name="Hummus, commercial", values=HUMMUS),
        rec(id="fdc:2", name="Hummus, commercial", values=HUMMUS | {"ENERC_KCAL": 233.0}),
        rec(id="fdc:3", name="Beans, snap, green, raw",
            values={"ENERC_KCAL": 31.0, "PROCNT": 1.8, "FAT": 0.2, "CHOCDF": 7.0}),
    ])
    jobs.match_products()
    a, b, beans = product("fdc:1"), product("fdc:2"), product("fdc:3")
    assert a["id"] == b["id"] and sorted(a["records"]) == ["fdc:1", "fdc:2"]
    assert beans["id"] != a["id"]


def test_matching_joins_a_barcode_across_sources_and_the_trusted_source_wins():
    from fooddb import ingest, jobs

    code = "04006381333931"
    ingest.run("t", "r1", [
        rec(id="off:" + code, source="off", layer="off", licence="ODbL-1.0", gtin14=code,
            name="Hummus Classic", brand="Acme", values=HUMMUS | {"ENERC_KCAL": 240.0}),
        rec(id="fdc:9", gtin14=code, name="ACME, HUMMUS CLASSIC", brand="Acme", values=HUMMUS),
    ])
    jobs.match_products()
    p = product("fdc:9", include="off")
    assert sorted(p["records"]) == ["fdc:9", "off:" + code]
    assert p["per_100"]["ENERC_KCAL"]["source"] == "fdc"  # USDA outranks OFF
    # Without include=off the same product answers from core only.
    assert product("fdc:9")["records"] == ["fdc:9"]


# In a fresh interpreter, like the pq worker's forked task (DuckDB and pyarrow must not be
# imported in the parent — jobs.py): their threads make a forked child deadlock, so the job runs
# as a subprocess and wait4 reports its peak RSS the way the worker reports its killed tasks'.
# ru_maxrss is a Linux/Unix field; CI is Linux.
@pytest.mark.skipif(sys.platform != "linux", reason="measures a child's peak RSS via os.wait4")
def test_match_products_peak_memory_stays_flat_on_a_large_catalogue():
    """#186: the job materialised the whole catalogue as Python dicts twice and grew past the
    box's memory — the kernel killed it nightly. Streamed into a file-backed linker its peak RSS
    must stay flat, not grow with the record count."""
    import os
    import subprocess

    from sqlalchemy import text

    from fooddb.db import engine

    n = 500_000
    with engine().begin() as conn:
        conn.execute(text("insert into product(id) select g from generate_series(1, :n) g"), {"n": n})
        conn.execute(text("""
            insert into food(id, product_id, source, layer, licence, gtin14, name, brand, lang)
            select 'off:' || g, g, 'off', 'off', 'ODbL-1.0',
                   lpad(((g::bigint * 7919) % 99999999999999)::text, 14, '0'),
                   'Product ' || (g % 20000) || ' Variant ' || (g % 50) || ' Extra Words Here',
                   case when g % 4 = 0 then 'Brand ' || (g % 500) end, 'en'
            from generate_series(1, :n) g"""), {"n": n})
        conn.execute(text("""
            insert into observation(food_id, nutrient, value_per_100, unit, source, licence, observed_at)
            select 'off:' || g, 'ENERC_KCAL', 10 + (g % 700), 'kcal', 'off', 'ODbL-1.0', now()
            from generate_series(1, :n) g"""), {"n": n})
    proc = subprocess.Popen([sys.executable, "-c", "from fooddb import jobs; jobs.match_products()"])
    _, status, usage = os.wait4(proc.pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    # The pre-stream shape's Python copies alone ran ~1.2 KB per record: ~0.6 GB over this bound
    # on this fixture, ~2.5 GB at production size — the nightly OOM (#186).
    assert usage.ru_maxrss < 1_500_000, f"match_products peaked at {usage.ru_maxrss} KB"


def acme_hummus_in_both_layers() -> str:
    from fooddb import ingest, jobs

    code = "04006381333931"
    ingest.run("t", "r1", [
        rec(id="off:" + code, source="off", layer="off", licence="ODbL-1.0", gtin14=code, name="Hummus Classic",
            brand="Acme", lang="de", serving_text="2 EL (30 g)", serving_g=30.0,
            values=HUMMUS | {"ENERC_KCAL": 240.0, "FIBTG": 6.0}),
        rec(id="fdc:9", gtin14=code, name="ACME, HUMMUS CLASSIC", brand="Acme", values=HUMMUS),
    ])
    jobs.match_products()
    return code


FIELDS = ("name", "brand", "lang", "serving_text", "serving_g", "flags")


def test_every_served_field_carries_the_source_licence_and_record_it_came_from():
    from fooddb import ingest

    code = acme_hummus_in_both_layers()
    fdc = {"source": "fdc", "licence": "CC0-1.0", "record": "fdc:9"}
    for include in (None, "off"):
        p = product("fdc:9", include)
        assert p["name"] == {"value": "ACME, HUMMUS CLASSIC"} | fdc
        assert p["brand"] == {"value": "Acme"} | fdc
        assert p["flags"] == {"value": []} | fdc
        assert p["lang"] is p["serving_text"] is p["serving_g"] is None  # fdc:9 has none: nothing to tag
        assert p["gtin14"] == [{"value": code} | fdc]  # both records carry it: the trusted one tags it
        assert all({"source", "licence"} <= v.keys() for v in p["per_100"].values())
    ingest.run("t", "r2", [rec(id="off:03256220000017", source="off", layer="off", licence="ODbL-1.0",
                               gtin14="03256220000017", name="Pomme Pêche", lang="fr", serving_text="1 gourde",
                               serving_g=90.0, extra_flags=["off-flag"], values={"ENERC_KCAL": 45.0})])
    off = {"source": "off", "licence": "ODbL-1.0", "record": "off:03256220000017"}
    p = product("off:03256220000017", "off")
    assert p["serving_g"] == {"value": 90.0} | off
    assert {f: p[f] for f in FIELDS if f != "serving_g"} == {
        "name": {"value": "Pomme Pêche"} | off, "brand": None, "lang": {"value": "fr"} | off,
        "serving_text": {"value": "1 gourde"} | off, "flags": {"value": ["off-flag"]} | off}
    assert p["gtin14"] == [{"value": "03256220000017"} | off]


def test_every_served_number_is_a_json_number_in_rest_and_export(monkeypatch):
    import json

    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="off:03256220000017", source="off", layer="off", licence="ODbL-1.0",
                               gtin14="03256220000017", name="Pomme Pêche", serving_g=90.0,
                               values={"ENERC_KCAL": 45.0, "FIBTG": 1.5})])

    def numbers(p):
        return [p["serving_g"]["value"], *(v["value"] for v in p["per_100"].values())]

    served = product("off:03256220000017", "off")
    assert len(numbers(served)) == 3 and all(type(n) is float for n in numbers(served))
    build_on(monkeypatch, "2026-10-01")
    r = client().get("/v1/snapshots/2026-10-01/export", params={"include": "off"})
    [exported] = map(json.loads, r.text.splitlines())
    assert numbers(exported) == numbers(served) and all(type(n) is float for n in numbers(exported))


def test_a_core_response_carries_nothing_from_the_off_layer(monkeypatch):
    acme_hummus_in_both_layers()
    for build in (False, True):
        if build:
            build_on(monkeypatch, "2026-10-01")
        core = client().get("/v1/records/fdc:9")
        assert core.status_code == 200
        assert "ODbL" not in core.text and "off:" not in core.text and "30 g" not in core.text
        assert core.json()["records"] == ["fdc:9"] and "FIBTG" not in core.json()["per_100"]
        assert "ODbL" in client().get("/v1/records/fdc:9", params={"include": "off"}).text


def test_seals_are_served_with_the_strictest_licence_of_their_inputs_in_rest_and_export(monkeypatch):
    import json

    from fooddb import ingest

    code = acme_hummus_in_both_layers()
    ingest.run("t", "r2", [rec(id="off:" + code, source="off", layer="off", licence="ODbL-1.0", gtin14=code,
                               name="Hummus Classic", brand="Acme", observed_at=datetime(2026, 6, 1, tzinfo=UTC),
                               values=HUMMUS | {"ENERC_KCAL": 240.0, "FIBTG": 6.0, "SUGAR": 1.0})])
    computed = {"source": "fooddb", "record": None}
    core = product("fdc:9")
    assert core["seals"] == {"value": {"CL": {"calories": False}, "MX": {"calories": False}},
                             "licence": "CC0-1.0"} | computed
    full = product("fdc:9", "off")
    assert full["seals"] == {"value": {"CL": {"calories": False, "sugars": False}, "PE": {"sugars": False},
                                       "MX": {"calories": False, "sugars": False}},
                             "licence": "ODbL-1.0"} | computed  # SUGAR comes from the OFF record only

    build_on(monkeypatch, "2026-10-01")
    for include, expected in ((None, core["seals"]), ("off", full["seals"])):
        r = client().get("/v1/snapshots/2026-10-01/export", params={"include": include} if include else {})
        [exported] = [p for p in map(json.loads, r.text.splitlines()) if "fdc:9" in p["records"]]
        assert exported["seals"] == expected == product("fdc:9", include)["seals"]


def test_a_stated_seal_the_values_contradict_holds_those_values_for_review():
    from fooddb import ingest, review

    code = "05449000000996"
    ingest.run("t", "r1", [rec(id="off:" + code, source="off", layer="off", licence="ODbL-1.0", gtin14=code,
                               name="Cola", basis="100ml", categories=["en:beverages", "en:sodas"],
                               labels=["es:exceso-sodio"], values={"ENERC_KCAL": 42.0, "SUGAR": 10.6, "NA": 10.0})])
    [item] = review.queue()
    assert item["checks"] == ["seal-disagreement"]
    assert {v["nutrient"] for v in item["pending"]} == {"NA", "ENERC_KCAL"}  # 10 mg is under 1 mg per kcal
    p = product("off:" + code, "off")
    assert p["category"] == {"value": "beverages", "source": "off", "licence": "ODbL-1.0", "record": "off:" + code}
    assert set(p["per_100"]) == {"SUGAR"}
    assert p["seals"]["value"] == {"CL": {"sugars": True}, "PE": {"sugars": True}}


def test_matching_keeps_variants_with_different_barcodes_or_salt_apart():
    from fooddb import ingest, jobs

    juice = {"ENERC_KCAL": 45.0, "PROCNT": 0.3, "FAT": 0.1, "CHOCDF": 10.5}
    carrots = {"ENERC_KCAL": 35.0, "PROCNT": 0.8, "FAT": 0.2, "CHOCDF": 8.2}
    ingest.run("t", "r1", [
        # Two flavours of one brand: different GTINs are different trade items.
        rec(id="off:03256220000000", source="off", layer="off", licence="ODbL-1.0", gtin14="03256220000000",
            name="Pomme Poire sans sucres ajoutés", brand="Auchan", values=juice),
        rec(id="off:03256220000017", source="off", layer="off", licence="ODbL-1.0", gtin14="03256220000017",
            name="Pomme Pêche sans sucres ajoutés", brand="Auchan", values=juice),
        # Same food, salted and unsalted: sodium tells them apart.
        rec(id="fdc:11", name="Carrots, cooked, boiled, drained, without salt", values=carrots | {"NA": 58.0}),
        rec(id="fdc:12", name="Carrots, cooked, boiled, drained, with salt", values=carrots | {"NA": 302.0}),
    ])
    jobs.match_products()
    assert product("off:03256220000000", "off")["id"] != product("off:03256220000017", "off")["id"]
    assert product("fdc:11")["id"] != product("fdc:12")["id"]


def test_matching_keeps_generic_variants_that_differ_by_a_word_apart():
    from fooddb import ingest, jobs

    pepper = {"ENERC_KCAL": 27.0, "PROCNT": 1.0, "FAT": 0.2, "CHOCDF": 6.3, "NA": 2.0}
    ingest.run("t", "r1", [
        rec(id="fdc:21", name="Peppers, bell, red, raw", values=pepper),
        rec(id="fdc:22", name="Peppers, bell, yellow, raw", values=pepper),
        rec(id="fdc:23", name="Peppers, bell, red, raw", values=pepper | {"ENERC_KCAL": 26.0}),  # same food, other dataset
    ])
    jobs.match_products()
    assert product("fdc:21")["id"] == product("fdc:23")["id"]
    assert product("fdc:21")["id"] != product("fdc:22")["id"]


def test_matching_keeps_a_branded_product_apart_from_the_generic_food():
    from fooddb import ingest, jobs

    butter = {"ENERC_KCAL": 717.0, "PROCNT": 0.9, "FAT": 81.1, "CHOCDF": 0.1, "NA": 643.0}
    ingest.run("t", "r1", [
        rec(id="fdc:31", name="Butter, salted", values=butter),
        rec(id="fdc:32", name="BUTTER SALTED", brand="Land O Lakes", values=butter),
    ])
    jobs.match_products()
    assert product("fdc:31")["id"] != product("fdc:32")["id"]


def test_off_file_is_ingested_line_by_line_from_disk(tmp_path):
    import gzip
    import json

    from fooddb.fetchers import off

    products = [
        {"code": "4006381333931", "product_name": "Hummus", "last_modified_t": 1790000000,
         "nutriments": {"energy-kcal_100g": 229, "proteins_100g": 7.4}},
        {"code": "5449000000996", "product_name": "Cola", "last_modified_t": 1790000000,
         "nutrition": {"aggregated_set": {"per": "100ml", "nutrients": {"energy-kj": {"value": 180, "unit": "kJ"}}}}},
    ]
    path = tmp_path / "dump.jsonl.gz"
    with gzip.open(path, "wt") as f:
        f.writelines(json.dumps(p) + "\n" for p in products)
    assert off.load(path, fetcher="off-test", ref="dump-1") == (2, 4)  # the cola keeps its kJ and gets kcal
    assert product("off:05449000000996", "off")["per_100"]["ENERC_KCAL"]["basis"] == "100ml"


def build_on(monkeypatch, day: str) -> None:
    from datetime import date

    from fooddb import snapshot

    monkeypatch.setattr(snapshot, "today", lambda: date.fromisoformat(day))
    snapshot.build()


def kcal(record_id: str, **params) -> float:
    r = client().get(f"/v1/records/{record_id}", params=params)
    assert r.status_code == 200, r.text
    return r.json()["per_100"]["ENERC_KCAL"]["value"]


def test_api_serves_the_current_snapshot_and_ignores_a_date_pin(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [rec()])
    build_on(monkeypatch, "2026-10-01")
    ingest.run("t", "r2", [rec(observed_at=datetime(2026, 6, 1, tzinfo=UTC), values={"ENERC_KCAL": 231.0, "PROCNT": 7.4})])
    assert kcal("fdc:1") == 229  # not live until the next build
    build_on(monkeypatch, "2026-10-02")
    assert kcal("fdc:1") == 231
    # `snapshot` is gone as a parameter: an old pin is ignored like every other unknown query
    # parameter (FastAPI's rule for all of them), and the answer names the day it really is.
    pinned = client().get("/v1/records/fdc:1", params={"snapshot": "2026-10-01"}).json()
    assert pinned["per_100"]["ENERC_KCAL"]["value"] == 231 and pinned["snapshot"] == "2026-10-02"


def test_a_build_replaces_the_current_snapshot_and_no_older_rows_remain(monkeypatch):
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    def observe(name: str, value: float, month: int) -> None:
        ingest.run("t", name, [rec(observed_at=datetime(2026, month, 1, tzinfo=UTC), values={"ENERC_KCAL": value})])

    observe("r1", 229.0, 1)
    build_on(monkeypatch, "2026-10-01")
    observe("r2", 231.0, 2)
    build_on(monkeypatch, "2026-10-01")  # a same-day rebuild (a fetcher's first data) replaces it
    assert kcal("fdc:1") == 231
    observe("r3", 233.0, 3)
    build_on(monkeypatch, "2026-10-02")
    assert kcal("fdc:1") == 233
    with engine().connect() as conn:
        assert conn.execute(text("select day from snapshot")).scalars().all() == [date(2026, 10, 2)]
        # snapshot_value is not day-keyed anymore: one product and one nutrient, in both scopes.
        assert conn.execute(text("select count(*) from snapshot_value")).scalar_one() == 2


def test_a_merge_after_a_snapshot_keeps_the_values_the_snapshot_froze(monkeypatch):
    from fooddb import ingest, jobs

    ingest.run("t", "r1", [
        rec(id="fdc:1", name="Hummus, commercial", values=HUMMUS),
        rec(id="fdc:2", name="Hummus, commercial", observed_at=datetime(2026, 6, 1, tzinfo=UTC),
            values=HUMMUS | {"ENERC_KCAL": 233.0, "FIBTG": 6.0}),
    ])
    survivor, merged_away = product("fdc:1")["id"], product("fdc:2")["id"]
    assert survivor < merged_away
    build_on(monkeypatch, "2026-10-01")
    jobs.match_products()
    for pid in (survivor, merged_away):
        p = client().get(f"/v1/foods/{pid}").json()
        assert (p["id"], sorted(p["records"])) == (survivor, ["fdc:1", "fdc:2"])
        # As if the merge had come before the build: fdc:2's newer kcal and its fibre.
        assert {n: v["value"] for n, v in p["per_100"].items()} == HUMMUS | {"ENERC_KCAL": 233.0, "FIBTG": 6.0}


def snapshot_rows() -> list[dict]:
    """Every value the one snapshot serves, ordered: what an incremental build must reproduce."""
    from sqlalchemy import text

    from fooddb.db import engine

    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text(
            "select scope, product_id, nutrient, value_per_100, unit, basis, source, licence,"
            " observed_at, approved from snapshot_value order by scope, product_id, nutrient"
        )).mappings()]


def assert_incremental_equals_full(monkeypatch, day: str = "2026-10-02") -> list[dict]:
    """Rebuild after a change, then force the full rebuild: the two must be row-for-row identical."""
    from fooddb import snapshot

    build_on(monkeypatch, day)
    rows = snapshot_rows()
    snapshot.build(full=True)
    assert snapshot_rows() == rows
    return rows


def test_an_incremental_build_without_a_change_keeps_every_row(monkeypatch):
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    ingest.run("t", "r1", [rec()])
    build_on(monkeypatch, "2026-10-01")
    before = snapshot_rows()
    assert assert_incremental_equals_full(monkeypatch) == before
    with engine().connect() as conn:
        assert conn.execute(text("select count(*) from snapshot_dirty")).scalar_one() == 0


def test_an_incremental_build_picks_up_a_new_observation_and_a_withdrawal(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [rec()])
    build_on(monkeypatch, "2026-10-01")
    ingest.run("t", "r2", [rec(observed_at=datetime(2026, 6, 1, tzinfo=UTC),
                               values={"ENERC_KCAL": 231.0})])  # PROCNT withdrawn, ENERC_KCAL moved
    assert_incremental_equals_full(monkeypatch)
    assert "PROCNT" not in product("fdc:1")["per_100"] and kcal("fdc:1") == 231


def test_an_incremental_build_picks_up_review_decisions_and_undo(monkeypatch):
    from fooddb import review

    ingest_typo()
    build_on(monkeypatch, "2026-10-01")
    obs = pending_id("ENERC_KCAL")
    review.decide(obs, "accept", "tester")
    assert_incremental_equals_full(monkeypatch, "2026-10-02")
    assert kcal("fdc:1") == 2290
    review.decide(pending_id("SUGAR"), "reject", "tester")
    assert_incremental_equals_full(monkeypatch, "2026-10-03")
    assert review.undo([obs], "tester") == 1
    assert_incremental_equals_full(monkeypatch, "2026-10-04")
    assert kcal("fdc:1") == 229  # pending again: the value a reviewer undid is not served


def test_an_incremental_build_rebuilds_both_sides_of_a_merge(monkeypatch):
    from fooddb import ingest, jobs

    ingest.run("t", "r1", [
        rec(id="fdc:1", name="Hummus, commercial", values=HUMMUS),
        rec(id="fdc:2", name="Hummus, commercial", observed_at=datetime(2026, 6, 1, tzinfo=UTC),
            values=MERGED_HUMMUS),
    ])
    survivor, merged_away = product("fdc:1")["id"], product("fdc:2")["id"]
    build_on(monkeypatch, "2026-10-01")
    jobs.match_products()
    rows = assert_incremental_equals_full(monkeypatch)
    assert not [r for r in rows if r["product_id"] == merged_away]  # its records serve the survivor
    assert {n: v["value"] for n, v in product("fdc:2")["per_100"].items()} == MERGED_HUMMUS


def test_an_incremental_build_rebuilds_both_sides_of_a_split(monkeypatch):
    survivor, merged_away = wrongly_merged_hummus()
    build_on(monkeypatch, "2026-10-01")
    assert split(survivor, ["fdc:2"]).status_code == 200
    assert_incremental_equals_full(monkeypatch)
    values = lambda pid: {n: v["value"] for n, v in client().get(f"/v1/foods/{pid}").json()["per_100"].items()}
    assert values(survivor) == HUMMUS and values(merged_away) == MERGED_HUMMUS


def test_an_incremental_build_picks_up_a_moved_or_deleted_record(monkeypatch):
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    ingest.run("t", "r1", [rec(id="fdc:1", name="Hummus, commercial", values=HUMMUS),
                           rec(id="fdc:2", name="Beans, snap, green, raw",
                               values={"ENERC_KCAL": 31.0, "CHOCDF": 7.0})])
    build_on(monkeypatch, "2026-10-01")
    with engine().begin() as conn:
        # A record moved to another product by hand, and one deleted with its observations.
        conn.execute(text("update food set product_id = (select product_id from food where id = 'fdc:1')"
                          " where id = 'fdc:2'"))
    assert_incremental_equals_full(monkeypatch)
    with engine().begin() as conn:
        conn.execute(text("delete from observation where food_id = 'fdc:2'"))
        conn.execute(text("delete from food where id = 'fdc:2'"))
    assert_incremental_equals_full(monkeypatch, "2026-10-03")
    assert product("fdc:1")["records"] == ["fdc:1"]


def test_an_incremental_build_drops_a_product_that_no_longer_resolves(monkeypatch):
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    ingest.run("t", "r1", [rec()])
    build_on(monkeypatch, "2026-10-01")
    with engine().begin() as conn:
        conn.execute(text("delete from observation where food_id = 'fdc:1'"))
        conn.execute(text("delete from food where id = 'fdc:1'"))
        conn.execute(text("delete from product"))
    rows = assert_incremental_equals_full(monkeypatch)
    assert rows == []  # no product, no rows: a stale row would survive a selective rebuild


def test_a_full_build_stays_available_and_runs_when_no_snapshot_exists(monkeypatch):
    from sqlalchemy import text

    from fooddb import ingest, snapshot
    from fooddb.db import engine

    ingest.run("t", "r1", [rec()])
    snapshot.build(full=True)  # no snapshot yet: the same thing either way
    assert kcal("fdc:1") == 229
    with engine().begin() as conn:  # a row a build would drop: --full rewrites everything
        conn.execute(text("insert into snapshot_value (scope, product_id, nutrient, value_per_100,"
                          " unit, basis, source, licence, observed_at)"
                          " values ('all', 999999, 'X', 1, 'g', '100g', 'x', 'x', now())"))
    snapshot.build(full=True)
    with engine().connect() as conn:
        assert conn.execute(text("select count(*) from snapshot_value where product_id = 999999")
                            ).scalar_one() == 0


def test_health_reports_stale_and_fresh_fetchers():
    from fooddb import health

    now = datetime.now(UTC)
    health.checked("off-delta", at=now - timedelta(hours=2))
    health.checked("fdc-foundation", at=now - timedelta(days=20))
    report = health.report(now=now)
    assert report["fetchers"]["off-delta"]["fresh"] is True
    assert report["fetchers"]["fdc-foundation"]["fresh"] is False
    assert report["fetchers"]["fdc-sr_legacy"]["fresh"] is False  # never checked
    assert report["fetchers"]["ciqual"]["fresh"] is False and "fdc-branded" not in report["fetchers"]
    assert report["fetchers"]["tfda"]["max_age_hours"] == 192
    assert report["fetchers"]["cofid"]["max_age_hours"] == 192
    assert report["fetchers"]["frida"]["max_age_hours"] == 192
    assert report["fetchers"]["bls"]["max_age_hours"] == 192
    assert report["fetchers"]["mext"]["max_age_hours"] == 192
    assert report["ok"] is False
    r = client().get("/healthz")
    assert r.status_code == 503 and "fetchers" in r.json()


def call(tool: str, **args):
    import anyio
    from mcp import Client

    from fooddb.api import mcp

    async def go():
        async with Client(mcp) as c:
            return await c.call_tool(tool, args)

    return anyio.run(go)


def test_mcp_tools_serve_the_api_reads_and_keep_off_layer_out_unless_asked():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(), rec(id="off:04006381333931", source="off", layer="off", licence="ODbL-1.0",
                                      gtin14="04006381333931", name="Hummus classic")])
    found = call("search_foods", q="hummus").structured_content["items"]
    assert [i["name"]["value"] for i in found] == ["Hummus, commercial"]
    assert found[0]["name"]["licence"] == "CC0-1.0"
    assert found[0]["per_100"]["ENERC_KCAL"]["licence"] == "CC0-1.0"

    core = call("get_product_by_barcode", barcode="4006381333931")
    assert core.is_error and "not found in core" in core.content[0].text
    item = call("get_product_by_barcode", barcode="4006381333931", include_off=True).structured_content["items"][0]
    assert item["per_100"]["ENERC_KCAL"]["licence"] == "ODbL-1.0"
    assert call("get_product_by_barcode", barcode="123").is_error

    p = call("get_record_product", record_id="fdc:1").structured_content
    assert call("get_food", product_id=p["id"]).structured_content["records"] == ["fdc:1"]
    assert call("get_food", product_id=999999).is_error
    assert call("search_foods", q="h").is_error
    assert "fetchers" in call("health_report").structured_content


class OneOffQueue:
    """pq's one-off order: highest priority first, then oldest. An upsert on a client_id moves the
    task to the back, as pq resets its run_at."""

    def __init__(self):
        self.tasks = {}

    def schedule(self, *args, **kwargs):
        pass

    def unschedule(self, *args, **kwargs):
        pass

    def upsert(self, fn, *, client_id, priority=50, max_runtime_seconds=None, **kwargs):  # 50 = Priority.NORMAL
        self.tasks.pop(client_id, None)
        self.tasks[client_id] = (priority, fn, kwargs)

    def drain(self) -> list[str]:
        ran = []
        while self.tasks:
            _, fn, kwargs = self.tasks.pop(max(self.tasks, key=lambda c: self.tasks[c][0]))
            fn(**kwargs)
            ran.append(fn.__name__)
        return ran


def test_first_boot_serves_off_values_without_a_manual_snapshot(monkeypatch):
    from fooddb import ingest, jobs
    from fooddb.fetchers import fdc, off

    q = OneOffQueue()
    monkeypatch.setattr(jobs, "queue", lambda: q)
    monkeypatch.setenv("FOODDB__BACKEND__GROUPS", "true")  # group_products follows match only while the switch is on
    monkeypatch.setattr(fdc, "fetch", lambda dataset, force=False: ingest.run(
        f"fdc-{dataset}", "r1", [rec(id=f"fdc:{dataset}")]))
    for name, table in jobs.TABLES.items():
        monkeypatch.setattr(table, "fetch", lambda force=False, name=name: ingest.run(
            name, "r1", [rec(id=f"{name}:1", source=name)]))
    deltas = iter(["d1", "d2"])

    def off_fetch(max_files=1):
        name = next(deltas)
        foods, obs = ingest.run(off.FETCHER, name, [rec(
            id="off:04006381333931", source="off", layer="off", licence="ODbL-1.0", gtin14="04006381333931",
            name="Chocolate hazelnut spread", values={"ENERC_KCAL": 539.0 if name == "d1" else 540.0})])
        return [(name, foods, obs)]

    monkeypatch.setattr(off, "fetch", off_fetch)

    jobs.schedule()
    # FDC Branded and Fineli are off by default; BLS, CIQUAL, CoFID, Frida, Matvaretabellen, MEXT and TFDA fill a fresh install.
    assert q.drain() == ["fetch_fdc", "fetch_fdc", "fetch_fdc", "fetch_table", "fetch_table", "fetch_table", "fetch_table",
                         "fetch_table", "fetch_table", "fetch_table", "match_products", "group_products", "load_mt_names", "build_snapshot"]
    jobs.fetch_off_deltas()  # the periodic delta: pq runs it after every one-off task
    assert q.drain() == ["match_products", "group_products", "build_snapshot"]
    kcal = product("off:04006381333931", "off")["per_100"]["ENERC_KCAL"]
    assert (kcal["value"], kcal["source"]) == (539, "off")

    jobs.fetch_off_deltas()  # later deltas wait for the nightly snapshot
    assert q.drain() == ["match_products", "group_products"]
    assert product("off:04006381333931", "off")["per_100"]["ENERC_KCAL"]["value"] == 539


def test_a_failed_weekly_fetch_is_tried_again_every_day_until_it_works(monkeypatch):
    """#257: the next weekly run is seven days off and /healthz allows eight, so one failed run turned it red
    for most of a week."""
    from fooddb import health, jobs
    from fooddb.fetchers import fdc

    q = OneOffQueue()
    monkeypatch.setattr(jobs, "queue", lambda: q)
    monday = datetime(2026, 12, 28, 3, tzinfo=UTC)  # the weekly run
    on = [n for n in jobs.weekly_fetches() if health.enabled(n)]
    assert set(on) == {n for n in health.watched() if n not in ("off-delta", "recipes", "snapshot")}
    for name in on:
        health.checked(name, monday + timedelta(minutes=5))
    health.checked("fdc-survey", monday - timedelta(days=7) + timedelta(minutes=5))  # this week's run failed
    health.checked("bls", monday - timedelta(days=7) + timedelta(minutes=5))

    jobs.retry_failed_weekly(monday + timedelta(hours=12))
    assert q.tasks == {"retry-fdc-survey": (50, jobs.fetch_fdc, {"dataset": "survey"}),
                       "retry-bls": (50, jobs.fetch_table, {"source": "bls"})}

    # One works, the other fails again: only that one is due the next day, and still before the next weekly run.
    q.tasks.clear()
    health.checked("bls", monday + timedelta(hours=12, minutes=5))
    for later in (timedelta(days=1, hours=12), timedelta(days=7, minutes=-1)):
        jobs.retry_failed_weekly(monday + later)
        assert list(q.tasks) == ["retry-fdc-survey"]

    # A source that is off is never fetched, though it has no check at all.
    assert "fineli" in jobs.weekly_fetches() and not health.enabled("fineli")
    health.checked("fdc-survey", monday + timedelta(days=2))
    q.tasks.clear()
    jobs.retry_failed_weekly(monday + timedelta(days=2, hours=12))
    assert q.tasks == {}
    assert set(fdc.DATASETS) <= {n.removeprefix("fdc-") for n in jobs.weekly_fetches()}


def test_the_retry_of_weekly_fetches_runs_once_a_day(monkeypatch):
    from fooddb import jobs

    class Recording(OneOffQueue):
        crons = {}

        def schedule(self, fn, *, cron=None, **kwargs):
            self.crons[fn.__name__] = cron

    q = Recording()
    monkeypatch.setattr(jobs, "queue", lambda: q)
    jobs.schedule()
    assert q.crons["retry_failed_weekly"] == "0 15 * * *"


def test_a_worker_boot_retries_a_fetch_the_last_worker_died_on():
    """#110: a deploy recreate SIGKILLs the worker mid-run and the pq row stays RUNNING; without the
    boot reap the next schedule() would only park on it and the bootstrap fetch would never run.
    The real queue here: the same rows the incidents left (fdc-survey 16 Oct, names mt 18 Oct)."""
    from sqlalchemy import text

    from fooddb import ingest, jobs
    from fooddb.db import engine

    with engine().begin() as conn:
        conn.execute(text("delete from pq_tasks"))
        conn.execute(text("insert into fetch_run (fetcher, ref, status) values ('fdc-survey', 'r1', 'running')"))
        conn.execute(text("insert into pq_tasks (client_id, name, payload, priority, status, run_at, attempts, started_at) "
                          "values ('bootstrap-fdc-survey', 'fooddb.jobs:fetch_fdc', "
                          """'{"args": [], "kwargs": {"dataset": "survey"}}', 50, 'RUNNING', now(), 1, now())"""))
        # An upsert that parked while its row ran is re-queued with the parked version, not failed.
        conn.execute(text("insert into pq_tasks (client_id, name, payload, priority, status, run_at, attempts, started_at, requeue) "
                          "values ('bootstrap-names-mt', 'fooddb.jobs:load_mt_names', '{\"args\": [], \"kwargs\": {}}', 0, "
                          """'RUNNING', now(), 1, now(), '{"name": "fooddb.jobs:load_mt_names", "payload": {"args": [], "kwargs": {}}, """
                          """"priority": 0, "run_at": "2026-10-18T00:00:00+00:00", "max_runtime_seconds": null}'::jsonb)"""))
    assert jobs.reap_orphans() == 2
    assert ingest.fail_abandoned() == 1
    jobs.schedule()  # what cli.worker() runs next: the upsert lands on the closed row as a re-queue
    with engine().connect() as conn:
        tasks = {r.client_id: r for r in conn.execute(
            text("select client_id, status, error, attempts from pq_tasks where client_id like 'bootstrap%'")).mappings()}
        [run] = conn.execute(text("select status, error from fetch_run where fetcher = 'fdc-survey'")).mappings()
    assert (tasks["bootstrap-fdc-survey"]["status"], tasks["bootstrap-fdc-survey"]["attempts"]) == ("PENDING", 0)
    assert tasks["bootstrap-fdc-survey"]["error"] is None
    assert tasks["bootstrap-names-mt"]["status"] == "PENDING"
    assert run["status"] == "failed" and "abandoned" in run["error"]
    with engine().begin() as conn:  # leave the shared tables as a fresh database has them
        conn.execute(text("delete from pq_tasks"))
        conn.execute(text("delete from pq_periodic"))


TYPO = HUMMUS | {"ENERC_KCAL": 2290.0, "SUGAR": 20.0, "FIBTG": 6.0}  # 10x kcal, sugars over carbs, new fibre


def ingest_typo() -> None:
    from fooddb import ingest

    ingest.run("t", "good", [rec(values=HUMMUS)])
    ingest.run("t", "typo", [rec(observed_at=datetime(2026, 6, 1, tzinfo=UTC), values=TYPO)])


def pending_id(nutrient: str) -> int:
    from fooddb import review

    return next(v["observation_id"] for i in review.queue() for v in i["pending"] if v["nutrient"] == nutrient)


def test_a_failing_check_holds_back_only_the_fields_it_implicates():
    from fooddb import review

    ingest_typo()
    [item] = review.queue()
    assert item["record"] == "fdc:1" and item["product_id"] == product("fdc:1")["id"]
    assert {v["nutrient"]: v["value"] for v in item["pending"]} == {"ENERC_KCAL": 2290, "SUGAR": 20}
    assert {"energy-mismatch", "sugars-over-carbs"} <= set(item["checks"])
    assert item["served"]["ENERC_KCAL"]["value"] == 229
    per_100 = product("fdc:1")["per_100"]
    assert (per_100["ENERC_KCAL"]["value"], per_100["FIBTG"]["value"]) == (229, 6)  # fibre passed: served
    assert "SUGAR" not in per_100


def test_a_wine_with_its_alcohol_is_served_and_a_mislabelled_one_waits_for_review():
    from fooddb import ingest, review

    wine = {"ENERC_KCAL": 70, "PROCNT": 0.1, "FAT": 0, "CHOCDF": 2.6, "ALC": 9.5}
    ingest.run("t", "wines", [rec(id="frida:164", source="frida", values=wine, categories=["frida:112"]),
                               rec(id="frida:165", source="frida", values=wine | {"ENERC_KCAL": 400})])
    assert review.queue()[0]["record"] == "frida:165" and len(review.queue()) == 1
    assert {v["nutrient"] for v in review.queue()[0]["pending"]} == {"ENERC_KCAL", "PROCNT", "FAT", "CHOCDF", "ALC"}
    served = product("frida:164")["per_100"]
    assert (served["ALC"]["value"], served["ENERC_KCAL"]["value"]) == (9.5, 70)


def test_an_accepted_value_is_served_from_the_next_snapshot(monkeypatch):
    from fooddb import review

    ingest_typo()
    build_on(monkeypatch, "2026-10-01")
    obs = pending_id("ENERC_KCAL")
    r = client(key("review")).post(f"/v1/review/{obs}", json={"decision": "accept", "by": "tester", "note": "label says so"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["status"], d["reviewed_by"], d["review_note"]) == ("accepted", "tester (key test-review)",
                                                               "label says so")
    assert d["reviewed_at"]
    assert kcal("fdc:1") == 229  # the snapshot holds until the next build
    build_on(monkeypatch, "2026-10-02")
    assert kcal("fdc:1") == 2290
    assert [v["nutrient"] for i in review.queue() for v in i["pending"]] == ["SUGAR"]


def test_a_rejected_value_is_never_served(monkeypatch):
    from fooddb import ingest

    ingest_typo()
    obs = pending_id("ENERC_KCAL")
    c = client(key("review"))
    assert c.post(f"/v1/review/{obs}", json={"decision": "reject", "by": "tester"}).json()["status"] == "rejected"
    # The source sends the same typo again: it is not stored again, so it does not come back for review.
    ingest.run("t", "typo-again", [rec(observed_at=datetime(2026, 7, 1, tzinfo=UTC), values=TYPO)])
    build_on(monkeypatch, "2026-10-01")
    assert kcal("fdc:1") == 229
    assert c.get("/v1/review").json()["items"][0]["pending"][0]["nutrient"] == "SUGAR"


def test_review_decisions_are_final_and_validated():
    ingest_typo()
    obs = pending_id("ENERC_KCAL")
    c = client(key("review"))
    assert c.post(f"/v1/review/{obs}", json={"decision": "maybe", "by": "tester"}).status_code == 422
    assert c.post(f"/v1/review/{obs}", json={"decision": "accept"}).status_code == 422  # who decided is required
    assert c.post(f"/v1/review/{obs}", json={"decision": "accept", "by": "tester"}).status_code == 200
    assert c.post(f"/v1/review/{obs}", json={"decision": "reject", "by": "tester"}).status_code == 409
    assert c.post("/v1/review/999999", json={"decision": "accept", "by": "tester"}).status_code == 404


def test_the_review_queue_filters_pages_and_details_for_agents():
    ingest_typo()
    c = client(key("review"))
    [item] = c.get("/v1/review").json()["items"]
    assert "why" not in item and "values" not in item  # detail is opt-in
    assert c.get("/v1/review", params={"source": "recipe"}).json() == {"items": []}
    assert c.get("/v1/review", params={"check": "negative-value"}).json() == {"items": []}
    assert c.get("/v1/review", params={"offset": 1}).json() == {"items": []}
    [item] = c.get("/v1/review", params={"source": "fdc", "check": "sugars-over-carbs",
                                        "detail": "true", "limit": 5}).json()["items"]
    assert item["record"] == "fdc:1" and "sugars-over-carbs" in item["why"]
    assert any(v["nutrient"] == "SUGAR" and v["status"] == "pending" for v in item["values"])


def test_review_facets_count_the_queue_per_check_and_source():
    ingest_typo()
    assert client().get("/v1/review/facets").status_code == 401
    c = client(key("review"))
    f = c.get("/v1/review/facets").json()
    assert f["total"] == 1 and f["sources"] == {"fdc": 1}
    assert all(f["checks"][k] == 1 for k in ("energy-mismatch", "sugars-over-carbs"))
    assert c.get("/v1/review/facets", params={"source": "recipe"}).json()["total"] == 0
    f = c.get("/v1/review/facets", params={"check": "sugars-over-carbs"}).json()
    assert f["total"] == 1 and f["sources"] == {"fdc": 1}  # a check filter still counts all its sources


def test_a_decision_under_another_name_records_the_key_name_too():
    ingest_typo()
    obs = pending_id("SUGAR")
    r = client(key("review", name="agent-1")).post(f"/v1/review/{obs}",
                                                 json={"decision": "accept", "by": "kirill"})
    assert r.status_code == 200 and r.json()["reviewed_by"] == "kirill (key agent-1)"
    obs = pending_id("ENERC_KCAL")
    r = client(key("review", name="agent-2")).post(f"/v1/review/{obs}",
                                                  json={"decision": "reject", "by": "agent-2"})
    assert r.json()["reviewed_by"] == "agent-2"  # by names the key: stored once


def test_mcp_review_queue_filters_and_details_like_the_api():
    ingest_typo()
    assert call("review_queue", source="recipe").structured_content["items"] == []
    [item] = call("review_queue", source="fdc", check="sugars-over-carbs",
                  detail=True).structured_content["items"]
    assert "sugars-over-carbs" in item["why"] and item["values"]
    assert call("review_queue", offset=1).structured_content["items"] == []


def test_mcp_agents_work_the_same_review_queue():
    ingest_typo()
    [item] = call("review_queue").structured_content["items"]
    sugar = next(v["observation_id"] for v in item["pending"] if v["nutrient"] == "SUGAR")
    assert call("decide_review", observation_id=sugar, decision="reject", by="agent").structured_content["status"] == "rejected"
    assert call("decide_review", observation_id=sugar, decision="accept", by="agent").is_error
    assert [v["nutrient"] for v in call("review_queue").structured_content["items"][0]["pending"]] == ["ENERC_KCAL"]


def test_admin_lists_pending_values_and_accepts_them():
    from sqlalchemy import text

    from fooddb.db import engine

    ingest_typo()
    obs = pending_id("ENERC_KCAL")
    c = client()
    assert c.post("/admin/login", data={"username": "", "password": key("admin", name="kirill")},
                  follow_redirects=False).status_code == 302
    page = c.get("/admin/observation/list")
    assert page.status_code == 200 and "2290" in page.text and "FIBTG" not in page.text
    assert c.get(f"/admin/observation/action/accept?pks={obs}", follow_redirects=False).status_code == 302
    with engine().connect() as conn:
        row = conn.execute(text("select status, reviewed_by from observation where id = :id"), {"id": obs}).one()
    assert tuple(row) == ("accepted", "kirill")


BISCUITS = {"PROCNT": 7.8, "CHOAVL": 76.0, "FAT": 11.0, "FIBTG": 2.0, "ENERC_KCAL": 700.8, "ENERC_KJ": 1847.6,
            "SUGAR": 23.0, "FASAT": 1.7, "NA": 15.6}


def ingest_biscuits(**kw) -> None:
    from fooddb import ingest

    code = "08002330009380"
    ingest.run("t", "off", [rec(id=f"off:{code}", source="off", layer="off", licence="ODbL-1.0", gtin14=code,
                                name="Biscotti Petit", brand="Esselunga", values=BISCUITS, **kw)])


def admin_client():
    c = client()
    assert c.post("/admin/login", data={"username": "", "password": key("admin", name="kirill")},
                  follow_redirects=False).status_code == 302
    return c


def test_the_review_page_explains_an_energy_mismatch_with_the_numbers_and_shows_accepted_values():
    ingest_biscuits()
    page = admin_client().get("/admin/review")
    assert page.status_code == 200, page.text
    text = page.text
    assert "Biscotti Petit" in text and "Esselunga" in text and "off:08002330009380" in text
    assert "https://world.openfoodfacts.org/product/8002330009380" in text and 'target="_blank"' in text
    assert "macros give 438 kcal by Atwater" in text and "declared 700.8 kcal" in text and "kJ/4.184 gives 442 kcal" in text
    for nutrient in ("ENERC_KJ", "SUGAR", "FASAT", "NA"):  # accepted values sit next to the pending ones
        assert re.search(rf"<td>{nutrient}</td>.*?accepted", text, re.S), nutrient
    assert len(re.findall(r"Accept all \d+<", text)) == 1 and "pks=" in text
    assert "ENERC_KCAL" in text and ">pending<" in text


def test_atwater_is_one_function_for_the_check_and_its_explanation():
    from fooddb import checks

    assert round(checks.atwater(BISCUITS)) == 438
    assert checks.atwater({"PROCNT": 1.0}) is None
    assert "ENERC_KCAL" in checks.flags(BISCUITS)["energy-mismatch"]
    assert checks.explain("sugars-over-carbs", {"SUGAR": 12.0, "CHOCDF": 10.0}) == "sugars 12 g are over carbohydrate 10 g"
    assert checks.explain("negative-value", {}, {"FAT", "NA"}) == "implicates FAT, NA"


def test_the_review_page_filters_by_check_and_source_and_pages(monkeypatch):
    from fooddb import ingest, review

    ingest_biscuits()
    ingest.run("t", "fdc", [rec(id="fdc:7", values={"ENERC_KCAL": 229.0, "SUGAR": 20.0, "CHOCDF": 9.0})])
    facets = review.facets()
    assert facets["total"] == 2 and facets["checks"] == {"energy-mismatch": 1, "sugars-over-carbs": 1}
    assert facets["sources"] == {"fdc": 1, "off": 1}
    assert review.facets(check="energy-mismatch")["sources"] == {"off": 1}
    c = admin_client()
    both = c.get("/admin/review").text
    assert "Biscotti Petit" in both and "Hummus, commercial" in both
    only = c.get("/admin/review", params={"check": "sugars-over-carbs"}).text
    assert "Hummus, commercial" in only and "Biscotti Petit" not in only
    assert "energy-mismatch (1)" in only and "sugars-over-carbs (1)" in only
    only = c.get("/admin/review", params={"source": "off"}).text
    assert "Biscotti Petit" in only and "Hummus, commercial" not in only
    assert "Biscotti Petit" not in c.get("/admin/review", params={"check": "sugars-over-carbs", "source": "off"}).text
    monkeypatch.setattr("fooddb.admin.PAGE_SIZE", 1)
    first = c.get("/admin/review").text
    assert "Records 1–1 of 2" in first and "?offset=1" in first and "Previous" not in first
    second = c.get("/admin/review", params={"offset": 1}).text
    assert "Records 2–2 of 2" in second and "Previous" in second and "Next" not in second
    assert ("Biscotti Petit" in first) != ("Biscotti Petit" in second)
    assert c.get("/admin/review", params={"offset": "junk", "check": "nope"}).status_code == 200


def test_a_decision_from_the_review_page_returns_to_it_and_refuses_an_unsafe_next():
    from urllib.parse import quote

    from fooddb import review

    ingest_biscuits()
    c = admin_client()
    pks = [v["observation_id"] for v in review.queue()[0]["pending"]]
    back = "/admin/review?check=energy-mismatch&offset=0"
    assert "&next=" + quote(back, safe="/") in c.get(back).text
    r = c.get(f"/admin/observation/action/reject?pks={pks[0]}&next={quote(back, safe='')}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == back
    r = c.get(f"/admin/observation/action/accept?pks={','.join(map(str, pks[1:]))}&next={quote(back, safe='')}",
              follow_redirects=False)
    assert r.headers["location"] == back and review.queue() == []
    for bad in ("https://evil.example/admin/review", "//evil.example/admin/review", "/elsewhere", "/admin/../v1/review",
                "/administrator", "\\\\evil.example", "javascript:alert(1)", ""):
        r = c.get(f"/admin/observation/action/accept?pks=0&next={quote(bad, safe='')}", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].endswith("/admin/observation/list"), bad


def test_the_queue_is_unchanged_for_callers_that_ask_for_nothing_new():
    from fooddb import review

    ingest_typo()
    [item] = review.queue()
    assert set(item) == {"record", "product_id", "layer", "name", "source", "photo", "checks", "pending", "served"}
    assert set(item["pending"][0]) == {"observation_id", "nutrient", "unit", "basis", "value", "observed_at"}
    assert review.queue(100, ("%",)) == review.queue() == review.queue(100, ("fdc:%",)) != review.queue(offset=1)
    [detailed] = review.queue(detail=True)
    assert {k: v for k, v in detailed.items() if k not in ("brand", "category", "images", "values", "why")} == item
    assert {(v["nutrient"], v["status"]) for v in detailed["values"]} >= {("ENERC_KCAL", "pending"), ("FIBTG", "accepted")}
    assert "macros give" in detailed["why"]["energy-mismatch"] and "2290" in detailed["why"]["energy-mismatch"]


def merge(*record_ids: str) -> None:
    """Put records in one product the way the match job does: the lowest product id survives."""
    from sqlalchemy import text

    from fooddb.db import engine

    with engine().begin() as conn:
        pids = sorted(set(conn.execute(text("select product_id from food where id = any(:ids)"),
                                       {"ids": list(record_ids)}).scalars()))
        conn.execute(text("update food set product_id = :s where product_id = any(:o)"), {"s": pids[0], "o": pids[1:]})
        conn.execute(text("update product set merged_into = :s where id = any(:o)"), {"s": pids[0], "o": pids[1:]})


def served(record_id: str, include: str | None = None) -> tuple[float, str]:
    v = product(record_id, include)["per_100"]["ENERC_KCAL"]
    return v["value"], v["source"]


def kcal_record(id: str, source: str, value: float, year: int):
    return rec(id=id, source=source, layer="off" if source == "off" else "core",
               licence="ODbL-1.0" if source == "off" else "CC0-1.0",
               observed_at=datetime(year, 1, 1, tzinfo=UTC), values={"ENERC_KCAL": value})


def test_a_crowd_value_much_newer_than_a_table_value_wins(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [
        kcal_record("fdc:1", "fdc", 229.0, 2018), kcal_record("off:1", "off", 260.0, 2026),  # 8 years apart
        kcal_record("fdc:2", "fdc", 229.0, 2025), kcal_record("off:2", "off", 260.0, 2026),  # 1 year apart
    ])
    merge("fdc:1", "off:1")
    merge("fdc:2", "off:2")
    for build in (False, True):
        if build:
            build_on(monkeypatch, "2026-10-01")
        assert served("fdc:1", "off") == (260, "off")
        assert served("fdc:2", "off") == (229, "fdc")  # within the window, rank wins
        assert served("fdc:1") == (229, "fdc")  # the core scope has no crowd value


def test_sources_that_agree_outvote_a_lone_outlier_of_higher_rank(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [
        kcal_record("label:1", "label", 300.0, 2026),
        kcal_record("fdc:1", "fdc", 229.0, 2026),
        kcal_record("off:1", "off", 233.0, 2026),  # within 5% of fdc:1
        kcal_record("fdc:2", "fdc", 229.0, 2026),
        kcal_record("off:2", "off", 300.0, 2026),
        kcal_record("off:3", "off", 301.0, 2026),  # two records of one source are one vote
    ])
    merge("label:1", "fdc:1", "off:1")
    merge("fdc:2", "off:2", "off:3")
    for build in (False, True):
        if build:
            build_on(monkeypatch, "2026-10-01")
        assert served("fdc:1", "off") == (229, "fdc")  # fdc and off agree; the label read is alone
        assert served("fdc:1") == (300, "label")  # core only: no agreement, rank wins
        assert served("fdc:2", "off") == (229, "fdc")


def test_agreement_counts_only_values_of_the_same_nutrient_code(monkeypatch):
    from fooddb import ingest

    def carbs(id, source, code, value):
        return rec(id=id, source=source, layer="off" if source == "off" else "core",
                   licence="ODbL-1.0" if source == "off" else "CC0-1.0", values={code: value})

    ingest.run("t", "r1", [
        carbs("label:1", "label", "CHOCDF", 20.0),
        carbs("fdc:1", "fdc", "CHOCDF", 14.9),
        carbs("off:1", "off", "CHOAVL", 14.9),  # same number, other quantity: no vote for fdc:1
    ])
    merge("label:1", "fdc:1", "off:1")
    for build in (False, True):
        if build:
            build_on(monkeypatch, "2026-10-01")
        per_100 = product("fdc:1", "off")["per_100"]
        assert (per_100["CHOCDF"]["value"], per_100["CHOCDF"]["source"]) == (20, "label")
        assert (per_100["CHOAVL"]["value"], per_100["CHOAVL"]["source"]) == (14.9, "off")


def test_an_off_delta_files_label_carbohydrate_under_its_market_code(tmp_path):
    import gzip
    import json

    from fooddb.fetchers import off

    def load(ref, modified, countries):
        path = tmp_path / f"{ref}.jsonl.gz"
        with gzip.open(path, "wt") as f:
            f.write(json.dumps({"code": "4006381333931", "product_name": "Hummus", "last_modified_t": modified,
                                "countries_tags": countries, "nutriments": {
                                    "energy-kj_100g": 958, "carbohydrates_100g": 9.0, "fiber_100g": 6.0}}))
        off.load(path, fetcher="off-test", ref=ref)
        return product("off:04006381333931", "off")["per_100"]

    per_100 = load("d1", 1790000000, ["en:germany"])
    assert per_100["CHOAVL"]["value"] == 9 and "CHOCDF" not in per_100
    assert (per_100["ENERC_KJ"]["value"], per_100["ENERC_KJ"]["unit"]) == (958, "kJ")
    assert round(per_100["ENERC_KCAL"]["value"]) == 229
    per_100 = load("d2", 1790000100, ["en:united-states"])  # a newer edit moves it to the US market
    assert per_100["CHOCDF"]["value"] == 9 and "CHOAVL" not in per_100  # the old code is withdrawn


def test_a_reload_of_an_unedited_off_product_serves_only_the_new_carbohydrate_code(tmp_path):
    import gzip
    import json

    from fooddb.fetchers import off

    def load(ref, countries):
        path = tmp_path / f"{ref}.jsonl.gz"
        with gzip.open(path, "wt") as f:
            f.write(json.dumps({"code": "4006381333931", "product_name": "Hummus", "last_modified_t": 1790000000,
                                "countries_tags": countries, "nutriments": {"carbohydrates_100g": 9.0}}))
        off.load(path, fetcher="off-test", ref=ref)
        return product("off:04006381333931", "off")["per_100"]

    assert load("old-parser", ["en:united-states"]).keys() == {"CHOCDF"}
    assert load("new-parser", ["en:germany"]).keys() == {"CHOAVL"}  # same last_modified_t: the old code is withdrawn


def test_a_merge_after_a_snapshot_picks_across_the_merged_values_by_the_same_rule(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [kcal_record("fdc:1", "fdc", 229.0, 2018), kcal_record("off:1", "off", 260.0, 2026)])
    build_on(monkeypatch, "2026-10-01")
    assert served("fdc:1", "off") == (229, "fdc")  # separate products at build time
    merge("fdc:1", "off:1")
    assert served("fdc:1", "off") == served("off:1", "off") == (260, "off")


def label_record(id: str, value: float, month: int, approved: bool = False):
    r = rec(id=id, source="label", licence="LicenseRef-fooddb",
            observed_at=datetime(2026, month, 1, tzinfo=UTC), values={"ENERC_KCAL": value})
    return r, approved


def ingest_labels(*labels) -> None:
    """Ingest label reads (accepted by the checks); an approved one also carries a reviewer."""
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    ingest.run("t", "labels", [r for r, _ in labels])
    with engine().begin() as conn:
        for r, approved in labels:
            if approved:
                conn.execute(text("update observation set reviewed_by = 'tester', reviewed_at = now() where food_id = :f"),
                             {"f": r.id})


def agreeing_tables(*ids: str) -> list:
    return [kcal_record(i, s, 229.0, y) for i, s, y in zip(ids, ("fdc", "ciqual"), (2026, 2025), strict=True)]


def test_an_approved_label_read_beats_two_agreeing_sources(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", agreeing_tables("fdc:1", "ciqual:1"))
    ingest_labels(label_record("label:aa", 260.0, 1, True))
    merge("fdc:1", "ciqual:1", "label:aa")
    assert served("fdc:1") == (260, "label")


def test_an_auto_accepted_label_read_gets_no_override():
    from fooddb import ingest

    ingest.run("t", "r1", agreeing_tables("fdc:1", "ciqual:1"))
    ingest_labels(label_record("label:aa", 260.0, 1))
    merge("fdc:1", "ciqual:1", "label:aa")
    assert served("fdc:1") == (229, "fdc")  # agreement still outvotes a lone label read


def test_a_rejected_or_pending_label_read_never_wins():
    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine

    ingest.run("t", "r1", agreeing_tables("fdc:1", "ciqual:1"))
    ingest_labels(label_record("label:aa", 260.0, 1), label_record("label:bb", 270.0, 2))
    with engine().begin() as conn:
        conn.execute(text("update observation set status = 'rejected', reviewed_by = 'tester' where food_id = 'label:aa'"))
        conn.execute(text("update observation set status = 'pending', reviewed_by = 'tester' where food_id = 'label:bb'"))
    merge("fdc:1", "ciqual:1", "label:aa", "label:bb")
    assert served("fdc:1") == (229, "fdc")


def test_the_newest_of_several_approved_label_reads_wins():
    from fooddb import ingest

    ingest.run("t", "r1", agreeing_tables("fdc:1", "ciqual:1"))
    ingest_labels(label_record("label:aa", 250.0, 3, True), label_record("label:bb", 260.0, 5, True),
                  label_record("label:cc", 270.0, 4, True))
    merge("fdc:1", "ciqual:1", "label:aa", "label:bb", "label:cc")
    assert served("fdc:1") == (260, "label")


def test_an_approved_label_read_wins_in_the_snapshot_and_after_a_merge(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", agreeing_tables("fdc:1", "ciqual:1"))
    ingest_labels(label_record("label:aa", 260.0, 1, True))
    merge("fdc:1", "ciqual:1")
    build_on(monkeypatch, "2026-10-01")
    assert served("fdc:1") == (229, "fdc")  # the label record is a separate product here
    merge("fdc:1", "label:aa")
    assert served("fdc:1") == served("label:aa") == (260, "label")  # merge-follow keeps the override
    build_on(monkeypatch, "2026-10-02")
    assert served("fdc:1") == (260, "label")


def log_rows(kind: str) -> list[dict]:
    from sqlalchemy import text

    from fooddb.db import engine

    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text("select * from merge_log where kind = :k order by id"),
                                              {"k": kind}).mappings()]


MERGED_HUMMUS = HUMMUS | {"ENERC_KCAL": 233.0, "FIBTG": 6.0}


def wrongly_merged_hummus() -> tuple[int, int]:
    """Two hummus records that matching merges; the test then calls the merge wrong."""
    from fooddb import ingest, jobs

    ingest.run("t", "r1", [
        rec(id="fdc:1", name="Hummus, commercial", values=HUMMUS),
        rec(id="fdc:2", name="Hummus, commercial", observed_at=datetime(2026, 6, 1, tzinfo=UTC), values=MERGED_HUMMUS),
    ])
    survivor, merged_away = product("fdc:1")["id"], product("fdc:2")["id"]
    jobs.match_products()
    assert product("fdc:2")["id"] == survivor
    return survivor, merged_away


def split(pid: int, food_ids: list[str], **body):
    import uuid

    reviewer = client(key("review", name=f"reviewer-{uuid.uuid4().hex[:8]}"))
    return reviewer.post(f"/v1/products/{pid}/split", json={"food_ids": food_ids, "by": "tester"} | body)


def test_matching_logs_each_merge_with_its_probability_and_the_records_it_moved():
    survivor, merged_away = wrongly_merged_hummus()
    [row] = log_rows("merge")
    assert (row["from_product"], row["into_product"], row["food_ids"]) == (merged_away, survivor, ["fdc:2"])
    assert row["threshold"] == 0.95 and 0.95 <= row["probability"] <= 1


def test_a_split_undoes_a_wrong_merge_and_matching_never_joins_the_records_again():
    from fooddb import jobs

    survivor, merged_away = wrongly_merged_hummus()
    r = split(survivor, ["fdc:2"], note="two recipes")
    assert r.status_code == 200, r.text
    assert (r.json()["split_into"], r.json()["restored"]) == (merged_away, True)
    # The merged-away id is its own product again, so old links to it work again.
    assert client().get(f"/v1/foods/{merged_away}").json()["records"] == ["fdc:2"]
    assert client().get(f"/v1/foods/{survivor}").json()["records"] == ["fdc:1"]
    [row] = log_rows("split")
    assert (row["from_product"], row["into_product"], row["food_ids"], row["by"], row["note"]) == (
        survivor, merged_away, ["fdc:2"], "tester", "two recipes")
    jobs.match_products()
    assert product("fdc:1")["id"] == survivor and product("fdc:2")["id"] == merged_away
    assert len(log_rows("merge")) == 1


def test_a_split_without_a_logged_merge_makes_a_new_product():
    from fooddb import ingest

    ingest.run("t", "r1", [rec(id="fdc:1"), rec(id="fdc:2"), rec(id="fdc:3")])
    merge("fdc:1", "fdc:2", "fdc:3")  # merged before the log existed
    r = split(product("fdc:1")["id"], ["fdc:2", "fdc:3"])
    assert r.status_code == 200, r.text
    assert r.json()["split_into"] > 3 and not r.json()["restored"]
    p = product("fdc:3")
    assert (p["id"], sorted(p["records"])) == (r.json()["split_into"], ["fdc:2", "fdc:3"])


def test_a_split_is_validated():
    survivor, merged_away = wrongly_merged_hummus()
    assert split(999999, ["fdc:2"]).status_code == 404
    assert split(merged_away, ["fdc:2"]).status_code == 409  # split the product it answers as
    assert split(survivor, ["fdc:3"]).status_code == 422  # not a record of this product
    assert split(survivor, ["fdc:1", "fdc:2"]).status_code == 422  # a split leaves at least one record
    assert split(survivor, []).status_code == 422
    assert split(survivor, ["fdc:2"], by="").status_code == 422  # who decided is required


def test_matching_never_puts_a_cannot_link_pair_in_one_product():
    from sqlalchemy import text

    from fooddb import ingest, jobs
    from fooddb.db import engine

    ingest.run("t", "r1", [rec(id=f"fdc:{i}", name="Hummus, commercial", values=HUMMUS) for i in (1, 2, 3)])
    with engine().begin() as conn:
        conn.execute(text("insert into cannot_link (food_a, food_b, by) values ('fdc:1', 'fdc:3', 'tester')"))
    jobs.match_products()
    assert product("fdc:1")["id"] != product("fdc:3")["id"]
    assert product("fdc:2")["id"] in (product("fdc:1")["id"], product("fdc:3")["id"])


def test_a_split_changes_the_next_build_and_the_current_snapshot_keeps_its_values(monkeypatch):
    survivor, merged_away = wrongly_merged_hummus()
    build_on(monkeypatch, "2026-10-01")

    def values(pid):
        return {n: v["value"] for n, v in client().get(f"/v1/foods/{pid}").json()["per_100"].items()}

    assert values(survivor) == MERGED_HUMMUS
    assert split(survivor, ["fdc:2"]).status_code == 200
    assert values(survivor) == MERGED_HUMMUS  # records and names are live; values follow the next build
    build_on(monkeypatch, "2026-10-02")
    assert values(survivor) == HUMMUS and values(merged_away) == MERGED_HUMMUS


def test_mcp_agents_split_like_the_api():
    survivor, merged_away = wrongly_merged_hummus()
    assert call("split_product", product_id=survivor, food_ids=["fdc:9"], by="agent").is_error
    out = call("split_product", product_id=survivor, food_ids=["fdc:2"], by="agent").structured_content
    assert out["split_into"] == merged_away


def test_admin_lists_the_merge_log_and_splits_a_merge():
    survivor, merged_away = wrongly_merged_hummus()
    [row] = log_rows("merge")
    c = client()
    assert c.post("/admin/login", data={"username": "", "password": key("admin", name="kirill")},
                  follow_redirects=False).status_code == 302
    page = c.get("/admin/merge-log/list")
    assert page.status_code == 200 and "fdc:2" in page.text
    assert c.get(f"/admin/merge-log/action/split?pks={row['id']}", follow_redirects=False).status_code == 302
    assert product("fdc:2")["id"] == merged_away
    assert log_rows("split")[0]["by"] == "kirill"


def test_match_train_saves_a_model_that_matching_then_uses(tmp_path, monkeypatch):
    import json

    from typer.testing import CliRunner

    from fooddb import ingest, jobs
    from fooddb.cli import app

    beans = {"ENERC_KCAL": 31.0, "PROCNT": 1.8, "FAT": 0.2, "CHOCDF": 7.0}
    ingest.run("t", "r1", [
        rec(id="fdc:1", name="Hummus, commercial", values=HUMMUS),
        rec(id="fdc:2", name="Hummus, commercial", values=HUMMUS | {"ENERC_KCAL": 233.0}),
        rec(id="fdc:3", name="Beans, snap, green, raw", values=beans),
        rec(id="fdc:4", name="Beans, snap, yellow, raw", values=beans),
        rec(id="fdc:9", gtin14="04006381333931", name="ACME, HUMMUS CLASSIC", brand="Acme", values=HUMMUS),
        rec(id="off:04006381333931", source="off", layer="off", licence="ODbL-1.0", gtin14="04006381333931",
            name="Hummus Classic", brand="Acme", values=HUMMUS | {"ENERC_KCAL": 240.0}),
    ])
    path = tmp_path / "model.json"
    monkeypatch.setenv("FOODDB__BACKEND__MATCH_MODEL", str(path))
    r = CliRunner().invoke(app, ["match", "train"])
    assert r.exit_code == 0, r.output
    model = json.loads(path.read_text())
    assert {c["output_column_name"] for c in model["comparisons"]} == {"gtin14", "name_words", "brand", "nutrients"}
    # Matching reads the saved model: one that calls every pair unlikely merges nothing.
    model["probability_two_random_records_match"] = 1e-12
    path.write_text(json.dumps(model))
    jobs.match_products()
    assert product("fdc:1")["id"] != product("fdc:2")["id"]
    monkeypatch.setenv("FOODDB__BACKEND__MATCH_MODEL", str(tmp_path / "absent.json"))  # no model yet: hand-set weights
    jobs.match_products()
    assert product("fdc:1")["id"] == product("fdc:2")["id"]


def test_a_national_table_is_served_with_its_licence_and_attribution():
    from pathlib import Path

    from fooddb import ingest
    from fooddb.fetchers import ciqual

    xlsx = Path(__file__).parent / "fixtures" / "ciqual.xlsx"
    assert ingest.run(ciqual.FETCHER, "t", ciqual.records(xlsx, datetime(2025, 11, 3, tzinfo=UTC)))[0] == 3
    p = product("ciqual:24999")
    assert p["name"] == {"value": "Dessert (average)", "source": "ciqual", "licence": "CC-BY-4.0",
                         "record": "ciqual:24999"}
    assert (p["per_100"]["CHOAVL"]["value"], p["per_100"]["CHOAVL"]["licence"]) == (32.9, "CC-BY-4.0")
    assert p["attribution"] == [{"source": "ciqual", "licence": "CC-BY-4.0", "text": ciqual.ATTRIBUTION}]
    assert product("ciqual:25600")["seals"]["licence"] == "CC-BY-4.0"


def test_a_source_moving_licence_retags_the_stored_rows_and_the_snapshot(monkeypatch):
    """#200: the CIQUAL move to Zenodo retagged the table etalab-2.0 → CC-BY-4.0. On a database that
    already holds it, the re-ingest must move the stored rows and what the snapshot serves, or a
    product's fields and its attribution contradict each other."""
    from dataclasses import replace
    from pathlib import Path

    from sqlalchemy import text

    from fooddb import ingest
    from fooddb.db import engine
    from fooddb.fetchers import ciqual

    xlsx = Path(__file__).parent / "fixtures" / "ciqual.xlsx"
    at = datetime(2025, 11, 3, tzinfo=UTC)
    native = {"24999": "Dessert (aliment moyen)"}
    ingest.run("ciqual", "r1", [replace(r, licence="etalab-2.0")
                                for r in ciqual.records(xlsx, at, native)], code="1")
    build_on(monkeypatch, "2026-10-01")
    with engine().connect() as conn:
        pid = "select product_id from food where id = 'ciqual:24999'"
        assert conn.execute(text(f"select licence from food where id = 'ciqual:24999'")).scalar() == "etalab-2.0"
        assert conn.execute(text(f"select licence from food_name where food_id = 'ciqual:24999'")).scalar() == "etalab-2.0"
        assert conn.execute(text(f"select distinct licence from snapshot_value where product_id = ({pid})")
                            ).scalars().all() == ["etalab-2.0"]

    assert ingest.run("ciqual", "r2", ciqual.records(xlsx, at, native), code="2") == (3, 30)
    p = product("ciqual:24999")
    assert p["name"]["licence"] == "CC-BY-4.0"
    assert p["attribution"] == [{"source": "ciqual", "licence": "CC-BY-4.0", "text": ciqual.ATTRIBUTION}]
    assert p["per_100"]["CHOAVL"]["licence"] == "etalab-2.0"  # the snapshot holds until the next build
    with engine().connect() as conn:
        assert conn.execute(text("select licence from food_name where food_id = 'ciqual:24999'")
                            ).scalar() == "CC-BY-4.0"
    # The observation inserts dirty the products, so the next build serves the new tag too.
    build_on(monkeypatch, "2026-10-02")
    assert product("ciqual:24999")["per_100"]["CHOAVL"]["licence"] == "CC-BY-4.0"
    with engine().connect() as conn:
        assert conn.execute(text(f"select distinct licence from snapshot_value where product_id = ({pid})")
                            ).scalars().all() == ["CC-BY-4.0"]
    # And a licence already retagged counts as no change: the same run again stores nothing.
    assert ingest.run("ciqual", "r3", ciqual.records(xlsx, at, native), code="2") == (3, 0)


def test_tfda_is_served_in_chinese_with_its_licence_and_attribution_and_outranks_the_crowd():
    from pathlib import Path

    from fooddb import ingest
    from fooddb.fetchers import tfda

    zipped = Path(__file__).parent / "fixtures" / "tfda.zip"
    assert ingest.run(tfda.FETCHER, "t", tfda.records(zipped, datetime(2026, 10, 5, tzinfo=UTC)))[0] == 5
    p = product("tfda:D3200404")
    assert p["name"] == {"value": "富士蘋果", "source": "tfda", "licence": "OGDL-Taiwan-1.0", "record": "tfda:D3200404"}
    assert p["lang"]["value"] == "zh-TW"
    assert (p["per_100"]["SUGAR"]["value"], p["per_100"]["SUGAR"]["licence"]) == (10.4, "OGDL-Taiwan-1.0")
    assert p["per_100"]["CHOCDF"]["value"] == 13.1 and "CHOAVL" not in p["per_100"]
    assert p["attribution"] == [{"source": "tfda", "licence": "OGDL-Taiwan-1.0", "text": tfda.ATTRIBUTION}]
    ingest.run("t", "r2", [kcal_record("tfda:1", "tfda", 229.0, 2026), kcal_record("off:1", "off", 260.0, 2026)])
    merge("tfda:1", "off:1")
    assert served("off:1", "off") == (229, "tfda")


def test_cofid_is_served_with_its_licence_and_attribution_and_outranks_the_crowd():
    from pathlib import Path

    from fooddb import ingest
    from fooddb.fetchers import cofid

    xlsx = Path(__file__).parent / "fixtures" / "cofid.xlsx"
    assert ingest.run(cofid.FETCHER, "t", cofid.records(xlsx, datetime(2021, 3, 19, tzinfo=UTC)))[0] == 5
    p = product("cofid:14-319")
    assert p["name"] == {"value": "Apples, eating, raw, flesh and skin", "source": "cofid", "licence": "OGL-UK-3.0",
                         "record": "cofid:14-319"}
    assert (p["per_100"]["FIBTG"]["value"], p["per_100"]["FIBTG"]["licence"]) == (1.2, "OGL-UK-3.0")
    assert "CHOAVL" not in p["per_100"] and "CHOCDF" not in p["per_100"]
    assert p["attribution"] == [{"source": "cofid", "licence": "OGL-UK-3.0", "text": cofid.ATTRIBUTION}]
    ingest.run("t", "r2", [kcal_record("cofid:1", "cofid", 229.0, 2021), kcal_record("off:1", "off", 260.0, 2022)])
    merge("cofid:1", "off:1")
    assert served("off:1", "off") == (229, "cofid")


def test_frida_is_served_with_both_carbohydrate_codes_and_outranks_the_crowd():
    from pathlib import Path

    from fooddb import ingest
    from fooddb.fetchers import frida

    xlsx = Path(__file__).parent / "fixtures" / "frida.xlsx"
    assert ingest.run(frida.FETCHER, "t", frida.records(xlsx, datetime(2026, 1, 19, tzinfo=UTC)))[0] == 4
    p = product("frida:1")
    assert p["name"] == {"value": "Strawberry, raw", "source": "frida", "licence": "CC-BY-4.0", "record": "frida:1"}
    assert (p["per_100"]["CHOAVL"]["licence"], p["per_100"]["CHOCDF"]["source"]) == ("CC-BY-4.0", "frida")
    assert p["per_100"]["CHOCDF"]["value"] > p["per_100"]["CHOAVL"]["value"]
    assert p["attribution"] == [{"source": "frida", "licence": "CC-BY-4.0", "text": frida.ATTRIBUTION}]
    ingest.run("t", "r2", [kcal_record("frida:2", "frida", 229.0, 2025), kcal_record("off:1", "off", 260.0, 2026)])
    merge("frida:2", "off:1")
    assert served("off:1", "off") == (229, "frida")


def test_bls_is_served_with_available_carbohydrate_and_its_attribution_and_outranks_the_crowd():
    from pathlib import Path

    from fooddb import ingest, review
    from fooddb.fetchers import bls

    xlsx = Path(__file__).parent / "fixtures" / "bls.xlsx"
    assert ingest.run(bls.FETCHER, "t", bls.records(xlsx, datetime(2025, 12, 11, tzinfo=UTC), erratum=True))[0] == 9
    p = product("bls:F301100")
    assert p["name"] == {"value": "Strawberry raw", "source": "bls", "licence": "CC-BY-4.0", "record": "bls:F301100"}
    assert (p["per_100"]["CHOAVL"]["value"], p["per_100"]["CHOAVL"]["licence"]) == (5.917, "CC-BY-4.0")
    assert "CHOCDF" not in p["per_100"] and p["per_100"]["NA"]["unit"] == "mg"
    assert not [i for i in review.queue() if i["record"].startswith("bls:")]  # no check flags the fixture
    assert product("bls:S151000")["per_100"]["ENERC_KCAL"]["value"] == pytest.approx(317.6)  # the errata, section 3
    assert not {"FAT", "ENERC_KCAL"} & product("bls:T104100")["per_100"].keys()  # the errata, section 6
    assert p["attribution"] == [{"source": "bls", "licence": "CC-BY-4.0", "text": bls.ATTRIBUTION}]
    ingest.run("t", "r2", [kcal_record("bls:1", "bls", 229.0, 2025), kcal_record("off:1", "off", 260.0, 2026)])
    merge("bls:1", "off:1")
    assert served("off:1", "off") == (229, "bls")


def test_mext_is_served_in_japanese_with_both_carbohydrate_codes_and_its_attribution():
    from pathlib import Path

    from fooddb import ingest, review
    from fooddb.fetchers import mext

    fixtures = Path(__file__).parent / "fixtures"
    records = mext.records(fixtures / "mext.xlsx", datetime(2026, 3, 27, tzinfo=UTC),
                           fixtures / "mext_fatty_acids.xlsx", fixtures / "mext_carbohydrates.xlsx")
    assert ingest.run(mext.FETCHER, "t", records)[0] == 10
    p = product("mext:07107")
    assert (p["per_100"]["SUGAR"]["value"], p["per_100"]["SUGAR"]["licence"]) == (15.5, "mext-free-use")
    assert (p["per_100"]["FASAT"]["value"], p["per_100"]["FASAT"]["source"]) == (0.07, "mext")
    assert not [i for i in review.queue() if i["record"] == "mext:07107"]  # no check flags the joined values
    assert p["name"] == {"value": "バナナ 生", "source": "mext", "licence": "mext-free-use", "record": "mext:07107"}
    assert p["lang"]["value"] == "ja"
    assert (p["per_100"]["CHOAVL"]["value"], p["per_100"]["CHOAVL"]["licence"]) == (18.5, "mext-free-use")
    assert p["per_100"]["CHOCDF"]["value"] == 22.5
    assert p["attribution"] == [{"source": "mext", "licence": "mext-free-use", "text": mext.ATTRIBUTION}]
    ingest.run("t", "r2", [kcal_record("mext:1", "mext", 229.0, 2026), kcal_record("off:1", "off", 260.0, 2026)])
    merge("mext:1", "off:1")
    assert served("off:1", "off") == (229, "mext")


def test_national_tables_rank_with_fdc_above_the_crowd(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [
        kcal_record("ciqual:1", "ciqual", 229.0, 2025), kcal_record("off:1", "off", 260.0, 2026),
        kcal_record("fdc:2", "fdc", 200.0, 2026), kcal_record("matvaretabellen:2", "matvaretabellen", 180.0, 2025),
    ])
    merge("ciqual:1", "off:1")
    merge("fdc:2", "matvaretabellen:2")
    for build in (False, True):
        if build:
            build_on(monkeypatch, "2026-10-01")
        assert served("off:1", "off") == (229, "ciqual")  # a table outranks the crowd
        assert served("fdc:2") == (200, "fdc")  # FDC and the national tables share a rank: the newer value wins
    # Attribution lists only the sources of what is served.
    assert [a["source"] for a in product("off:1", "off")["attribution"]] == ["ciqual"]
    assert product("fdc:2")["attribution"] == []


BRAND_GTIN = "04006381333931"


def held_record(**kw):
    return rec(id=f"brand:{BRAND_GTIN}", source="brand", gtin14=BRAND_GTIN, name="Acme Hummus", brand="Acme",
               review_all=True, **kw)


def test_a_record_whose_every_value_waits_for_review_is_not_served_at_all(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [held_record()])
    c = client()
    assert c.get(f"/v1/products/{BRAND_GTIN}").status_code == 404
    assert c.get(f"/v1/records/brand:{BRAND_GTIN}").status_code == 404
    assert c.get("/v1/foods", params={"q": "hummus"}).json()["items"] == []
    assert call("get_product_by_barcode", barcode=BRAND_GTIN).is_error
    pid = _food_product(f"brand:{BRAND_GTIN}")
    assert c.get(f"/v1/foods/{pid}").status_code == 404
    build_on(monkeypatch, "2026-10-01")
    assert c.get("/v1/snapshots/2026-10-01/export").text == ""


def _food_product(record_id: str) -> int:
    from sqlalchemy import text

    from fooddb.db import engine

    with engine().connect() as conn:
        return conn.execute(text("select product_id from food where id = :i"), {"i": record_id}).scalar_one()


def test_a_held_record_does_not_name_or_tag_the_product_it_is_merged_into(monkeypatch):
    from fooddb import ingest

    ingest.run("t", "r1", [rec(), held_record(values={"ENERC_KCAL": 400.0})])
    merge("fdc:1", f"brand:{BRAND_GTIN}")
    p = product("fdc:1")
    assert p["name"]["value"] == "Hummus, commercial" and p["name"]["source"] == "fdc"
    assert p["brand"] is None and p["gtin14"] == [] and p["records"] == ["fdc:1"]
    assert p["per_100"]["ENERC_KCAL"]["value"] == 229
    assert client().get(f"/v1/products/{BRAND_GTIN}").status_code == 404


def test_accepting_one_value_lets_the_record_name_the_product():
    from fooddb import ingest, review

    ingest.run("t", "r1", [held_record()])
    obs = next(v["observation_id"] for i in review.queue() for v in i["pending"] if v["nutrient"] == "PROCNT")
    review.decide(obs, "accept", "tester")
    p = client().get(f"/v1/products/{BRAND_GTIN}").json()["items"][0]
    assert p["name"]["value"] == "Acme Hummus" and p["name"]["source"] == "brand"
    assert p["gtin14"][0]["value"] == BRAND_GTIN and set(p["per_100"]) == {"PROCNT"}


def test_a_record_with_only_rejected_values_is_not_served():
    from fooddb import ingest, review

    ingest.run("t", "r1", [held_record(values={"PROCNT": 7.4})])
    [item] = review.queue()
    review.decide(item["pending"][0]["observation_id"], "reject", "tester")
    assert client().get(f"/v1/products/{BRAND_GTIN}").status_code == 404
