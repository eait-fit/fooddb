# Usage

The detail behind the [README](../README.md): the response shape, authentication, MCP, label reads,
brand uploads, review, the ODbL dump and the fetchers. For the install, see [deploy.md](deploy.md).

In the examples, `$API` is the base URL of the API. It is `http://127.0.0.1:8000` on a stack from
[deploy.md](deploy.md), and `$(./dev url)` in a development checkout. `fooddb` is the CLI. On a
deployed stack, run it as `docker compose exec api fooddb …`, or on a stack that you installed with make, as `make cli args='…'`. In a checkout, run it as `./dev cli …`.

## REST endpoints

| Route | What it does | Scope |
|---|---|---|
| `GET /v1/foods?q=` | Search products by name. | `read` |
| `GET /v1/foods/{product_id}` | One product. | `read` |
| `GET /v1/products/{barcode}` | Products for a GTIN. | `read` |
| `GET /v1/records/{record_id}` | The product that a source record belongs to, for example `fdc:9`. | `read` |
| `GET /v1/snapshots` and `GET /v1/snapshots/{day}/export` | The current snapshot: its day and `built_at`. Export it as NDJSON. | `read` |
| `GET /v1/dumps` and `GET /v1/dumps/{name}` | The monthly ODbL dump of the OFF layer. | none |
| `GET /v1/review`, `GET /v1/review/facets` and `POST /v1/review/{id}` | Read the review queue (`source`, `check`, `offset`, `detail`). Count it per check and source. Accept or reject a value. | `review` |
| `POST /v1/products/{id}/split` | Undo a wrong merge. | `review` |
| `POST /v1/labels` and `GET /v1/labels/{task}` | Send a label photo. Read the state of its read. | `contribute` |
| `POST /v1/brands/uploads` | Upload brand values with a label photo. | `contribute` |
| `GET /livez` and `GET /healthz` | Liveness and data freshness. `/healthz` answers 503 when a source is stale. | none |

Add `?include=off` to get the OFF layer.

`/v1/foods` and `/v1/products/{barcode}` also take `?country=` (ISO 3166-1 alpha-2,
case-insensitive): among results of comparable name similarity, records of that country's
sources rank first — a preference, never a filter, and it never outranks a much better name
match. An OFF record counts when its `countries_tags` name the country, so every valid code
has an effect even without a preferred table. For example,
`$API/v1/foods?q=apple&country=de` ranks BLS records before other sources of an equal match.
A code that is not ISO 3166-1 alpha-2 is refused with 422. For `at`, the country's own food
words also reach the standard-German record names (`?q=Erdäpfel&country=at` finds the
`Kartoffel` records): `fooddb.synonyms` rewrites a query through `synonyms/<cc>.tsv`, and every
variant is searched with the product keeping its best score.

## CLI

`fooddb` has the commands `serve`, `worker`, `migrate`, `run`, `status`, `lookup`, `search`, `export`, `dump odbl`, `match train`, `keys`, `accounts` and `mcp`. On a stack that you installed with make, run `make cli args='status'`, or `make search q='apple pie'` to look up a food. On any other deployed stack, run `docker compose exec api fooddb status`.

## Response shape

Every served field carries its `source`, its `licence` and the source `record` it comes from. A
product from `/v1/records/fdc:9?include=off`, shortened:

```json
{
  "id": 1,
  "records": ["fdc:9", "off:04006381333931"],
  "gtin14": [{"value": "04006381333931", "source": "fdc", "licence": "CC0-1.0", "record": "fdc:9"}],
  "snapshot": "2026-10-04",
  "name": {"value": "ACME, HUMMUS CLASSIC", "source": "fdc", "licence": "CC0-1.0", "record": "fdc:9"},
  "brand": {"value": "Acme", "source": "fdc", "licence": "CC0-1.0", "record": "fdc:9"},
  "lang": null,
  "serving_text": null,
  "serving_g": null,
  "category": {"value": "legumes", "source": "fdc", "licence": "CC0-1.0", "record": "fdc:9"},
  "flags": {"value": [], "source": "fdc", "licence": "CC0-1.0", "record": "fdc:9"},
  "per_100": {
    "ENERC_KCAL": {"value": 229.0, "unit": "kcal", "basis": "100g", "source": "fdc",
                   "licence": "CC0-1.0", "observed_at": "2026-01-01T00:00:00Z"},
    "FIBTG": {"value": 6.0, "unit": "g", "basis": "100g", "source": "off",
              "licence": "ODbL-1.0", "observed_at": "2026-01-01T00:00:00Z"}
  },
  "seals": {"value": {"CL": {"calories": false}, "MX": {"calories": false}},
            "source": "fooddb", "licence": "CC0-1.0", "record": null},
  "names": {"ru": {"value": "Хумус классический", "origin": "mt", "licence": "AGPL-3.0"}},
  "attribution": []
}
```

