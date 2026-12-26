"""fooddb CLI: migrate, run the worker, the API and the MCP server, enqueue fetches, export a snapshot, look things up."""

import json
from pathlib import Path

import typer
from sqlalchemy import text

app = typer.Typer(no_args_is_help=True)
ROOT = Path(__file__).resolve().parents[2]


@app.command()
def migrate() -> None:
    """Apply fooddb's and pq's migrations."""
    from alembic import command
    from alembic.config import Config

    from fooddb.jobs import queue

    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    queue().run_db_migrations()
    typer.echo("migrated")


@app.command()
def worker() -> None:
    """Register periodic fetches and process jobs until stopped."""
    from datetime import timedelta

    from loguru import logger
    from pq.logging import configure_logging
    from pq.worker import run_worker

    from fooddb import ingest
    from fooddb.jobs import RUNTIME, queue, reap_orphans, schedule

    from fooddb.db import engine

    configure_logging()
    # A deploy recreate SIGKILLs the worker before its drain can close a running task: the row
    # stays RUNNING and this boot's upsert of it would only park, so the bootstrap fetch the
    # deploy added would never retry. One worker owns the queue — reap what the last one left.
    reap_orphans()
    if n := ingest.fail_abandoned():
        logger.warning(f"closed {n} fetch runs a dead worker left running")
    schedule()
    # The parent forks every task: it must hold no pooled connection a child would inherit
    # (psycopg then collides on prepared statements across processes).
    engine().dispose()
    # The reaper fails a task RUNNING longer than this, and a parked upsert of it may then start next to the live run:
    # it must outlast the longest task.
    run_worker(queue(), max_runtime=3600, stale_task_timeout=timedelta(seconds=max(RUNTIME.values()) + 3600))


@app.command()
def serve(port: int = typer.Option(None, help="default: $FOODDB__BACKEND__API_PORT, else 9640"), reload: bool = False) -> None:
    """Run the REST API."""
    import os

    import uvicorn

    port = port or int(os.environ.get("FOODDB__BACKEND__API_PORT", "9640"))
    host = os.environ.get("FOODDB__BACKEND__API_HOST", "127.0.0.1")  # 0.0.0.0 inside a container
    uvicorn.run("fooddb.api:app", host=host, port=port, reload=reload, proxy_headers=True,
                forwarded_allow_ips=os.environ.get("FOODDB__BACKEND__FORWARDED_ALLOW_IPS"))


@app.command()
def mcp() -> None:
    """Run the MCP server on stdio, for a local MCP client (Claude Desktop, Claude Code)."""
    from fooddb.api import mcp as server

    server.run("stdio")


@app.command()
def enqueue(
    fetcher: str = typer.Argument(help="off | off-dump | off-images | fdc | table | match | groups | recipes | snapshot | odbl-dump"),
    max_files: int = typer.Option(1, help="off: newest N delta files"),
    limit: int = typer.Option(0, help="off-images: at most N records (0: all)"),
    dataset: str = typer.Option("foundation", help="fdc: foundation | sr_legacy | survey | branded"),
    source: str = typer.Option("ciqual", help="table: bls | ciqual | cofid | fineli | frida | matvaretabellen | mext | tfda"),
) -> None:
    """Queue a fetch for the worker."""
    from fooddb.jobs import enqueue as _enqueue

    kwargs = {"off": {"max_files": max_files}, "off-images": {"limit": limit or None}, "fdc": {"dataset": dataset},
              "table": {"source": source}}.get(fetcher, {})
    typer.echo(f"queued task {_enqueue(fetcher, **kwargs)}")


