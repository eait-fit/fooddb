"""Finding products: by name, by source record, by barcode. Each returns the products in answer order,
as `resolve.products` serves them; what a miss means is the caller's (the API's 404, the CLI's exit 1)."""

import re

from sqlalchemy import ColumnElement, Select, case, false, func, literal, literal_column, select, union_all
from sqlalchemy.dialects.postgresql import distinct_on

from fooddb import countries, resolve, stems, synonyms
from fooddb.db import engine, food, food_name, observation, product

CANDIDATES = 20  # name rows ranked per result row before the visibility check

# Whole words that mark a name as a processed, salted, sweetened, breaded or flavored variant rather than the
# plain food (#115, #231). A name carrying one of them loses to a plainer name when the query never asked for it
# ("Egg, white, dried" for "egg whites", "Chicken patty, breaded" for "chicken patty"). Words that mean the same
# share an entry: a query that names one of them asked for all ("salted lentils" → "Lentils, with salt").
PROCESSING = ("mix", "mixture", "babyfood", "dried", "powder", "alcoholic",
              "juice", "nectar", "oil", "flour", "bran", "gluten-free",
              "sugared|sweetened", "salted|with salt", "breaded", "flavored|flavoured", "chocolate")


def _pids(stmt: Select) -> list[int]:
    with engine().connect() as conn:
        return list(conn.execute(stmt).scalars())


def _rows(stmt: Select) -> list:
    with engine().connect() as conn:
        return conn.execute(stmt).all()


def _visible() -> ColumnElement[bool]:
    """A record shows when no value of it is accepted-less: some accepted value, or none at all (resolve.VISIBLE)."""
    o = observation.alias("o")
    return select(func.bool_or(o.c.status == "accepted")).where(o.c.food_id == food.c.id).scalar_subquery().is_not(false())


def _layers(include: str | None) -> ColumnElement[bool]:
    return food.c.layer.in_(resolve.layers_for(include))


def _penalty(name: ColumnElement, query: str) -> ColumnElement[int]:
    """How many PROCESSING words a name carries that the query did not ask for (#115). Whole-word
    match on the unaccented lowercase of both, so "mixture" never counts as "mix", "unsweetened" never as
    "sweetened" and "without salt" never as "with salt". One pattern per query: this runs for every match."""
    asked = stems._unaccent(query)
    words = [w for w in PROCESSING if not re.search(rf"\b(?:{w})\b", asked, re.IGNORECASE)]
    return func.regexp_count(func.lower(func.f_unaccent(name)), f"\\m({'|'.join(words)})\\M")


def _rank(cc: str | None) -> ColumnElement[int]:
    """A record's rank for the country's ordering: listed sources by position, an OFF record sold there
    just below them, everything else last. Compared inside a product's candidate tuples, so any
    preferred record of a product counts. Without a country every record ranks the same."""
    if cc is None:
        return literal(0)
    sources = countries.PREFERRED.get(cc, ())
    n = len(sources)
    sold_there = case((food.c.markets.overlap(countries.off_markets(cc)), n), else_=n + 1)
    return case({s: i for i, s in enumerate(sources)} | {"off": sold_there}, value=food.c.source, else_=n + 1)


def _folded(top) -> Select:
    """One entry per group (#202): products sharing a `group_id` collapse to their best-scored
    member — the one that best matched the query names the group in results. An ungrouped product
    folds by its own id, so `coalesce(group_id, -id)` never meets a real group id (positive).
    The barcode and record paths never fold: an exact barcode is its own product."""
    gkey = func.coalesce(product.c.group_id, -product.c.id)
    return (select(top.c.product_id, top.c.sim, top.c.pen, top.c.rk, top.c.len)
            .join(product, product.c.id == top.c.product_id)
            .ext(distinct_on(gkey))
            .order_by(gkey, top.c.sim.desc(), top.c.pen, top.c.rk, top.c.len,
                      top.c.product_id)).cte("folded")


