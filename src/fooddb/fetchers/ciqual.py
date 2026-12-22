"""CIQUAL, the French food composition table (ANSES), under the Licence Ouverte / Etalab 2.0: about
3,500 generic foods, values per 100 g. A new release comes every few years, as an Excel file."""

import re
import tempfile
from datetime import UTC, datetime

import httpx

from fooddb import ingest
from fooddb.fetchers import download
from fooddb.fetchers.xlsx import rows

PAGE = ("https://entrepot.recherche.data.gouv.fr/api/datasets/:persistentId/"
        "?persistentId=doi:10.57745/RDMHWY")
ACCESS = "https://entrepot.recherche.data.gouv.fr/api/access/datafile/:persistentId?persistentId="
FETCHER = "ciqual"
CODE = "1"  # the fetcher's code version: bump it when the records a file yields can change (#63)
LICENCE = "etalab-2.0"
ATTRIBUTION = "Anses. Ciqual French food composition table (https://ciqual.anses.fr). Licence Ouverte / Etalab 2.0."
RELEASE = re.compile(r"^Table Ciqual \d{4}_(ENG|FR)_(\d{4})_(\d{2})_(\d{2})\.xlsx$")

# CIQUAL column (with "/" read as a space) → INFOODS tagname, as the table's own "INFOODS codes" sheet
# maps them. "Carbohydrate" is available carbohydrate (CHOAVL). "Fibres" is total dietary fibre (AOAC).
COLUMNS = {
    "Energy, Regulation EU No 1169 2011 (kJ 100g)": "ENERC_KJ",
    "Energy, Regulation EU No 1169 2011 (kcal 100g)": "ENERC_KCAL",
    "Protein (g 100g)": "PROCNT",
    "Carbohydrate (g 100g)": "CHOAVL",
    "Fat (g 100g)": "FAT",
    "Sugars (g 100g)": "SUGAR",
    "Fibres (g 100g)": "FIBTG",
    "FA saturated (g 100g)": "FASAT",
    "Sodium (mg 100g)": "NA",
    "Alcohol (g 100g)": "ALC",
}
GROUPS = ("alim_grp_nom_eng", "alim_ssgrp_nom_eng", "alim_ssssgrp_nom_eng")


def value(cell: str | None) -> float | None:
    """A CIQUAL cell as a number. "traces" is 0. "< x" (under the limit x) and "-" (no data) give no value."""
    s = (cell or "").strip()
    if s == "traces":
        return 0.0
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def records(xlsx, observed_at: datetime, native: dict[str, str] | None = None):
    """`native` maps an alim_code to its French name (`french_names`)."""
    it = rows(xlsx)
    at = {" ".join((h or "").replace("/", " ").split()): i for i, h in enumerate(next(it))}
    if missing := [c for c in (*COLUMNS, *GROUPS, "alim_code", "alim_nom_eng") if c not in at]:
        raise RuntimeError(f"ciqual: columns {missing} missing; the file layout changed")
    for row in it:
        def cell(name: str) -> str:
            return (row[at[name]] if at[name] < len(row) else None) or ""

        values = {tag: v for col, tag in COLUMNS.items() if (v := value(cell(col))) is not None}
        code, name = cell("alim_code").strip(), cell("alim_nom_eng").strip()
        if not code or not name or not values:
            continue
        yield ingest.Record(
            id=f"ciqual:{code}", source="ciqual", layer="core", licence=LICENCE, name=name, lang="en",
            values=values, observed_at=observed_at,
            categories=[f"ciqual:{g}" for col in GROUPS if (g := cell(col).strip()) not in ("", "-")],
            names={"fr": fr} if (fr := (native or {}).get(code)) else {},
        )


def french_names(xlsx) -> dict[str, str]:
    """alim_code → alim_nom_fr, from the French edition of the same release."""
    it = rows(xlsx)
    at = {(h or "").strip(): i for i, h in enumerate(next(it))}
    if missing := [c for c in ("alim_code", "alim_nom_fr") if c not in at]:
        raise RuntimeError(f"ciqual: French table columns {missing} missing; the file layout changed")
    c, n = at["alim_code"], at["alim_nom_fr"]
    return {code: name for row in it if len(row) > max(c, n)
            and (code := (row[c] or "").strip()) and (name := (row[n] or "").strip())}


def newest(dataset: dict) -> tuple[tuple[str, str], str, datetime]:
    """The download addresses of the newest English release and its French twin in the dataset
    record, the English file name (the ref) and the release date. ANSES moved the table off the
    ciqual.anses.fr CMS in late 2025 to the Recherche Data Gouv dataverse (doi:10.57745/RDMHWY)."""
    try:
        files = {f["dataFile"].get("filename") or f["label"]: f["dataFile"]["persistentId"]
                 for f in dataset["data"]["latestVersion"]["files"]}
    except (KeyError, TypeError) as e:
        raise RuntimeError(f"ciqual: {PAGE} did not answer a dataset record; the record layout changed") from e
    eng = {name: datetime(*map(int, m.groups()[1:]), tzinfo=UTC)
           for name in files if (m := RELEASE.match(name)) and m.group(1) == "ENG"}
    if not eng:
        raise RuntimeError(f"ciqual: no English Excel release in {PAGE}; the dataset changed")
    name = max(eng, key=eng.get)
    if (fr := name.replace("_ENG_", "_FR_")) not in files:
        raise RuntimeError(f"ciqual: no French twin {fr} in the dataset")
    return ((ACCESS + files[name], ACCESS + files[fr]), name, eng[name])


def fetch(force: bool = False) -> tuple[int, int] | None:
    r = httpx.get(PAGE, timeout=60, follow_redirects=True)
    r.raise_for_status()
    (eng, fr), ref, observed_at = newest(r.json())
    if not force and ingest.already_done(FETCHER, ref, code=CODE):
        return None
    with tempfile.TemporaryFile() as tmp, tempfile.TemporaryFile() as fr_file:
        download(eng, tmp)
        download(fr, fr_file)  # the same release's French edition
        return ingest.run(FETCHER, ref, records(tmp, observed_at, french_names(fr_file)), code=CODE)
