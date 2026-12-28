"""The recipe layer: dishes computed from ingredient records, reviewed once before they serve.
Database suite (see test_db.py); the pure-compute cases run anywhere."""

import pytest

from tests.test_db import clean, client, pytestmark, rec  # noqa: F401


def stew():
    from fooddb.recipes import Ingredient, Recipe

    return Recipe(
        slug="test-stew", name_en="Test stew", name_ru="Тестовая похлёбка",
        citation="fooddb editorial: a test formulation",
        cooked_yield=0.5,
        ingredients=(Ingredient("fdc:1", 200), Ingredient("cofid:2", 100), Ingredient("frida:3", 100)),
        kcal_band=(100, 300))


@pytest.fixture
def registered(monkeypatch):
    """The stew in the module registry, so attribution resolves it."""
    from fooddb import recipes

    r = stew()
    monkeypatch.setattr(recipes, "RECIPES", recipes.RECIPES + (r,))
    return r


def ingredients():
    from fooddb import ingest

    # fdc states CHOCDF (with fibre): the dish carries CHOAVL = CHOCDF − FIBTG, like its EU ingredients.
    ingest.run("t", "r1", [
        rec(id="fdc:1", source="fdc", values={"ENERC_KCAL": 100.0, "PROCNT": 10.0, "CHOCDF": 20.0, "FIBTG": 5.0}),
        rec(id="cofid:2", source="cofid", licence="OGL-UK-3.0",
            values={"ENERC_KCAL": 200.0, "PROCNT": 20.0, "CHOAVL": 10.0}),
        rec(id="frida:3", source="frida", licence="CC-BY-4.0",
            values={"ENERC_KCAL": 50.0, "PROCNT": 5.0, "CHOAVL": 4.0, "SUGAR": 4.0}),
    ])


def pending_ids(record_id: str) -> list[int]:
    from fooddb.db import engine
    from sqlalchemy import text

    with engine().connect() as conn:
        return list(conn.execute(text(
            "select id from observation where food_id = :id and status = 'pending'"), {"id": record_id}).scalars())


def test_recipe_computes_per_100g_from_ingredient_rows_with_yield_applied():
    from fooddb import recipes

    values = {"fdc:1": {"ENERC_KCAL": 100.0, "PROCNT": 10.0, "CHOCDF": 20.0, "FIBTG": 5.0},
              "cofid:2": {"ENERC_KCAL": 200.0, "PROCNT": 20.0, "CHOAVL": 10.0},
              "frida:3": {"ENERC_KCAL": 50.0, "PROCNT": 5.0, "CHOAVL": 4.0, "SUGAR": 4.0}}
    # 400 g raw cook down to 200 g: every value doubles from the raw-weighted mean.
    found, dropped = recipes.compute(stew(), values)
    assert found.pop("ENERC_KJ") == pytest.approx(225 * 4.184, rel=1e-4)  # no ingredient states kJ
    assert found == {"ENERC_KCAL": pytest.approx(225), "PROCNT": pytest.approx(22.5),
                     "CHOAVL": pytest.approx(22)}
    # FIBTG (50 % of the mass states it) and SUGAR (25 %) fall under the coverage floor.
    assert set(dropped) == {"FIBTG", "SUGAR"}


def test_an_ingredient_without_kj_still_adds_its_energy():
    from fooddb import recipes

    stated = {"ENERC_KCAL": 100.0, "ENERC_KJ": 420.0}
    # frida:3 is a quarter of the mix; its kJ comes from its kcal, the stated ones stay as stated.
    found, _ = recipes.compute(stew(), {"fdc:1": stated, "cofid:2": stated, "frida:3": {"ENERC_KCAL": 300.0}})
    share = {i.record: i.grams for i in stew().ingredients}
    raw = sum(share.values())
    want = (420 * (raw - share["frida:3"]) + 300 * 4.184 * share["frida:3"]) / (raw * stew().cooked_yield)
    assert found["ENERC_KJ"] == pytest.approx(want, rel=1e-4)