Nutrients in `per_100` use INFOODS codes: `ENERC_KCAL` (kcal), `ENERC_KJ` (kJ, when the source
states it), `PROCNT`, `FAT`, `CHOCDF`, `CHOAVL`, `SUGAR`, `FASAT`, `FIBTG`, `ALC` (alcohol, when the source states it) (g) and `NA` (mg). The two
carbohydrate codes are different quantities, and a product can have both. `CHOCDF` is
carbohydrate by difference, with fibre: USDA FDC and US or Canadian labels. `CHOAVL` is available
carbohydrate, without fibre: EU, UK, Australian and similar labels. fooddb never converts one into
the other. An Open Food Facts value whose label market is unknown is `CHOCDF`, and the record has
the flag `carbs-regime-unknown`.

`seals` are the front-of-pack warning seals of Chile (`CL`), Mexico (`MX`) and Peru (`PE`) that
the served values imply, computed on each read. A seal whose inputs are missing is left out. The
schemes count added sugars, fats and sodium, and fooddb has total values, so a seal is an upper
bound on the label. Its licence is the most restrictive among the values it reads.

`attribution` lists the text that each source of a served field asks you to show: BLS, CIQUAL, CoFID,
Fineli, Frida, Matvaretabellen, MEXT and TFDA. See [data-licence.md](data-licence.md).

`names` holds the naming record's names in its other languages, one per language with its `origin`
(`source` before `mt` where a language has both) and `licence`. It is `{}` when the record has
none.

A field is `null` when the record that names the product has no value for it. Without
`include=off`, the same product has only `fdc:9`, and no field in it comes from Open Food Facts.

## The snapshot

Fetchers write append-only observations per source record. Values that fail a check wait for
review. Splink matches records into products. The nightly snapshot freezes each product's resolved
values (the most trusted source for each field), and the API serves that snapshot.

One snapshot exists, the current one: each build replaces it in one transaction, so a read never
sees a half-built state. The raw history stays in `observation`. A product that matching merged
after the build keeps the values the snapshot froze, and a merged-away product id answers as its
survivor. Record lists and names are always live. The `snapshot` field of a product names the day
its served values come from.

## Authentication

API keys look like `fdb_…`. Send one as `Authorization: Bearer fdb_…` or `X-API-Key: fdb_…`.
`fooddb keys create --name NAME --scope read|contribute|review|admin` makes one and prints it once.
`fooddb keys list` and `fooddb keys revoke NAME` manage them.

- `read`: the data routes, the snapshot export and the MCP read tools.
- `contribute`: `read`, plus label photos at `/v1/labels`.
- `review`: `contribute`, plus `/v1/review` and the MCP review tools.
- `admin`: `review`, plus the login to `/admin`.