@app.command()
def run(
    job: str = typer.Argument(help="off | off-dump | off-images | fdc | table | match | groups | recipes | snapshot | odbl-dump"),
    limit: int = typer.Option(0, help="off-images: at most N records (0: all)"),
    dataset: str = typer.Option("foundation", help="fdc: foundation | sr_legacy | survey | branded"),
    source: str = typer.Option("ciqual", help="table: bls | ciqual | cofid | fineli | frida | matvaretabellen | mext | tfda"),
    full: bool = typer.Option(False, "--full", help="snapshot: rewrite every product, not just the changed ones"),
    force: bool = typer.Option(False, "--force", help="table, fdc, off-dump: load again even when this release is already loaded"),
    dry: bool = typer.Option(False, "--dry", help="groups: count only, no writes"),
) -> None:
    """Run a job in this process instead of queueing it: for loads longer than the worker's
    per-task timeout (the full OFF dump takes hours)."""
    from pq.logging import configure_logging

    from fooddb import jobs

    configure_logging()
    kwargs = {"off-images": {"limit": limit or None}, "fdc": {"dataset": dataset}, "table": {"source": source},
              "snapshot": {"full": full}, "groups": {"dry": dry}}.get(job, {})
    if force and job in ("table", "fdc", "off-dump"):
        kwargs["force"] = True
    {"off": jobs.fetch_off_deltas, "off-dump": jobs.fetch_off_dump, "fdc": jobs.fetch_fdc, "table": jobs.fetch_table,
     "match": jobs.match_products, "groups": jobs.group_products, "snapshot": jobs.build_snapshot,
     "odbl-dump": jobs.dump_odbl, "off-images": jobs.backfill_off_images, "recipes": jobs.build_recipes}[job](**kwargs)


names_app = typer.Typer(no_args_is_help=True, help="Names a record carries beyond its own.")
app.add_typer(names_app, name="names")


@names_app.command("load-mt")
def names_load_mt() -> None:
    """Sync the agent-written names of data/names/mt/*.tsv into food_name (origin='mt'). Idempotent."""
    from fooddb.names import load_mt

    typer.echo(json.dumps(load_mt()))


match_app = typer.Typer(no_args_is_help=True, help="Product matching.")
app.add_typer(match_app, name="match")


@match_app.command("train")
def match_train(out: Path = typer.Option(None, help="model file; default: $FOODDB__BACKEND__MATCH_MODEL")) -> None:
    """Estimate the Splink m/u probabilities on the current records and save the model. Matching
    uses the model at $FOODDB__BACKEND__MATCH_MODEL from its next run."""
    import os

    from fooddb import match

    path = out or os.environ.get("FOODDB__BACKEND__MATCH_MODEL")
    if not path:
        typer.echo("set FOODDB__BACKEND__MATCH_MODEL or pass --out", err=True)
        raise typer.Exit(1)
    match.train(str(path))
    typer.echo(f"wrote {path}")


@app.command()
def recipes(take_back: str = typer.Option(None, help="slug: return the values this dish got from the checks alone to the review queue")) -> None:
    """The recipe layer's review list: each dish's formulation, citation and computed values."""
    from fooddb import recipes as r

    if take_back:
        if not (n := r.take_back(take_back)):
            typer.echo(f"{take_back}: nothing taken back; no such dish, or no value it got from the checks alone", err=True)
            raise typer.Exit(1)
        typer.echo(f"{take_back}: {n} values back in the review queue, out of service from the next snapshot")
        return
    typer.echo(r.report())


@app.command()
def status() -> None:
    """Row counts, recent fetch runs and queue state."""
    from fooddb.db import engine

    with engine().connect() as conn:
        for layer, n in conn.execute(text("select layer, count(*) from food group by layer order by layer")):
            typer.echo(f"foods[{layer}]: {n}")
        typer.echo(f"observations: {conn.execute(text('select count(*) from observation')).scalar_one()}")
        for r in conn.execute(text(
            "select fetcher, ref, code, status, foods, observations, finished_at from fetch_run order by id desc limit 5"
        )):
            typer.echo(f"run {r.fetcher} {r.ref} code={r.code} {r.status} foods={r.foods} obs={r.observations} {r.finished_at}")
        for r in conn.execute(text("select status, count(*) from pq_tasks group by status")):
            typer.echo(f"pq tasks {r.status}: {r.count}")


@app.command()
def export(
    include_off: bool = typer.Option(False, help="add the Open Food Facts layer (ODbL)"),
    out: Path = typer.Option(..., help="NDJSON file, gzipped when the name ends in .gz"),
) -> None:
    """Write the current snapshot as NDJSON, one product per line: the same lines as the export endpoint."""
    from fooddb import export as ex

    snap = ex.current()
    if snap is None:
        typer.echo("no snapshot yet", err=True)
        raise typer.Exit(1)
    chunks = ex.lines(snap["day"], "off" if include_off else None)
    with out.open("wb") as f:
        for chunk in ex.gzipped(chunks) if out.suffix == ".gz" else chunks:
            f.write(chunk)
    typer.echo(f"wrote {out}")


dump_app = typer.Typer(no_args_is_help=True, help="Data dumps.")
app.add_typer(dump_app, name="dump")