def _page(folded, limit: int) -> Select:
    """The first `limit` folded entries. Ties on the whole tuple fall to the lower product id,
    so an ungrouped-only page keeps main's ascending order and a group's entry is stable."""
    return (select(folded.c.product_id)
            .order_by(folded.c.sim.desc(), folded.c.pen, folded.c.rk, folded.c.len,
                      folded.c.product_id).limit(limit))


def by_name(q: str, include: str | None = None, limit: int = 20, country: str | None = None) -> list[dict]:
    # Word similarity: a short query against a long name ("beans" in "Beans, snap, green, raw"), over each
    # record's name and its names in other languages (`food_name`: "Vollkornbrot" finds BLS's wholemeal bread).
    # Each name index yields its best CANDIDATES rows in the final order first; only those pay the visibility
    # check (a correlated lookup per row: over 16k OFF matches for "rye bread" it was most of a second).
    # ponytail: a product whose every top-ranked record is invisible can fall past the cut; CANDIDATES per
    # result row keeps that far below `limit` — and when the fold below comes back short (a group of
    # that many members fits the cut), `page` retries on a deeper one.
    cc = countries.code(country)
    rk = _rank(cc)
    # A literal, not a bound parameter, so the planner can use the core-only name index.
    layer = _layers(include) if include == "off" else food.c.layer == literal_column("'core'")

    # The country's synonyms add query variants (Erdäpfel → Kartoffel for `at`): each is searched
    # the same way and a product keeps its best score, whichever variant found it.
    variants = synonyms.expand(q, cc)
    named = food_name.join(food, food.c.id == food_name.c.food_id)

    def best(name, source, variant, br: int, cut: int) -> Select:
        # f_unaccent on both sides: the query may carry the marks or lack them, so may the name.
        uq, un = func.f_unaccent(variant), func.f_unaccent(name)
        sim = func.word_similarity(uq, un)
        pen, length = _penalty(name, variant), func.length(name)
        return (select(food.c.id, literal(br).label("br"), sim.label("sim"), pen.label("pen"),
                       length.label("len"), rk.label("rk"))
                .select_from(source).where(layer, uq.op("<%")(un))
                .order_by(sim.desc(), pen, *([rk] if cc else []), length,
                          food.c.product_id, food.c.id)
                .limit(cut))

    def page(cut: int):
        branches = [(v, name, source) for v in variants
                    for name, source in ((food.c.name, food), (food_name.c.name, named))]
        cand = union_all(*(best(name, source, v, i, cut)
                           for i, (v, name, source) in enumerate(branches))).cte("cand")
        # A product orders by its ONE best candidate tuple, (sim, pen, rk, len) in the cut's own order —
        # not three independent aggregates: a deeper cut can add a short name from a record that did not
        # give the best similarity, and max(sim)/min(rk)/min(len) would mix the tuples of two records,
        # so the first rows moved with `limit` ("orange" → Candied orange peel at limit=5).
        top = (select(food.c.product_id, cand.c.sim, cand.c.pen, cand.c.rk, cand.c.len)
               .select_from(cand.join(food, food.c.id == cand.c.id)).where(_visible())
               .ext(distinct_on(food.c.product_id))
               .order_by(food.c.product_id, cand.c.sim.desc(), cand.c.pen, cand.c.rk,
                         cand.c.len)).cte("top")
        folded = _folded(top)
        # One query answers both the page and whether some branch filled its cut — the only case
        # where a deeper cut can add entries. `cand` is referenced twice in one statement, so
        # Postgres materializes it once.
        full = (select(func.count()).select_from(
            select(literal(1)).select_from(cand)
            .group_by(cand.c.br).having(func.count() == cut).subquery()).scalar_subquery())
        rows = _rows(_page(folded, limit).add_columns(full))
        return [r.product_id for r in rows], bool(rows and rows[0][1])

    # A group folds all its members into one entry, so a group larger than the cut can starve the
    # page: while the page comes back short AND a branch filled the cut, retry deeper.
    pids, full = page(limit * CANDIDATES)
    mult = 2
    while len(pids) < limit and full and mult <= 64:
        pids, full = page(limit * CANDIDATES * mult)
        mult *= 2
    items = resolve.products(pids, include)
    # Inflection and compounds (#161): a query the trigram path could not reach at all tries
    # again on word stems — the same ranking, only ever adding answers, never moving them.
    return items or _by_stems(q, include, limit, cc, rk, layer, variants)