Writes, the review queue and `/admin` always need a key. Reads need a key only when
`FOODDB__BACKEND__REQUIRE_KEY_FOR_READS=true`. The default is `false`, so a self-hosted read API
stays public. `/livez` and `/healthz` are always open. Each key has a rate limit per minute
(`FOODDB__BACKEND__RATE_LIMIT_PER_MINUTE`, default 60, or `--rate-limit`). Reads without a key have
the same limit per client IP. Over the limit, the API answers 429 with `Retry-After`. Behind
RapidAPI, a request with the listing's `X-RapidAPI-Proxy-Secret`
(`FOODDB__BACKEND__RAPIDAPI_PROXY_SECRET`) counts as a `read` key. See [deploy.md](deploy.md#api-keys).

## Get an API key on a hosted fooddb

Open `/portal` (for example `https://food-api.eait.fit/portal`), enter your email and open the
link that arrives. There you create read keys, see your credits and this month's requests, and buy a
pack: 100,000 requests for EUR 29.99, paid once through Stripe, with no expiry.
Each read with your key costs one credit. At zero the API answers 402 with a link to the portal. A
self-hosted setup can leave the portal off: it needs the Stripe and Resend settings in
[deploy.md](deploy.md#selling-access).

### A free key for a self-hosted Calodex

Someone who runs their own Calodex asks for a free read key in the portal: the "Free key for
self-hosted Calodex" card shows the terms, and the request reaches `/admin/key-requests` (and
`FOODDB__BACKEND__ADMIN_EMAIL`) where an admin approves or rejects it — there is no automatic issue.
An approved account claims the key from the same card, sees it once, and manages it like any key
(list, revoke, rotate); while the account holds fewer than two active free keys the card can mint
another, so a revoked or lost key gets replaced without asking again. Free keys come only from that
claim — the "Create a key" button keeps making the usual paid keys, approved or not. A free key is
read-only, capped at 1,000 requests and 5 snapshot exports a day (over it: 429 with `Retry-After`),
up to two active free keys, and its reads never draw a credit — they still count in "Requests this
month". The day counters belong to the account, so revoking a key and claiming or making another
does not reset them. A day-limited key shows its cap in `api_key.day_limit`; the day window resets
at UTC midnight. An admin can pause a self-host account on `/admin` (Self-host off): its keys keep
working, but it claims and requests nothing while off.

## MCP

The MCP server has the same reads as the REST API, and calls the same functions. Its tools are
`search_foods`, `get_product_by_barcode`, `get_food`, `get_record_product` and `health_report`,
plus the review tools `review_queue` (same `source`, `check`, `offset` and `detail` filters) and
`decide_review`, and `read_label` on stdio.
Each field carries its licence tag, as in REST. OFF data comes back only with `include_off: true`.

Two transports:

- **stdio**, for a local client: `fooddb mcp`. It needs `FOODDB__BACKEND__DATABASE_URL`. It is
  local and trusted, so it needs no API key.
- **Streamable HTTP** at `/mcp` on the API: `$API/mcp`. Send an API key in the `Authorization`
  header, as for REST. The read tools need what a REST read needs. `review_queue` and
  `decide_review` need the `review` scope.

Claude Code:

```bash
claude mcp add fooddb --env FOODDB__BACKEND__DATABASE_URL=postgresql://… -- uv run --directory /path/to/fooddb fooddb mcp
claude mcp add --transport http fooddb "$API/mcp" --header "Authorization: Bearer fdb_…"   # or over HTTP
```

Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "fooddb": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/fooddb", "fooddb", "mcp"],
      "env": {"FOODDB__BACKEND__DATABASE_URL": "postgresql://…"}
    }
  }
}
```

## Sync a local copy

A consumer that keeps its own copy of the catalog (eait does) syncs from the snapshot export. It
does not call the per-product endpoints. Customers may store what they fetch.

1. **Read the current snapshot.** `GET /v1/snapshots` returns one item: the snapshot's day,
   `built_at` and product count. Every build moves `built_at`, so sync when it changes.
2. **Export it.** `GET /v1/snapshots/{day}/export` returns NDJSON: one product per line, in the
   same shape as `GET /v1/foods/{id}`, with a licence tag on each field. `names` holds the naming
   record's names in other languages, one per language with its `origin` (`source` before `mt`)
   and `licence` — `{}` when the record has none. Only the current
   snapshot's day answers; any other day gets 404. The OFF layer (ODbL) is in the export only
   with `include=off`. Send `Accept-Encoding: gzip` for a gzipped body.
3. **Skip an unchanged snapshot.** Keep the `ETag`. Send it back in `If-None-Match`, and the API
   answers `304 Not Modified` with no body. The ETag holds `built_at`, so it changes on a rebuild.
4. **Load it.** Replace the local copy with the lines of the export in one transaction. A
   product that is not in the export is not in the snapshot any more: it was merged into another
   product, or it has no values.

```bash
curl "$API/v1/snapshots"
curl -H 'Accept-Encoding: gzip' -o snapshot.ndjson.gz "$API/v1/snapshots/2026-10-04/export?include=off"
fooddb export --include-off --out snapshot.ndjson.gz   # the same lines, from the database
```

The export is a read: it needs a `read` key when `FOODDB__BACKEND__REQUIRE_KEY_FOR_READS=true`.

## Read a label with your own Claude or Codex subscription

The MCP tool `read_label` reads a nutrition label photo into per-100 values on your machine. It
runs `claude -p` (Claude Code) or `codex exec` (Codex CLI) as a subprocess, so your own
subscription pays for the read. It works only over stdio (`fooddb mcp`), needs no API key, and
sends nothing to a fooddb server unless you ask it to.

1. Install Claude Code or Codex CLI, and log in once.
2. Add the server: `claude mcp add fooddb -- uv run --directory /path/to/fooddb fooddb mcp`.
   No database is necessary for `read_label`.
3. Give the client a photo. The tool takes the photo as base64 (JPEG, PNG or WebP, at most
   10 MiB), plus an optional `barcode` and `name`. `reader` is `claude-cli` (default),
   `codex-cli`, `openrouter` (with your own `FOODDB__BACKEND__LLM_API_KEY`) or `demo`. Set
   `FOODDB__BACKEND__LABEL_READER` to change the default.
4. To contribute the read, call the tool with `submit: true`. It posts the photo and the read to
   `FOODDB__BACKEND__SUBMIT_URL` with the `contribute` key in `FOODDB__BACKEND__SUBMIT_KEY`. The
   server does not read the photo again. Every value waits for review there.

A server reads photos itself through `POST /v1/labels`:

```bash
curl -H "Authorization: Bearer $KEY" -F photo=@label.jpg -F barcode=4006381333931 "$API/v1/labels"
# {"task": 17, "photo": "9f2c…", "record": "label:9f2c…"}
curl -H "Authorization: Bearer $KEY" "$API/v1/labels/17"   # pending, running, completed or failed
```

The worker reads the photo with OpenRouter (`FOODDB__BACKEND__LLM_API_KEY`, model
`FOODDB__BACKEND__LLM_MODEL`). Without a key, it uses the demo reader. The values become the
source record `label:<sha256>`. The checks run as for every source. A read below
`FOODDB__BACKEND__LABEL_CONFIDENCE_FLOOR` (default 0.9) waits for review in full. Reviewers see the
photo next to the values on the **Review** page in `/admin`.

## Brand uploads

A brand sends its own values with a label photo. The upload needs a key with the `contribute`
scope. Use the form at `/brands/upload` (paste the key in the password field), or post it:

```bash
curl -H "Authorization: Bearer $KEY" "$API/v1/brands/uploads" \
  -F photo=@label.jpg -F barcode=4006381333931 -F name="Acme Hummus" -F brand=Acme \
  -F basis=100g -F ENERC_KCAL=229 -F PROCNT=7.4 -F FAT=17.1 -F serving_g=30