def test_a_recipe_builds_two_pending_records_on_one_product_and_is_invisible(registered):
    from fooddb import recipes

    ingredients()
    recipes.build([registered])
    q = client().get("/v1/foods", params={"q": "test stew"}).json()
    assert q["items"] == []
    assert client().get("/v1/records/recipe:test-stew").status_code == 404
    assert client().get("/v1/records/recipe:test-stew.ru").status_code == 404
    en, ru = pending_ids("recipe:test-stew"), pending_ids("recipe:test-stew.ru")
    assert len(en) == len(ru) > 0


def test_a_reviewed_recipe_serves_the_computed_values_with_the_licence_union(registered):
    from fooddb import recipes, review

    ingredients()
    recipes.build([registered])
    ids = pending_ids("recipe:test-stew") + pending_ids("recipe:test-stew.ru")
    for i in ids:
        review.decide(i, "accept", "tester")
    p = client().get("/v1/records/recipe:test-stew").json()
    assert p["name"]["value"] == "Test stew"  # the English record names the product
    assert sorted(p["records"]) == ["recipe:test-stew", "recipe:test-stew.ru"]
    kcal = p["per_100"]["ENERC_KCAL"]
    assert (kcal["value"], kcal["source"]) == (pytest.approx(225), "recipe")
    # Most restrictive licence of the ingredients (CC0 < OGL < CC BY); the union is the attribution.
    assert kcal["licence"] == "CC-BY-4.0"
    assert {a["source"] for a in p["attribution"]} == {"cofid", "frida"}
    # The Russian record makes the dish findable by its Russian name.
    hits = client().get("/v1/foods", params={"q": "тестовая"}).json()["items"]
    assert [i["id"] for i in hits] == [p["id"]]


def test_a_second_build_with_unchanged_ingredients_stores_nothing(registered):
    from fooddb import recipes

    ingredients()
    recipes.build([registered])
    assert recipes.build([registered])["observations"] == 0


def test_a_recipe_outside_its_kcal_band_is_flagged(registered):
    from fooddb import recipes

    import dataclasses

    ingredients()
    recipes.build([dataclasses.replace(registered, kcal_band=(10, 20))])
    from fooddb.db import engine, food
    from sqlalchemy import select

    with engine().connect() as conn:
        flags = conn.execute(
            select(food.c.flags).where(food.c.id == "recipe:test-stew")).scalar_one()
    assert "recipe-kcal-outside-band" in flags


def test_recipe_records_are_not_matched_into_other_products(registered):
    from fooddb import match, recipes

    ingredients()
    recipes.build([registered])
    assert {r["unique_id"] for r in match._records()}.isdisjoint(
        {"recipe:test-stew", "recipe:test-stew.ru"})


def observation_rows(record_id: str) -> list[dict]:
    from sqlalchemy import text

    from fooddb.db import engine

    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text(
            "select id, nutrient, value_per_100, status, reviewed_by, review_note from observation "
            "where food_id = :id order by nutrient, observed_at, id"), {"id": record_id}).mappings()]


def test_a_rebuild_rejects_the_pending_set_its_new_values_supersede(registered):
    from datetime import UTC, datetime

    from fooddb import ingest, recipes

    ingredients()
    recipes.build([registered])
    # The ingredient's newer accepted values change the computed dish: the rebuild stores a new set.
    ingest.run("t", "r2", [rec(
        observed_at=datetime(2026, 6, 1, tzinfo=UTC),
        values={"ENERC_KCAL": 120.0, "PROCNT": 11.0, "CHOCDF": 24.0, "FIBTG": 5.0})])
    recipes.build([registered])
    rows = observation_rows("recipe:test-stew")
    pending = [r for r in rows if r["status"] == "pending"]
    superseded = [r for r in rows if r["status"] == "rejected"]
    assert {r["nutrient"] for r in pending} == {"ENERC_KCAL", "ENERC_KJ", "PROCNT", "CHOAVL"}
    assert {r["nutrient"] for r in superseded} == {"ENERC_KCAL", "ENERC_KJ", "PROCNT", "CHOAVL"}
    assert {r["reviewed_by"] for r in superseded} == {"fooddb:recipes"}
    assert all(r["review_note"].startswith("superseded by recipe rebuild ") for r in superseded)


