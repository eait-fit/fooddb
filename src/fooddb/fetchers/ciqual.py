"""CIQUAL, the French food composition table (ANSES), under CC BY 4.0: about 3,500 generic
foods, values per 100 g. A new release comes every few years, as an Excel file on Zenodo."""

import hashlib
import re
import tempfile
from datetime import UTC, datetime
from typing import BinaryIO
from xml.etree import ElementTree as ET

import httpx

from fooddb import ingest
from fooddb.fetchers import download
from fooddb.fetchers.xlsx import rows

# The concept record: the API redirects its id to the newest version's record, so a future
# release is picked up by itself.
RECORD = "https://zenodo.org/api/records/17550132"
HEADERS = {"User-Agent": "fooddb/1.0 (https://github.com/eait-fit/fooddb)"}  # Zenodo 403s anonymous clients
FETCHER = "ciqual"
CODE = "2"  # the fetcher's code version: bump it when the records a file yields can change (#63)
LICENCE = "CC-BY-4.0"
ATTRIBUTION = ("Anses. Ciqual French food composition table "
               "(https://doi.org/10.5281/zenodo.17550133). CC BY 4.0.")
RELEASE = re.compile(r"^Table Ciqual \d{4}_ENG_(\d{4})_(\d{2})_(\d{2})\.xlsx$")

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


def french_names(xml: BinaryIO) -> dict[str, str]:
    """alim_code → alim_nom_fr, from the `alim_*.xml` food list of the same release."""
    names = {}
    for _, el in ET.iterparse(xml):
        if el.tag != "ALIM":
            continue
        code, fr = (el.findtext("alim_code") or "").strip(), (el.findtext("alim_nom_fr") or "").strip()
        if code and fr:
            names[code] = fr
        el.clear()
    if not names:
        raise RuntimeError("ciqual: no ALIM/alim_nom_fr in the food list; the file layout changed")
    return names


def intact(checksum: str, f: BinaryIO) -> bool:
    """`f` matches the `md5:` checksum the Zenodo record states for it; `f` is rewound either way."""
    kind, _, want = (checksum or ":").partition(":")
    digest = hashlib.md5()
    for chunk in iter(lambda: f.read(1 << 20), b""):
        digest.update(chunk)
    f.seek(0)
    return kind == "md5" and digest.hexdigest() == want


def newest(record: dict) -> tuple[tuple[str, str], tuple[str, str], str, datetime]:
    """The (content URL, checksum) of the newest English workbook and of the `alim_*.xml` food
    list (which carries the French names) of the same release, the English file name (the ref)
    and the release date. ANSES publishes the table on Zenodo under the concept DOI
    10.5281/zenodo.17550132; the Recherche Data Gouv dataverse (doi:10.57745/RDMHWY) ships the
    same release but only in French."""
    try:
        files = {f["key"]: (f["links"]["self"], f["checksum"]) for f in record["files"]}
    except (KeyError, TypeError) as e:
        raise RuntimeError(f"ciqual: {RECORD} did not answer a Zenodo record; the record layout changed") from e
    eng = {name: datetime(*map(int, m.groups()), tzinfo=UTC)
           for name in files if (m := RELEASE.match(name))}
    if not eng:
        raise RuntimeError(f"ciqual: no English Excel release in {RECORD}; the record changed")
    name = max(eng, key=eng.get)
    if (alim := f"alim_{eng[name]:%Y_%m_%d}.xml") not in files:
        raise RuntimeError(f"ciqual: no food list {alim} in {RECORD}; the record changed")
    return files[name], files[alim], name, eng[name]


def fetch(force: bool = False) -> tuple[int, int] | None:
    r = httpx.get(RECORD, headers=HEADERS, timeout=60, follow_redirects=True)
    r.raise_for_status()
    eng, alim, ref, observed_at = newest(r.json())
    if not force and ingest.already_done(FETCHER, ref, code=CODE):
        return None
    with tempfile.TemporaryFile() as tmp, tempfile.TemporaryFile() as names_file:
        for (url, checksum), f in ((eng, tmp), (alim, names_file)):
            download(url, f, headers=HEADERS)
            if not intact(checksum, f):
                raise RuntimeError(f"ciqual: {url} failed its md5 check; a bad download is not ingested")
        return ingest.run(FETCHER, ref, records(tmp, observed_at, french_names(names_file)), code=CODE)