```

The fields are `barcode`, `name`, `brand`, `basis`, one field for each INFOODS code (`ENERC_KCAL`,
`ENERC_KJ`, `PROCNT`, `FAT`, `CHOCDF`, `CHOAVL`, `SUGAR`, `FASAT`, `FIBTG`, `NA`), `serving_text`,
`serving_g` and `photo`. The values become the source record `brand:<gtin14>`. The GS1 check
(`FOODDB__BACKEND__GS1_VERIFIER`) has only the backend `none`. Thus every value waits for review,
and nothing from the upload is served until a reviewer accepts a value. Reviewers see the photo next
to the values on the **Review** page in `/admin`.

## Review and admin

A value that fails a check waits in the review queue, and the last accepted value keeps being
served. Make a key with the `review` scope, then read and decide:

```bash
KEY=$(fooddb keys create --name me --scope review)     # printed once; only its hash is stored
curl -H "Authorization: Bearer $KEY" "$API/v1/review"  # values a failed check held back
curl -X POST "$API/v1/review/42" -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
     -d '{"decision": "reject", "by": "kirill", "note": "10x typo"}'
```

`GET /v1/review` takes `source`, `check`, `offset` and `detail` (each record's latest values and a
line per failed check); `GET /v1/review/facets` counts the queue per check and per source, so a
slice can be chosen before it is paged. A decision is stored under `by`, plus the key's name when
the two differ. `fooddb-review` wraps all of this for an agent — one stdlib-only file, the key in
`FOODDB__REVIEW__KEY` — see [the README](../README.md#review-by-an-agent).

The review queue is also in a browser at `$API/admin`. Sign in with an `admin` key. The
landing page is a dashboard, and the menu has **Review**, **Platform** and **Customers** sections. API keys and `/admin` need `FOODDB__BACKEND__SECRET_KEY`: it keys the stored key hashes and signs the
admin login cookie.

The same login opens four more pages: **Overview** (counts per source and layer, snapshot, dump,
credits), **Jobs** (the pq queue with errors, schedules, fetch runs, freshness, and **Run now**
buttons), **Requests** (the request log: per hour or day, by status, key and route, p50 and p95)
and **Users** (accounts, credits, keys; grant credits, set unlimited, revoke a key). Each action is a
POST form with a CSRF token. The request log keeps the route template, never the URL or query,
and `FOODDB__BACKEND__REQUEST_LOG_DAYS` (default 30) sets how long.

## Fix a wrong merge

Matching merges products above the match threshold with no human step, and logs each merge. To
undo a wrong merge, split the records out of the product:

```bash
curl -X POST "$API/v1/products/1234/split" -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"food_ids": ["off:04006381333931"], "by": "kirill", "note": "two different recipes"}'
```

The records go back to the product id they had before the merge, so old links to that id work
again. When the log has no such id, they get a new product. Matching never joins the moved records
and the remaining records again. The served values follow the split at the next snapshot build.
Agents call the MCP tool `split_product`. In the admin, open **Merge & group log** at
`/admin` and press **Split** on the merge row.

`fooddb match train` estimates the Splink weights on the current data and saves the model to
`FOODDB__BACKEND__MATCH_MODEL`. Matching uses that model from its next run. Without it, matching
uses the hand-set weights.

## ODbL dump of the Open Food Facts layer

Each month fooddb publishes the Open Food Facts part of its data as an ODbL dump. A line is one
product with an OFF record: its fooddb id, its `off:` record ids, and only the fields and values
tagged `ODbL-1.0`. The dumps need no API key, also when reads need one. They count against the
rate limit.

```bash
curl "$API/v1/dumps"                                    # manifests: day, products, size, sha256, licence
curl -OJ "$API/v1/dumps/fooddb-off-odbl-2026-09-30.ndjson.gz"
fooddb dump odbl --out dumps/                           # write one now, from the current snapshot
```

The worker writes a dump on the 1st of each month at 04:00 UTC and keeps the newest 3. Use of the
dump comes with the ODbL attribution and share-alike obligation: see
[data-licence.md](data-licence.md).

## Fetchers and schedules

| Fetcher | Source | Licence | Schedule |
|---|---|---|---|
| `fdc` foundation, sr_legacy, survey (FNDDS) | USDA FoodData Central bulk JSON | CC0 | weekly check (USDA releases twice a year) |
| `fdc` branded | USDA FoodData Central Branded Foods (~3 GB JSON, streamed) | CC0 | weekly check, only with `FOODDB__BACKEND__FETCH_FDC_BRANDED=true` |
| `table` bls | BLS, German food composition table (Max Rubner-Institut), Excel in a zip from blsdb.de | CC BY 4.0, attribution | weekly check |
| `table` ciqual | CIQUAL, French food composition table (ANSES), Excel from Zenodo | CC BY 4.0, attribution | weekly check |
| `table` fineli | Fineli, Finnish food composition database (THL), zip of CSV | CC BY 4.0, attribution | weekly check, only with `FOODDB__BACKEND__FETCH_FINELI=true` |
| `table` cofid | CoFID, UK composition of foods integrated dataset (Public Health England), Excel | OGL v3.0, attribution | weekly check |
| `table` frida | Frida, Danish food composition database (DTU), Excel from DTU Data | CC BY 4.0, attribution | weekly check |
| `table` matvaretabellen | Matvaretabellen, Norwegian food composition table, JSON API | NLOD 2.0, attribution | weekly check |
| `table` mext | Standard Tables of Food Composition in Japan, 8th edition, 2023 supplement (MEXT), three Excel files | free use, cite the source | weekly check |
| `table` tfda | Taiwan food nutrient database (TFDA), CSV in a zip, found through data.gov.tw | Open Government Data License 1.0, attribution | weekly check |
| `off` | Open Food Facts daily delta files | ODbL, `off` layer | every 6 hours |
| `off-dump` | Open Food Facts full dump (~13 GB, streamed) | ODbL, `off` layer | manual (`fooddb run off-dump`), deltas keep it current |
| `off-images` | Photo references (not photos) of OFF records with pending values, from OFF's API at 7.5 products a minute | – | manual (`fooddb run off-images`), for the Review page |
| `match` | Splink product matching | – | after every fetch that added data |
| `snapshot` | Nightly snapshot of resolved values | – | 02:30 daily |
| `odbl-dump` | ODbL dump of the OFF layer, of the current snapshot | ODbL | 04:00 on the 1st of each month |