def test_a_retired_recipe_loses_its_queue_and_stops_serving(registered, monkeypatch):
    from datetime import UTC, datetime

    from fooddb import ingest, recipes, review

    ingredients()
    recipes.build([registered])
    for i in pending_ids("recipe:test-stew") + pending_ids("recipe:test-stew.ru"):
        review.decide(i, "accept", "tester")
    assert client().get("/v1/records/recipe:test-stew").status_code == 200
    # A changed ingredient leaves a second, unreviewed set when the slug leaves the registry.
    ingest.run("t", "r2", [rec(
        observed_at=datetime(2026, 6, 1, tzinfo=UTC),
        values={"ENERC_KCAL": 120.0, "PROCNT": 11.0, "CHOCDF": 24.0, "FIBTG": 5.0})])
    recipes.build([registered])
    monkeypatch.setattr(recipes, "RECIPES", ())
    result = recipes.build(())
    assert {"recipe:test-stew", "recipe:test-stew.ru"} <= set(result["retired"])
    rows = observation_rows("recipe:test-stew") + observation_rows("recipe:test-stew.ru")
    assert not [r for r in rows if r["status"] == "pending"]  # nothing waits for review any more
    retired = [r for r in rows if r["status"] == "rejected"]
    assert {r["nutrient"] for r in retired} == {"ENERC_KCAL", "ENERC_KJ", "PROCNT", "CHOAVL"}
    assert {(r["reviewed_by"], r["review_note"]) for r in retired} == {("fooddb:recipes", "recipe retired")}
    # Every nutrient the record served is withdrawn by an accepted null: the orphan serves nothing.
    withdrawn = [r for r in rows
                 if r["status"] == "accepted" and r["value_per_100"] is None]
    assert {r["nutrient"] for r in withdrawn} == {"ENERC_KCAL", "ENERC_KJ", "PROCNT", "CHOAVL"}
    assert {(r["reviewed_by"], r["review_note"]) for r in withdrawn} == {("fooddb:recipes", "recipe retired")}
    p = client().get("/v1/records/recipe:test-stew").json()
    assert p["per_100"] == {}


def test_an_uncomputable_recipe_is_a_warning_named_in_the_result(registered):
    from loguru import logger

    from fooddb import recipes

    seen = []
    sink = logger.add(lambda m: seen.append(m.record["message"]), level="WARNING")
    try:
        result = recipes.build([registered])  # no ingredients() run: nothing accepted
    finally:
        logger.remove(sink)
    assert result["recipes"] == 0 and result["skipped"] == 1
    assert result["uncomputable"] == {"test-stew": ["fdc:1", "cofid:2", "frida:3"]}
    assert [m for m in seen if "test-stew" in m and "fdc:1" in m]


def dish(slug):
    from fooddb.recipes import RECIPES

    return next(r for r in RECIPES if r.slug == slug)


def full(**values):
    return {"ENERC_KCAL": 200.0, "ENERC_KJ": 836.8, "PROCNT": 10.0, "FAT": 10.0, "CHOAVL": 17.5, "NA": 400.0} | values


@pytest.mark.parametrize("slug, kcal, kj, na, problem", [
    # As the build of 26 December 2026 computed them: no salt in the recipe.
    ("nihari", 135.016, 545.857, 28.5514, "recipe-sodium-outside-range"),
    ("vindaloo", 155.589, 620.873, 45.4504, "recipe-sodium-outside-range"),
    # And kJ that missed the ingredients which state kcal only.
    ("nihari", 135.016, 545.857, 28.5514, "recipe-kj-off-kcal"),
    ("vindaloo", 155.589, 620.873, 45.4504, "recipe-kj-off-kcal"),
    ("chicken-tikka", 166.003, 645.602, 788.33, "recipe-kj-off-kcal"),
    ("adana-kebab", 293.16, 1197.01, 908.47, "recipe-kj-off-kcal"),
    ("chole-bhature", 224.719, 917.426, 464.193, "recipe-kj-off-kcal"),
    ("doro-wat", 198.418, 797.383, 516.075, "recipe-kj-off-kcal"),
    ("patatas-bravas", 182.806, 749.472, 486.138, "recipe-kj-off-kcal"),
    ("salsa-brava", 94.8685, 377.437, 509.299, "recipe-kj-off-kcal"),
    ("teriyaki-salmon", 205.998, 816.286, 579.96, "recipe-kj-off-kcal"),
    ("suya", 307.744, 1244.69, 797.212, "recipe-kj-off-kcal"),
    ("suya", 307.744, 1244.69, 797.212, "recipe-kcal-outside-band"),
])
def test_the_checks_catch_the_dishes_of_26_december(slug, kcal, kj, na, problem):
    from fooddb import recipes

    assert problem in recipes.problems(dish(slug), full(ENERC_KCAL=kcal, ENERC_KJ=kj, NA=na))