def _by_stems(q, include, limit, cc, rk, layer, variants) -> list[dict]:
    """The empty-result fallback on stemmed lexemes (see stems.py): every variant searched
    once per name index, ranked by the same tuple; "laksefilet" then meets "Laks, filet"."""
    named = food_name.join(food, food.c.id == food_name.c.food_id)

    def best(variant, scored, name, tname, source, br: int, cut: int) -> Select:
        uq, un = func.f_unaccent(scored), func.f_unaccent(name)
        sim = func.word_similarity(uq, un)
        pen, length = _penalty(name, scored), func.length(name)
        return (select(food.c.id, literal(br).label("br"), sim.label("sim"), pen.label("pen"),
                       length.label("len"), rk.label("rk"))
                .select_from(source)
                .where(layer, stems.tsv(tname).op("@@")(stems.tsquery(variant)))
                .order_by(sim.desc(), pen, *([rk] if cc else []), length,
                          food.c.product_id, food.c.id)
                .limit(cut))

    def page(cut: int):
        branches = [(v, s, n, t, src) for v, s in stems.variants(q, cc, variants)
                    for n, t, src in ((food.c.name, food, food),
                                      (food_name.c.name, food_name, named))]
        cand = union_all(*(best(v, s, n, t, src, i, cut)
                           for i, (v, s, n, t, src) in enumerate(branches))).cte("cand")
        top = (select(food.c.product_id, cand.c.sim, cand.c.pen, cand.c.rk, cand.c.len)
               .select_from(cand.join(food, food.c.id == cand.c.id)).where(_visible())
               .ext(distinct_on(food.c.product_id))
               .order_by(food.c.product_id, cand.c.sim.desc(), cand.c.pen, cand.c.rk,
                         cand.c.len)).cte("top")
        folded = _folded(top)
        # The page and the some-branch-filled-its-cut flag in one statement, as in by_name.
        full = (select(func.count()).select_from(
            select(literal(1)).select_from(cand)
            .group_by(cand.c.br).having(func.count() == cut).subquery()).scalar_subquery())
        rows = _rows(_page(folded, limit).add_columns(full))
        return [r.product_id for r in rows], bool(rows and rows[0][1])

    # Same group starvation as by_name: retry deeper only while a branch fills the cut.
    pids, full = page(limit * CANDIDATES)
    mult = 2
    while len(pids) < limit and full and mult <= 64:
        pids, full = page(limit * CANDIDATES * mult)
        mult *= 2
    return resolve.products(pids, include)


def by_record(record_id: str, include: str | None = None) -> list[dict]:
    """The product a source record (e.g. "fdc:174289", "off:0…") belongs to: one, or none."""
    return resolve.products(_pids(
        select(food.c.product_id).where(food.c.id == record_id, _layers(include), _visible())), include)


def by_barcode(code: str, include: str | None = None, country: str | None = None) -> list[dict]:
    """The products carrying a normalized GTIN-14, the country's preferred sources first."""
    found = select(food.c.product_id).where(food.c.gtin14 == code, _layers(include), _visible())
    if (cc := countries.code(country)) is None:
        stmt = found.distinct()
    else:
        stmt = found.group_by(food.c.product_id).order_by(func.min(_rank(cc)))
    return resolve.products(_pids(stmt), include)