@dump_app.command("odbl")
def dump_odbl(out: Path = typer.Option(None, help="directory; default: $FOODDB__BACKEND__DUMP_DIR, else ./dumps")) -> None:
    """Write the ODbL dump of the Open Food Facts layer of the current snapshot, with its manifest.
    Keeps the newest $FOODDB__BACKEND__DUMP_KEEP dumps (default 3) in the directory."""
    from fooddb import dump

    m = dump.write(out)
    if m is None:
        typer.echo("no snapshot yet", err=True)
        raise typer.Exit(1)
    typer.echo(f"wrote {m['name']}: {m['products']} products, {m['size']} bytes")


keys = typer.Typer(no_args_is_help=True, help="API keys: scopes read, contribute (implies read), review (implies both), admin (implies all).")
app.add_typer(keys, name="keys")


@keys.command("create")
def keys_create(
    name: str = typer.Option(..., help="who holds the key, e.g. eait"),
    scope: list[str] = typer.Option(["read"], help="read | contribute | review | admin; repeat for several"),
    rate_limit: int = typer.Option(None, min=1, help="requests per minute; default $FOODDB__BACKEND__RATE_LIMIT_PER_MINUTE"),
) -> None:
    """Create a key and print its token. The token is shown only this once: only its hash is stored."""
    from fooddb import auth

    try:
        typer.echo(auth.create(name, scope, rate_limit))
    except ValueError as e:
        raise typer.BadParameter(str(e), param_hint="--scope")


@keys.command("list")
def keys_list() -> None:
    """Every key with its scopes, rate limit and last use. Tokens are not stored, so not shown."""
    from fooddb import auth

    for k in auth.keys():
        state = f"revoked {k['revoked_at']:%Y-%m-%d}" if k["revoked_at"] else "active"
        typer.echo(f"{k['id']}\t{k['name']}\t{','.join(k['scopes'])}\t{k['rate_limit'] or 'default'}/min\t"
                   f"{state}\tlast used {k['last_used_at'] or 'never'}")


@keys.command("revoke")
def keys_revoke(name: str) -> None:
    """Revoke the active key with this name. It stops working on the next request."""
    from fooddb import auth

    if not auth.revoke(name):
        typer.echo(f"no active key named {name}", err=True)
        raise typer.Exit(1)
    typer.echo(f"revoked {name}")


accounts = typer.Typer(no_args_is_help=True, help="Developer accounts of the portal: their credits and the unlimited flag.")
app.add_typer(accounts, name="accounts")


@accounts.command("list")
def accounts_list() -> None:
    """Every account with its credits."""
    from fooddb import accounts as store

    for a in store.listing():
        typer.echo(f"{a['id']}\t{a['email']}\t{a['credits']} credits\t{'unlimited' if a['unlimited'] else 'metered'}\t{a['created_at']:%Y-%m-%d}")


@accounts.command("grant")
def accounts_grant(email: str, credits: int = typer.Argument(..., min=1)) -> None:
    """Add credits to the account of this email, creating the account when it does not exist."""
    from fooddb import accounts as store

    typer.echo(f"{email.strip().lower()}: {store.grant(email.strip().lower(), credits)} credits")


@accounts.command("set-unlimited")
def accounts_set_unlimited(email: str, off: bool = typer.Option(False, "--off", help="turn it off again")) -> None:
    """Exempt the account from credits: its reads are counted but never refused. Creates the account when absent."""
    from fooddb import accounts as store

    store.set_unlimited(email.strip().lower(), not off)
    typer.echo(f"{email.strip().lower()}: unlimited {'off' if off else 'on'}")


@app.command()
def lookup(barcode: str, include_off: bool = True) -> None:
    """Look up a product by barcode."""
    from fooddb import gtin, search

    code = gtin.normalize(barcode)
    items = search.by_barcode(code, "off" if include_off else None) if code else []
    if not items:
        typer.echo(f"{barcode}: " + ("product not found" if code else "not a valid global GTIN"), err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps({"items": items}, default=str, indent=2))


@app.command()
def search(query: str, limit: int = typer.Option(5, min=1, max=100), include_off: bool = typer.Option(False, help="add the Open Food Facts layer (ODbL)"),
           country: str | None = typer.Option(None, help="prefer that country's sources (ISO 3166-1 alpha-2)")) -> None:
    """Search foods by name."""
    from fooddb import search as find

    items = find.by_name(query, "off" if include_off else None, limit, country)
    typer.echo(json.dumps({"items": items}, default=str, indent=2))