# kcal and sodium per 100 g as the open tables print them; None: the table states no sodium.
TABLE = {
    "bls:B251000": (207, 511), "bls:B821000": (364, 758.7), "bls:C214200": (349, 0.7), "bls:C352032": (117, 9.77),
    "bls:E401032": (146, 0.7), "bls:F502100": (132, 5), "bls:F601600": (30, 3.74), "bls:G480100": (34, 9),
    "bls:G490100": (97, 7.87), "bls:G520100": (16, 3), "bls:G543100": (36, 1.25), "bls:G561100": (22, 4),
    "bls:H120100": (721, None), "bls:H120400": (718, 0), "bls:H154000": (227, 22), "bls:H720902": (136, 225),
    "bls:H730132": (119, None), "bls:H742132": (126.4, None), "bls:H770132": (111, None), "bls:M173800": (308, 34),
    "bls:Q120000": (899, 1.49), "bls:Q230000": (900, 1), "bls:Q320000": (900, 1.29), "bls:Q6A4000": (732, 774),
    "bls:R143000": (66, 4613), "bls:R211200": (48, 12), "bls:R459000": (128, 34), "bls:S111000": (400, 5),
    "bls:T410100": (180, 31.9), "ciqual:11017": (0, 39100), "ciqual:11075": (321, 18), "ciqual:18066": (0, 2.4),
    "ciqual:20360": (125, 5.76), "ciqual:20503": (116, 8.4), "fdc:170106": (40, 9), "fdc:170151": (565, 11),
    "fdc:172427": (105, 7),
}


@pytest.mark.parametrize("slug", ["adjika", "muhammara", "koshari", "puff-puff", "mandazi", "dal-makhani", "poke",
                                  "buterbrod-maslo"])
def test_the_eight_dishes_that_waited_for_their_recipe_are_inside_the_bounds(slug):
    from fooddb import recipes

    r = dish(slug)
    values = {i.record: {"ENERC_KCAL": TABLE[i.record][0]} | (
        {} if TABLE[i.record][1] is None else {"NA": TABLE[i.record][1]}) for i in r.ingredients}
    found, _ = recipes.compute(r, values)
    assert "NA" in found
    assert recipes.problems(r, found | {"PROCNT": 1.0, "FAT": 1.0, "CHOAVL": 1.0}) == []


# kcal, fat and available carbohydrate per 100 g as the open tables print them.
MACROS = {
    "bls:C352000": (351, 0.62, 77.1), "bls:G490100": (97, 0.42, 3), "bls:G520100": (16, 0.2, 1.97),
    "bls:Q830000": (900, 100, 0), "bls:R143000": (66, 0.88, 5.47), "bls:R211200": (48, 0.75, 6.8),
    "bls:V414142": (205, 11.39, 0), "ciqual:11017": (0, 0, 0), "ciqual:18066": (0, 0, 0),
    "ciqual:19860": (103, 8.16, 3.73), "fdc:171304": (97, 5, 3.98),
    # The bases of the first formulations, so that going back to them fails on the values.
    "bls:V413132": (128, 3.9, 0), "ciqual:19593": (50.1, 1.68, 4.26),
}


@pytest.mark.parametrize("slug, kcal, fat, carbs", [
    # Measured rows of chicken with rice (bls:X453023, fdc:167659): 171 and 174 kcal, 5.6 and 5.1 g fat.
    ("hainanese-chicken-rice", (140, 175), (4.5, 6.5), (15, 21)),
    # Whey takes the lactose with it: strained yogurts hold 3 to 5 g, where the first formulation kept 8.5 g.
    ("labneh", (110, 140), (6, 10), (3, 5)),
])
def test_two_dishes_agree_with_measured_rows_of_their_kind(slug, kcal, fat, carbs):
    """#234: both were inside a kcal band drawn around their own wrong value."""
    from fooddb import recipes

    r = dish(slug)
    found, _ = recipes.compute(r, {i.record: dict(zip(("ENERC_KCAL", "FAT", "CHOAVL"), MACROS[i.record], strict=True))
                                   for i in r.ingredients})
    for nutrient, (low, high) in {"ENERC_KCAL": kcal, "FAT": fat, "CHOAVL": carbs}.items():
        assert low <= found[nutrient] <= high, nutrient


def test_a_sound_dish_has_no_problem_and_each_check_stands_alone():
    import dataclasses

    from fooddb import recipes

    r = dataclasses.replace(stew(), kcal_band=(100, 300))
    assert recipes.problems(r, full()) == []
    assert recipes.problems(dataclasses.replace(r, kcal_band=None), full()) == ["recipe-no-kcal-band"]
    assert recipes.problems(r, full(NA=1300.0)) == ["recipe-sodium-outside-range"]
    for kj in (836.8 * 0.97, 836.8 * 1.03):
        assert recipes.problems(r, full(ENERC_KJ=kj)) == ["recipe-kj-off-kcal"]
    for n in recipes.STATED:
        assert "recipe-value-missing" in recipes.problems(r, {k: v for k, v in full().items() if k != n})
    sweet = dataclasses.replace(r, salted=False)
    assert recipes.problems(sweet, full(NA=2.0)) == []
    assert recipes.problems(sweet, full(NA=1300.0)) == ["recipe-sodium-outside-range"]


SOUND = {"ENERC_KCAL": 100.0, "ENERC_KJ": 418.4, "PROCNT": 10.0, "FAT": 4.0, "CHOAVL": 6.0, "NA": 150.0}


def sound_ingredients(ref="s1", at=None, **values):
    from fooddb import ingest

    when = {"observed_at": at} if at else {}
    ingest.run("t", ref, [rec(id=i, source=i.split(":")[0], values=SOUND | values, **when) for i in ("fdc:1", "cofid:2", "frida:3")])


def served(nutrient="ENERC_KCAL"):
    r = client().get("/v1/records/recipe:test-stew")
    return r.json()["per_100"].get(nutrient, {}).get("value") if r.status_code == 200 else None


def test_a_dish_that_passes_every_check_serves_at_once_and_can_be_taken_back(registered):
    from fooddb import recipes

    sound_ingredients()
    recipes.build([registered])
    rows = observation_rows("recipe:test-stew") + observation_rows("recipe:test-stew.ru")
    assert {r["status"] for r in rows} == {"accepted"} and served() == 200
    assert {(r["reviewed_by"], r["review_note"]) for r in rows} == {("fooddb:recipes", "passed the recipe checks")}
    assert recipes.take_back("test-stew") == len(rows) and recipes.take_back("test-stew") == 0
    recipes.build([registered])  # taken back by a person: the next build must not put it up again
    assert served() is None and len(pending_ids("recipe:test-stew")) == len(SOUND)


@pytest.mark.parametrize("decision", [None, "reject"])
def test_a_dish_a_person_has_in_hand_waits_whole(registered, decision):
    import dataclasses
    from datetime import UTC, datetime

    from fooddb import recipes, review

    sound_ingredients()
    recipes.build([dataclasses.replace(registered, kcal_band=(10, 20))])  # outside its band: it waits
    ids = pending_ids("recipe:test-stew") + pending_ids("recipe:test-stew.ru")
    assert len(ids) == 2 * len(SOUND) and served() is None
    for i in ids if decision else []:
        review.decide(i, decision, "tester")
    # One value changes and the dish now passes, but the person's part is not done: nothing serves, not even that value.
    sound_ingredients("s2", datetime(2026, 6, 1, tzinfo=UTC), NA=160.0)
    recipes.build([registered])
    rows = observation_rows("recipe:test-stew")
    assert not [r for r in rows if r["status"] == "accepted"] and served() is None
    assert "NA" in {r["nutrient"] for r in rows if r["status"] == "pending"}


def test_a_change_serves_when_it_passes_and_waits_with_the_old_value_served_when_not(registered):
    from datetime import UTC, datetime

    from fooddb import recipes

    sound_ingredients()
    recipes.build([registered])
    sound_ingredients("s2", datetime(2026, 6, 1, tzinfo=UTC), NA=200.0)
    recipes.build([registered])
    assert served("NA") == 400
    # The salt is lost: every changed value waits, also the ones that are fine by themselves.
    sound_ingredients("s3", datetime(2026, 6, 2, tzinfo=UTC), NA=5.0, PROCNT=10.5)
    recipes.build([registered])
    assert (served("NA"), served("PROCNT")) == (400, 20)
    pending = {r["nutrient"] for r in observation_rows("recipe:test-stew") if r["status"] == "pending"}
    assert pending == {"NA", "PROCNT"}


def test_a_dish_that_fails_a_general_check_waits_whole(registered):
    from fooddb import recipes

    # Each ingredient passes: 0.4 g more sugar than carbohydrate is rounding. The dish, cooked down to half, does not.
    sound_ingredients(SUGAR=6.4)
    recipes.build([registered])
    rows = observation_rows("recipe:test-stew")
    assert {r["nutrient"] for r in rows} == {*SOUND, "SUGAR"} and {r["status"] for r in rows} == {"pending"}
    assert served() is None


def test_what_a_person_decided_is_not_taken_back(registered):
    from datetime import UTC, datetime

    from fooddb import recipes, review

    ingredients()  # not all main values: the dish waits, and a person accepts it
    recipes.build([registered])
    for i in pending_ids("recipe:test-stew") + pending_ids("recipe:test-stew.ru"):
        review.decide(i, "accept", "tester")
    sound_ingredients("s2", datetime(2026, 6, 1, tzinfo=UTC), ENERC_KCAL=110.0, ENERC_KJ=460.24)
    recipes.build([registered])
    assert served() == 220
    assert recipes.take_back("test-stew") > 0
    assert served() == 225  # the value the person accepted serves again


def test_a_retired_recipe_that_comes_back_waits_whole(registered, monkeypatch):
    import dataclasses
    from datetime import UTC, datetime

    from fooddb import recipes

    sound_ingredients()
    recipes.build([dataclasses.replace(registered, kcal_band=(10, 20))])
    with_it = recipes.RECIPES
    monkeypatch.setattr(recipes, "RECIPES", ())
    recipes.build(())
    monkeypatch.setattr(recipes, "RECIPES", with_it)
    sound_ingredients("s2", datetime(2026, 6, 1, tzinfo=UTC), NA=160.0)
    recipes.build([registered])
    assert not [r for r in observation_rows("recipe:test-stew") if r["status"] == "accepted"] and served() is None


@pytest.mark.parametrize("decision", [None, "reject"])
def test_retirement_does_not_hide_what_a_person_has_in_hand(registered, monkeypatch, decision):
    from datetime import UTC, datetime

    from fooddb import recipes, review

    sound_ingredients()
    recipes.build([registered])
    assert served("NA") == 300
    sound_ingredients("s2", datetime(2026, 6, 1, tzinfo=UTC), NA=5.0)  # the salt is lost: the change waits
    recipes.build([registered])
    for i in pending_ids("recipe:test-stew") + pending_ids("recipe:test-stew.ru") if decision else []:
        review.decide(i, decision, "tester")
    with_it = recipes.RECIPES
    monkeypatch.setattr(recipes, "RECIPES", ())
    recipes.build(())  # withdraws the served values with nulls newer than the change
    assert served() is None
    monkeypatch.setattr(recipes, "RECIPES", with_it)
    sound_ingredients("s3", datetime(2026, 6, 2, tzinfo=UTC), NA=160.0)  # and now the dish would pass
    recipes.build([registered])
    assert served() is None and served("NA") is None
    assert len(pending_ids("recipe:test-stew")) == len(SOUND)


def test_take_back_says_when_there_was_nothing_to_take_back(registered):
    from typer.testing import CliRunner

    from fooddb.cli import app

    r = CliRunner().invoke(app, ["recipes", "--take-back", "no-such-dish"])
    assert r.exit_code == 1 and "nothing taken back" in r.output
