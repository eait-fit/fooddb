"""`./dev clean` — remove everything stale this repo leaves behind, in one pass.

    python scripts/dev_clean.py           dry run: each thing it would remove, its reason and
                                          size; nothing is removed
    python scripts/dev_clean.py --yes     applies the listed steps; non-zero on a failed step;
                                          the last line is the space freed
    python scripts/dev_clean.py retire <path> [--force | --decide=delete|keep|stash]
                                          retire ONE worktree (the fleet's `retire` hook)

Ported from calodex_app's `./dev clean` (scripts/dev-ls clean + worktree-sweep) and the
kirmalyshev/calodex port (#1073). Same `KEEP|STALE <path> <reason>` verdict shape, so one fleet
host reads both the same way. What is kept is the part this repo has: worktrees, their stacks,
their databases and their caches. Simulators, DerivedData and Maestro runs do not exist here.

STALE needs ALL of: not the main checkout, not the one you stand in, a clean tree (untracked
files count, ignored ones do not), no process rooted in it other than its own `./dev` services,
every commit on a remote, and merged — the tip on origin/main, every patch in it (a squash
leaves no ancestry), or its PR merged or closed. A question that cannot be answered is a KEEP:
"git did not answer" and "nothing to lose" must not resolve the same way when the next step
drops a database.

RETIRING IS THE TARGET WORKTREE'S OWN COMMANDS: its `./dev down`, its `scripts/db.sh drop
--yes`, its `scripts/dev_env.py clean`, then `git worktree remove` — never `--force` for a tree
that stands, so git itself refuses one that changed since the verdict. A plan is built from
what the target HAS: a worktree branched before a script existed cannot run it, and no
`.env.worktree` means no database names — `db.sh`'s own fallback is the MAIN database, so a
defaulted name is never a step.

ALSO SWEPT (the issue's correction): what `dumps/` holds in a dev tree is regenerable —
half-written `.part` files, dump files beyond the newest `DUMP_KEEP` days, stale
`fooddb-match-*` work dirs (only while no fooddb process runs out of that tree), anything a
hand download left there, and a dangling `fooddb_dumps` dev volume.

NEVER: the main checkout, its `fooddb` database and the `fooddb-pg18` volume, `data/`
(tracked name lists — the size is shown, it is not removed), `.env` files of live trees, a
match work folder a live run uses, anything of another project, anything on the production
host.

Stdlib only: this runs where `uv sync` has not.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_env  # noqa: E402  (sibling script: worktrees(), read_env(), test_db_name_for)

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = dev_env.ENV_FILE
SLOT_FILE = dev_env.SLOT_FILE
CACHE_DIRS = (".pytest_cache", ".ruff_cache", ".mypy_cache")
DUMP_PREFIX = "fooddb-off-odbl-"
DUMP_KEEP = 3                    # FOODDB__BACKEND__DUMP_KEEP's default; the app keeps this many
SERVICE_NEEDLE = re.compile(r"(^|/)fooddb (serve|worker)( |$)")
COMPOSE_PROJECT = os.environ.get("FOODDB_CLEAN_COMPOSE_PROJECT", "fooddb")
PG_CONTAINER = os.environ.get("FOODDB_CLEAN_PG_CONTAINER", "fooddb-db")
# Test seam: with this set, every external resource (the shared Postgres, docker, the
# machine-wide uv cache) answers SKIP — the filesystem plan still runs for real.
NO_MACHINE = bool(os.environ.get("FOODDB_CLEAN_NO_MACHINE"))
UV_PRUNE_TIMEOUT = 120


# ── Little IO helpers ────────────────────────────────────────────────────────

def sh(args: list[str], cwd: Path | str = ROOT) -> str | None:
    """stdout on success, else None — None is 'could not ask', never an empty answer."""
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def du_kb(path: Path) -> int | None:
    out = sh(["du", "-sk", "-x", str(path)])
    return int(out.split()[0]) if out else None


def size(kb: int | None) -> str:
    if kb is None:
        return "size unknown"
    n = float(kb)
    for unit in ("K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n:.1f}{unit}" if unit != "K" else f"{int(n)}K"
        n /= 1024
    return f"{n:.0f}K"


def repo_worktrees() -> list[tuple[Path, str]]:
    try:
        trees = dev_env.worktrees()
    except subprocess.CalledProcessError:
        trees = []
    if not trees:
        raise SystemExit("dev clean: this is not a checkout of the fooddb repository")
    return trees


# ── The verdict (pure — tested on facts, not on this machine) ────────────────

@dataclass
class Facts:
    blocker: str | None
    exists: bool
    procs: list[str] | None       # rooted in the tree, not its own ./dev services; None = unreadable
    merged: str | None            # why it is merged, or None
    unpushed: int | None          # commits on no remote; None = unreadable
    note: str | None = None       # a better KEEP reason than "unmerged" (open PR, untouched tree)


def verdict(f: Facts) -> tuple[bool, str]:
    if f.blocker:
        return False, f.blocker
    # Nothing left to lose: the entry is all there is, and retire clears just that entry.
    if not f.exists:
        return True, "directory gone"
    if f.procs is None:
        return False, "its processes could not be listed"
    if f.procs:
        return False, f"live process: {', '.join(f.procs)}"
    if f.unpushed is None:
        return False, "its unpushed commits could not be counted"
    if f.unpushed > 0:
        return False, f"{f.unpushed} unpushed commit(s)"
    if f.merged is None:
        return False, f.note or "unmerged"
    return True, f.merged


def dirty_count(path: Path) -> int | None:
    # Pinned, because config can hide work: `status.showUntrackedFiles=no` in a user's
    # gitconfig makes a tree full of new files read as clean, and retire then removes it.
    out = sh(["git", "-c", "status.showUntrackedFiles=normal", "-C", str(path),
              "status", "--porcelain", "--ignore-submodules=none"])
    if out is None:
        return None
    t = out.strip()
    return 0 if t == "" else len(t.splitlines())


def retire_blocker(path: Path, exists: bool, main: Path, cwd: Path,
                   all_paths: list[Path], claimed_dbs: set[str]) -> str | None:
    if path == main:
        return "it is the main worktree"
    if path == cwd or str(cwd).startswith(str(path) + "/"):
        return "you are standing in it"
    # A worktree nested under an ignored dir of this one is invisible to `git status` — the
    # parent's removal would take it and its uncommitted work with it.
    nested = next((p for p in all_paths
                   if p != path and str(p).startswith(str(path) + "/")), None)
    if nested:
        return f"it holds another worktree ({nested})"
    # A husk IS a refusal: git cannot remove a registration whose directory stands without
    # its `.git` file; deleting that directory is not a step this command runs.
    if exists and not (path / ".git").exists():
        return "its .git file is gone, so git cannot remove it; delete the directory by hand"
    if not exists:
        return None
    dirty = dirty_count(path)
    if dirty is None:
        return "its git status could not be read"
    if dirty > 0:
        return f"it has {dirty} uncommitted change{'' if dirty == 1 else 's'}"
    # An env file copied from another tree names a foreign database; `db.sh` would drop THAT.
    problem = env_db_problem(path, claimed_dbs)
    if problem:
        return f"its .env.worktree {problem} — its env is wrong; fix it by hand"
    return None


# ── Databases (pure) ─────────────────────────────────────────────────────────

def is_slot_db(name: str) -> bool:
    """A name `dev_env.py` can make for a worktree: `fooddb_<slug>` with no `__` in the slug
    (the slug folds every run of separators to one `_`), plus the `__test` suffix. Anything
    else — `fooddb` itself, `fooddb__gate_*`, a hand-made scratch database — is not a
    worktree's and is not this command's to drop."""
    dev = name[:-len("__test")] if name.endswith("__test") else name
    slug = dev.removeprefix("fooddb_")
    return slug != dev and slug != "" and not slug.startswith("_") and "__" not in slug


def orphan_dbs(candidates: list[str], live: set[str]) -> list[str]:
    return [d for d in candidates if is_slot_db(d) and d not in live]


# The tables a person can write: merges decided by a reviewer (`by` is set), link refusals,
# names that did not come out of the `mt` pipeline. Fetched data, automatic merges and
# dev-stack rows (accounts, keys, admin audit) are regenerable or routine — not this check.
HAND_TABLES = {
    "merge_log": '"by" is not null',
    "cannot_link": "true",
    "food_name": "origin <> 'mt'",
    "observation": "reviewed_by is not null",
}


def db_human_rows(db: str) -> dict[str, int] | None:
    """Hand-made row counts per table, or None when the database cannot be asked.
    A table the schema predates counts -1; only tables that exist are counted, because a
    `from missing_table` fails at parse time even behind a guard."""
    psql = ["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", "fooddb", "-d", db]
    names = "union all ".join(f"select '{t}'" for t in HAND_TABLES)
    out = sh([*psql, "-c",
              f"select t, to_regclass(t) is not null from ({names}) v(t)"], cwd=ROOT)
    if out is None:
        return None
    present = {l.split("|")[0] for l in out.splitlines() if l.endswith("|t")}
    cols = " union all ".join(
        f"select '{t}', count(*) from {t} where {HAND_TABLES[t]}" for t in present)
    out = sh([*psql, "-c", cols or "select 1 where false"], cwd=ROOT)
    if out is None:
        return None
    rows = {l.split("|")[0]: int(l.split("|")[1]) for l in out.splitlines() if "|" in l}
    return {t: rows.get(t, -1) for t in HAND_TABLES}


def db_verdict(name: str, nbytes: int, human: dict[str, int] | None) -> tuple[bool, str]:
    """(droppable, reason) for an orphan slot database. A dev database that could hold
    hand-made work is a KEEP — the size is shown either way."""
    if name.endswith("__test"):
        return True, "no worktree names it; a test database"
    if human is None:
        return False, "no worktree names it, but its tables could not be read — keeping it"
    made = [f"{t}: {n}" for t, n in human.items() if n > 0]
    if made:
        return False, ("no worktree names it, but it holds hand-made rows "
                       f"({', '.join(made)}) — keeping it")
    return True, "no worktree names it; merge decisions, link refusals and approved names are empty"


# ── Branches (pure) ──────────────────────────────────────────────────────────

def branch_reason(name: str, tip: str, checked_out: dict[str, str],
                  on_main: bool, cherry_clean: bool, merged_pr: int | None) -> str | None:
    """Why a local branch is merged — or None, which keeps it. A branch checked out anywhere
    is never a deletion candidate; a merged PR must have had this very tip (a reused name is
    not merged)."""
    if name in checked_out:
        return None
    if on_main:
        return "tip is on origin/main"
    if cherry_clean:
        return "every commit is in origin/main"
    if merged_pr is not None:
        return f"PR #{merged_pr} merged at this tip"
    return None


# ── Leftover processes (pure) ────────────────────────────────────────────────

def leftover_pids(procs: list[tuple[int, str, str]], gone_roots: list[str],
                  needle: re.Pattern = SERVICE_NEEDLE) -> list[tuple[int, str]]:
    """A retired worktree's dev-server leftovers: proved ours by the `fooddb serve|worker`
    needle AND by a cwd under a path git listed that no longer exists. Anything else — a
    foreign tool, a live tree — is not this command's to signal."""
    out = []
    for pid, cmd, cwd in procs:
        root = next((g for g in gone_roots if cwd == g or cwd.startswith(g + "/")), None)
        if root and needle.search(cmd):
            words = cmd.split()
            label = f"{words[0].split('/')[-1]} {words[1]}" if len(words) > 1 else words[0]
            out.append((pid, f"{label} rooted in retired worktree {root}"))
    return out


# ── The retire plan ──────────────────────────────────────────────────────────

@dataclass
class Step:
    label: str
    cmd: list[str]
    cwd: Path


def db_names_of(path: Path) -> list[str]:
    """This worktree's database names AS WRITTEN — `db.sh` reads the file, so a hand-edited
    `FOODDB_TEST_DB_NAME` is what it would drop, not what `test_db_name_for` derives.
    Never a default: `db.sh` falls back to the MAIN database without a `.env.worktree`."""
    env = dev_env.read_env(path)
    dev = env.get("FOODDB_DB_NAME")
    if not dev:
        return []
    return [dev, env.get("FOODDB_TEST_DB_NAME") or dev_env.test_db_name_for(dev)]


def env_db_problem(path: Path, claimed: set[str]) -> str | None:
    """Why this tree's env file cannot be trusted for a `db.sh drop`: a test name that is
    not the derived one, a non-slot name, or a name another live tree claims. `db.sh drop`
    drops every name the file holds, so one bad name vetoes the step — and the retire."""
    env = dev_env.read_env(path)
    dev = env.get("FOODDB_DB_NAME")
    if not dev:
        return None
    test = env.get("FOODDB_TEST_DB_NAME")
    if test and test != dev_env.test_db_name_for(dev):
        return f"its test name {test} is not the derived one"
    for d in (dev, test or dev_env.test_db_name_for(dev)):
        if not is_slot_db(d):
            return f"it names {d}, not a worktree database"
        if d in claimed:
            return f"it names {d}, a database another tree claims"
    return None


def retire_plan(path: Path, here: Path, exists: bool, claimed: set[str]) -> list[Step]:
    """The same order `./dev retire` runs, built from what the target worktree HAS.
    `claimed` holds database names other worktrees (and main) own: a name that fails
    `is_slot_db` or is claimed is never a drop step."""
    if not exists:
        return [Step("clear the stale worktree entry",
                     ["git", "worktree", "remove", "--force", str(path)], here)]
    steps = []
    if (path / "dev").exists() and (path / ".dev").exists():
        steps.append(Step("stop the stack", [str(path / "dev"), "down"], path))
    # `db.sh drop` drops every name the env file holds, so one foreign name vetoes the
    # whole step — filtering the list would still hand it the foreign name.
    names = db_names_of(path)
    dbs = names if names and env_db_problem(path, claimed) is None else []
    if dbs and (path / "scripts" / "db.sh").exists():
        steps.append(Step(f"drop the databases {' and '.join(dbs)}",
                          ["sh", "scripts/db.sh", "drop", "--yes"], path))
    if (path / "scripts" / "dev_env.py").exists() and \
            ((path / ENV_FILE).exists() or (path / SLOT_FILE).exists()):
        steps.append(Step("remove its env files",
                          ["uv", "run", "--no-project", "python", "scripts/dev_env.py", "clean"], path))
    steps.append(Step("remove the worktree", ["git", "worktree", "remove", str(path)], here))
    return steps


# ── Machine facts ────────────────────────────────────────────────────────────

def cwds() -> dict[int, str] | None:
    """Every process's working directory; None when lsof cannot answer (an EMPTY answer is
    the failure — this very process always has a cwd)."""
    # From /, not the default cwd: lsof lists itself, and a cwd inside the repo would read
    # as a live process rooted in a tree — the very thing this scan is there to rule out.
    r = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fpn"], cwd="/",
                       capture_output=True, text=True)
    out: dict[int, str] = {}
    pid = 0
    for line in r.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            out[pid] = line[1:].removesuffix(" (deleted)")
    return out or None


def process_table() -> dict[int, tuple[int, str]]:
    out = {}
    for line in (sh(["ps", "-eo", "pid=,ppid=,command="]) or "").splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(.*)", line)
        if m:
            out[int(m[1])] = (int(m[2]), m[3])
    return out


def own_service_pids(path: Path, ps: dict[int, tuple[int, str]],
                     dirs: dict[int, str] | None) -> set[int]:
    """The tree's live `./dev` services and everything under them: `./dev down` stops those.
    A pidfile is never trusted on its own — the pid must be alive, run the service needle,
    AND be rooted in this tree, or a recycled pid excuses an agent's shell."""
    own = set()
    if dirs is not None:
        for pidfile in (path / ".dev").glob("*.pid"):
            try:
                pid = int(pidfile.read_text().strip())
            except (OSError, ValueError):
                continue
            cwd = dirs.get(pid, "")
            if SERVICE_NEEDLE.search(ps.get(pid, (0, ""))[1]) and \
                    (cwd == str(path) or cwd.startswith(str(path) + "/")):
                own.add(pid)
    grew = True
    while grew:
        grew = False
        for pid, (ppid, _cmd) in ps.items():
            if ppid in own and pid not in own:
                own.add(pid)
                grew = True
    return own


def slug_of(path: Path) -> str | None:
    url = (sh(["git", "-C", str(path), "remote", "get-url", "origin"]) or "").strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?$", url)
    return m[1] if m else None


def pr_states(slug: str | None) -> dict[str, dict]:
    """branch → {"open": number} and/or {"closed": (number, 'merged'|'closed', head sha)}.
    An open PR always wins for keep-ness; a merged/closed PR only counts at THIS tip."""
    out: dict[str, dict] = {}
    if not slug:
        return out
    text = sh(["gh", "pr", "list", "-R", slug, "--state", "all", "--limit", "1000",
               "--json", "headRefName,state,number,headRefOid"])
    try:
        rows = json.loads(text or "[]")
    except ValueError:
        return out
    for pr in rows:
        e = out.setdefault(pr["headRefName"], {})
        if pr["state"] == "OPEN":
            e.setdefault("open", pr["number"])
        elif pr["state"] in ("MERGED", "CLOSED"):
            if e.get("closed", (0, "", ""))[1] != "merged":
                e["closed"] = (pr["number"], pr["state"].lower(), pr["headRefOid"])
    return out


FRESH_TREE_SECONDS = 72 * 3600


def merged_reason(path: Path, branch: str, prs: dict[str, dict]) -> tuple[str | None, str | None]:
    """(why-merged, keep-note). A PR proves merged only at THIS head; an open PR is a keep;
    a tree with no commits of its own is kept while it is young — a spawn or a paused agent
    looks exactly like one."""
    suffix = "" if branch in ("", "HEAD") else f" ({branch})"
    head = (sh(["git", "-C", str(path), "rev-parse", "HEAD"]) or "").strip()
    entry = prs.get(branch, {})
    if entry.get("open"):
        return None, f"its PR #{entry['open']} is still open"
    pr = entry.get("closed")
    if pr and pr[2] == head:
        return f"PR #{pr[0]} {pr[1]}{suffix}", None
    own = sh(["git", "-C", str(path), "rev-list", "--count", "origin/main..HEAD"])
    if own is not None and int(own.strip()) == 0 and head:
        # own==0 covers two trees: one whose side commits were merged, and one that was
        # never used — its HEAD is a main-line commit. The second is kept while it is young:
        # between spawn and the agent's first commit it is indistinguishable from finished.
        fp = sh(["git", "-C", str(path), "rev-list", "--first-parent", "origin/main"])
        if fp is not None and head in fp.splitlines():
            try:
                age = time.time() - (path / ".git").stat().st_ctime
            except OSError:
                age = FRESH_TREE_SECONDS
            if age < FRESH_TREE_SECONDS:
                return None, f"no work of its own yet (added {int(age // 3600)}h ago)"
    if sh(["git", "-C", str(path), "merge-base", "--is-ancestor", "HEAD", "origin/main"]) is not None:
        return f"on origin/main{suffix}", None
    cherry = sh(["git", "-C", str(path), "cherry", "origin/main", "HEAD"])
    merges = sh(["git", "-C", str(path), "rev-list", "--merges", "--count", "origin/main..HEAD"])
    # `git cherry` ignores merge commits — a merge that ADDS work is invisible to it.
    if merges is not None and int(merges.strip()) == 0 and \
            cherry is not None and not any(l.startswith("+") for l in cherry.splitlines()):
        return f"every commit is in origin/main{suffix}", None
    if pr:
        return None, f"its PR #{pr[0]} was closed unmerged"
    return None, None


def unpushed_count(path: Path) -> int | None:
    out = sh(["git", "-C", str(path), "rev-list", "--count", "HEAD", "--not", "--remotes"])
    return int(out.strip()) if out is not None else None


def docker_up() -> bool:
    return not NO_MACHINE and sh(["docker", "info"], cwd=ROOT) is not None


def pg_running() -> bool:
    if NO_MACHINE or not docker_up():
        return False
    out = sh(["docker", "inspect", "-f", "{{.State.Running}}", PG_CONTAINER], cwd=ROOT)
    return (out or "").strip() == "true"


def pg_databases() -> dict[str, int] | None:
    """Every `fooddb%` database on the shared server → bytes, or None when it cannot be asked."""
    out = sh(["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", "fooddb",
              "-d", "postgres", "-c",
              "select datname || ' ' || pg_database_size(datname) from pg_database "
              "where datname like 'fooddb%' order by 1"])
    if out is None:
        return None
    return {l.split(" ")[0]: int(l.split(" ")[1]) for l in out.splitlines() if " " in l}


def live_db_names(paths: list[Path]) -> set[str]:
    live = {"fooddb"}
    for p in paths:
        env = dev_env.read_env(p)
        for k in ("FOODDB_DB_NAME", "FOODDB_TEST_DB_NAME"):
            if env.get(k):
                live.add(env[k])
    return live


NEVER_DB = {"fooddb", "fooddb__test"}


def retire_db_problem(path: Path) -> str | None:
    """Probe the databases a retire would drop — the same hand-made rows that keep an
    orphan alive keep a retiring tree's database. None means cleared, or nothing probed
    (no names, no db.sh, no machine): the step list already handles those."""
    names = [n for n in db_names_of(path) if not n.endswith("__test")]
    if not names or not (path / "scripts" / "db.sh").exists() or not pg_running():
        return None
    for n in names:
        human = db_human_rows(n)
        if human is None:
            return f"its database {n} could not be read — keeping it"
        made = [f"{t}: {c}" for t, c in human.items() if c > 0]
        if made:
            return f"its database {n} holds hand-made rows ({', '.join(made)}) — keeping it"
    return None


def branch_still_free(name: str) -> str | None:
    """Rechecked just before `update-ref -d`: unlike `branch -d` it does not refuse a
    checked-out branch, and a worktree mid-rebase reads as detached while its
    `rebase-merge/head-name` still names the ref."""
    try:
        trees = dev_env.worktrees()
    except subprocess.CalledProcessError:
        return "the worktree list could not be re-read"
    for p, _ in trees:
        if not p.is_dir():
            continue
        b = sh(["git", "-C", str(p), "rev-parse", "--abbrev-ref", "HEAD"])
        if b is None:
            return f"{p}'s HEAD could not be read"
        if b.strip() == name:
            return f"checked out in {p}"
        gd_out = sh(["git", "-C", str(p), "rev-parse", "--git-dir"])
        if gd_out is None:
            return f"{p}'s git dir could not be read"
        gd = Path(gd_out.strip())
        if not gd.is_absolute():
            gd = p / gd
        for d in ("rebase-merge", "rebase-apply"):
            try:
                hn = (gd / d / "head-name").read_text().strip()
            except OSError:
                continue
            if hn == f"refs/heads/{name}":
                return f"mid-rebase in {p}"
    return None


def dumps_guard(tree: str) -> str | None:
    """Rechecked just before a dumps/match-work removal: a writer can have started in the
    tree while the plan waited."""
    dirs = cwds()
    if dirs is None:
        return "its processes could not be re-listed"
    if any(d == tree or d.startswith(tree + "/")
           for p, d in dirs.items() if p != os.getpid()):
        return "a process is running in it now"
    return None


def kill_guard(pid: int, root: str) -> str | None:
    """Rechecked just before the TERM: the plan's process list is old — the pid can be
    gone, or recycled by something that is not ours."""
    dirs, ps = cwds(), process_table()
    if dirs is None:
        return "processes could not be re-listed"
    cwd = dirs.get(pid)
    if cwd is None:
        return "it already exited"
    if not (cwd == root or cwd.startswith(root + "/")):
        return "its pid was recycled (cwd moved)"
    if not SERVICE_NEEDLE.search(ps.get(pid, (0, ""))[1]):
        return "its pid was recycled (not ours anymore)"
    return None


def db_still_orphan(name: str) -> str | None:
    """Rechecked just before a drop: the world moves between plan and apply — a new
    worktree can have claimed this name, and live connections mean someone is in it.
    The main database and its test database are refused BY NAME here, whatever the
    plan said."""
    if name in NEVER_DB:
        return "it is the main database"
    try:
        trees = dev_env.worktrees()
    except subprocess.CalledProcessError:
        return "its claims could not be re-read"
    live = live_db_names([p for p, _ in trees if p.is_dir()])
    if name in live:
        return "a worktree now names it"
    out = sh(["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", "fooddb",
              "-d", "postgres", "-c",
              f"select count(*) from pg_stat_activity where datname = '{name}'"], cwd=ROOT)
    if out is None:
        return "its connections could not be checked"
    try:
        if int(out.strip()) > 0:
            return "it has live connections"
    except ValueError:
        return "its connections could not be checked"
    return None


# ── The plan ─────────────────────────────────────────────────────────────────

@dataclass
class Action:
    line: str                     # what the dry run prints
    kb: int | None = None         # measured size, when there is one
    steps: list[Step] = field(default_factory=list)
    name: str = ""                # what its applied steps are reported as: `✓ <name>: <label>`
    guard: object = None          # () -> str | None: rechecked just before its steps run —
                                  # a non-None answer skips them, the world moved


def worktree_guard(path: Path, head: str) -> str | None:
    """Rechecked just before a retire's first step: the verdict the plan printed must still
    hold, or the world moved while the plan sat in a terminal. A husk has nothing to check —
    its only step is the registration, which is what was judged."""
    if not path.is_dir():
        return None
    dirty = dirty_count(path)
    if dirty is None:
        return "its git status could not be read"
    if dirty > 0:
        return f"it gained {dirty} uncommitted change{'' if dirty == 1 else 's'}"
    now = sh(["git", "-C", str(path), "rev-parse", "HEAD"])
    if now is None or now.strip() != head:
        return "its HEAD moved"
    try:
        trees2 = dev_env.worktrees()
    except subprocess.CalledProcessError:
        return "the worktree list could not be re-read"
    nested = next((p for p, _ in trees2
                   if p != path and str(p).startswith(str(path) + "/")), None)
    if nested:
        return f"it now holds another worktree ({nested})"
    dirs, ps = cwds(), process_table()
    if dirs is None:
        return "its processes could not be re-listed"
    own = own_service_pids(path, ps, dirs)
    foreign = next((f"pid {p} {ps.get(p, (0, '?'))[1].split()[0].split('/')[-1]}"
                    for p, d in dirs.items()
                    if p != os.getpid() and p not in own
                    and (d == str(path) or d.startswith(str(path) + "/"))), None)
    return f"a process appeared in it ({foreign})" if foreign else None


def plan_worktrees() -> tuple[list[Action], dict[str, bool], dict]:
    """One KEEP/STALE line per worktree, the retire steps for each STALE. Returns the lines,
    path → stale, and the collected facts the rest of the plan reuses."""
    cwd = Path.cwd().resolve()
    trees = repo_worktrees()
    main = trees[0][0]

    # One fetch for all of them — worktrees share the object store — so "merged" is today's
    # answer rather than last pull's.
    if sh(["git", "-C", str(main), "fetch", "-q", "origin"]) is None:
        raise SystemExit("dev clean: `git fetch origin` failed — merged/unpushed would be "
                         "stale answers, refusing")
    facts = {"main": main, "prs": pr_states(slug_of(main)),
             "ps": process_table(), "dirs": cwds()}
    ps, dirs, prs = facts["ps"], facts["dirs"], facts["prs"]

    all_paths = [p for p, _ in trees]
    actions: list[Action] = []
    stale: dict[str, bool] = {}
    for path, branch in trees:
        exists = path.is_dir()
        claimed = live_db_names([p for p in all_paths if p != path and p.is_dir()])
        blocker = retire_blocker(path, exists, main, cwd, all_paths, claimed)
        own = own_service_pids(path, ps, dirs) if exists and not blocker else set()
        procs = None if (blocker or not exists or dirs is None) else [
            f"pid {p} {ps.get(p, (0, '?'))[1].split()[0].split('/')[-1]}"
            for p, d in dirs.items()
            if p != os.getpid() and p not in own
            and (d == str(path) or d.startswith(str(path) + "/"))]
        merged, note = (None, None) if (blocker or not exists) else merged_reason(path, branch, prs)
        unpushed = None if (blocker or not exists) else unpushed_count(path)
        is_stale, reason = verdict(Facts(blocker, exists, procs, merged, unpushed, note))
        if is_stale and exists:
            problem = retire_db_problem(path)
            if problem:
                is_stale, reason = False, problem
        stale[str(path)] = is_stale
        if not is_stale:
            actions.append(Action(f"KEEP  {path}  {reason}"))
            continue
        steps = retire_plan(path, main, exists, claimed)
        kb = du_kb(path) if exists else None
        line = f"STALE {path}  {reason}"
        if kb is not None:
            line += f"  [{size(kb)}]"
        head = (sh(["git", "-C", str(path), "rev-parse", "HEAD"]) or "").strip() if exists else ""
        actions.append(Action(line, kb, steps, name=branch or path.name,
                              guard=lambda p=path, h=head: worktree_guard(p, h)))
    return actions, stale, facts


def plan_rest(survivors: list[tuple[Path, str]], gone_roots: list[str], facts: dict) -> list[tuple[str, list[Action]]]:
    """Branches, databases, leftover processes and caches, decided on the world AFTER the
    worktree pass — the survivors in dry mode are the trees the verdicts kept."""
    main: Path = facts["main"]
    prs, ps, dirs = facts["prs"], facts["ps"], facts["dirs"]
    sections: list[tuple[str, list[Action]]] = []

    checked = {b: str(p) for p, b in survivors if b}
    refs = sh(["git", "-C", str(main), "for-each-ref",
               "--format=%(refname:short) %(objectname)", "refs/heads"]) or ""
    on_main = set((sh(["git", "-C", str(main), "for-each-ref", "--merged", "origin/main",
                       "--format=%(refname:short)", "refs/heads"]) or "").split())
    branch_acts: list[Action] = []
    for line in refs.splitlines():
        name, _, tip = line.partition(" ")
        if name == "main":
            branch_acts.append(Action(f"KEEP  branch {name}  the default branch"))
            continue
        if name in checked:
            branch_acts.append(Action(f"KEEP  branch {name}  checked out in {checked[name]}"))
            continue
        entry = prs.get(name, {})
        if entry.get("open"):
            branch_acts.append(Action(
                f"KEEP  branch {name}  its PR #{entry['open']} is still open"))
            continue
        pr = entry.get("closed")
        cherry = sh(["git", "-C", str(main), "cherry", "origin/main", name])
        merges = sh(["git", "-C", str(main), "rev-list", "--merges", "--count",
                     f"origin/main..{name}"])
        # `git cherry` ignores merge commits — a merge that ADDS work is invisible to it.
        cherry_clean = merges is not None and int(merges.strip()) == 0 and \
            cherry is not None and not any(l.startswith("+") for l in cherry.splitlines())
        merged_pr = pr[0] if pr and pr[1] == "merged" and pr[2] == tip else None
        reason = branch_reason(name, tip, checked, name in on_main, cherry_clean, merged_pr)
        if reason:
            branch_acts.append(Action(
                f"DELETE branch {name}  {reason}", 0,
                # `branch -d` refuses cherry-clean squash merges; `update-ref -d <ref> <tip>`
                # deletes only while the ref still equals the tip this plan judged — but it
                # does not refuse a branch in use, so a guard rechecks that.
                [Step(f"delete branch {name}",
                      ["git", "-C", str(main), "update-ref", "-d",
                       f"refs/heads/{name}", tip], main)],
                name=name,
                guard=lambda n=name: branch_still_free(n)))
        else:
            why = f"its PR #{pr[0]} was closed unmerged" if pr else "unmerged"
            branch_acts.append(Action(f"KEEP  branch {name}  {why}"))
    sections.append(("branches", branch_acts))

    # Orphan databases on the shared Postgres: slot-shaped names no live worktree's
    # `.env.worktree` claims. The main `fooddb` database never matches `fooddb_<slug>`.
    db_acts: list[Action] = []
    if NO_MACHINE:
        db_acts.append(Action("SKIP   external resources off (FOODDB_CLEAN_NO_MACHINE)"))
    elif not pg_running():
        db_acts.append(Action("SKIP   the shared Postgres is not running — "
                              "orphan databases stay"))
    else:
        dbs = pg_databases()
        if dbs is None:
            db_acts.append(Action("SKIP   psql did not answer — orphan databases stay"))
        else:
            live = live_db_names([p for p, _ in survivors])
            for name, nbytes in sorted(dbs.items()):
                if not is_slot_db(name) or name in live:
                    continue
                droppable, reason = db_verdict(name, nbytes, db_human_rows(name))
                verb = "DROP  " if droppable else "KEEP  "
                db_acts.append(Action(
                    f"{verb} database {name}  {reason}  [{size(nbytes // 1024)}]",
                    nbytes // 1024 if droppable else None,
                    [Step(f"drop database {name}",
                          ["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", "fooddb",
                           "-d", "postgres", "-c", f'drop database "{name}"'],
                          main)] if droppable else [],
                    name=name,
                    guard=(lambda n=name: db_still_orphan(n)) if droppable else None))
    sections.append(("databases", db_acts))

    # Leftover dev servers: proved ours by the needle and a cwd under a now-gone worktree.
    proc_acts: list[Action] = []
    if dirs is None:
        proc_acts.append(Action("SKIP   leftover processes  lsof did not answer"))
    else:
        procs = [(p, ps.get(p, (0, ""))[1], d) for p, d in dirs.items() if p != os.getpid()]
        for pid, why in leftover_pids(procs, gone_roots):
            proc_acts.append(Action(
                f"KILL   pid {pid}  {why}", 0,
                [Step(f"stop leftover pid {pid}", ["kill", "-TERM", str(pid)], main)],
                name=f"pid {pid}",
                guard=lambda p_=pid, r=next(g for g in gone_roots
                                            if dirs[p_] == g or dirs[p_].startswith(g + "/")):
                kill_guard(p_, r)))
    sections.append(("processes", proc_acts))

    # Caches and build output this repo makes — in the MAIN checkout only; a kept worktree
    # is somebody's live workspace. `.venv` of a retired tree went with the tree.
    cache_acts: list[Action] = []
    for name in CACHE_DIRS:
        p = main / name
        if p.is_dir():
            kb = du_kb(p)
            cache_acts.append(Action(f"RM     {p}  tool cache  [{size(kb)}]", kb,
                                     [Step(f"remove {name}", ["rm", "-rf", str(p)], main)]))
    pycache = [p for p in main.rglob("__pycache__") if ".venv" not in p.parts]
    if pycache:
        kb = sum(k for p in pycache for k in [du_kb(p)] if k)
        cache_acts.append(Action(f"RM     {len(pycache)} __pycache__ dirs under {main}  [{size(kb)}]",
                                 kb, [Step(f"remove {len(pycache)} __pycache__ dirs",
                                           ["rm", "-rf", *[str(p) for p in pycache]], main)]))
    # Old downloads and dumps in dev trees: everything `dumps/` holds is regenerable — a
    # half-written `.part`, a dump past the newest DUMP_KEEP days the app itself keeps, a
    # file a hand download left there, a `match-work` dir a killed run abandoned. A tree a
    # fooddb process still runs out of keeps all of it: a live run may be writing there.
    for tree in sorted({str(p) for p, _ in survivors}):
        tree_p = Path(tree)
        dumpdir = tree_p / "dumps"
        if not dumpdir.is_dir():
            continue
        if dirs is None:
            cache_acts.append(Action(
                f"KEEP   {dumpdir}  processes could not be listed — its dumps stay"))
            continue
        live = any(d == tree or d.startswith(tree + "/")
                   for p, d in dirs.items() if p != os.getpid())
        if live:
            cache_acts.append(Action(f"KEEP   {dumpdir}  a process is running in {tree}"))
            continue
        days = sorted((f.stem[len(DUMP_PREFIX):] for f in dumpdir.glob(f"{DUMP_PREFIX}*.json")),
                      reverse=True)
        keep = {f"{DUMP_PREFIX}{d}.{e}" for d in days[:DUMP_KEEP] for e in ("json", "ndjson.gz")}
        for f in sorted(dumpdir.iterdir()):
            if not f.is_file() or f.name in keep:
                continue
            if f.suffix == ".part":
                why = "half-written download"
            elif f.name.startswith(DUMP_PREFIX):
                why = f"past the newest {DUMP_KEEP} dumps"
            else:
                why = "a hand download left in dumps/"
            kb = f.stat().st_size // 1024
            cache_acts.append(Action(f"RM     {f}  {why}  [{size(kb)}]", kb,
                                     [Step(f"remove {f.name}", ["rm", "-f", str(f)], tree_p)],
                                     name=f.name, guard=lambda t=tree: dumps_guard(t)))
        for d in sorted((dumpdir / "match-work").glob("fooddb-match-*")):
            if d.is_dir():
                kb = du_kb(d)
                cache_acts.append(Action(f"RM     {d}  stale match work dir  [{size(kb)}]",
                                         kb, [Step(f"remove {d.name}", ["rm", "-rf", str(d)],
                                                   tree_p)],
                                         name=d.name, guard=lambda t=tree: dumps_guard(t)))
    if NO_MACHINE:
        cache_acts.append(Action("SKIP   uv cache and docker prune  external resources off"))
    elif shutil.which("uv"):
        udir_lines = (sh(["uv", "cache", "dir"], cwd=main) or "").splitlines()
        udir = udir_lines[0].strip() if udir_lines else ""
        ukb = du_kb(Path(udir)) if udir else None
        cache_acts.append(Action(
            f"RUN    uv cache prune  unused entries in {udir}  [{size(ukb)}]", 0,
            [Step("prune uv cache", ["uv", "cache", "prune"], main)]))
    else:
        cache_acts.append(Action("SKIP   uv cache  uv is not on PATH"))
    if docker_up():
        cache_acts.append(Action(
            f"RUN    docker image prune  dangling images of project {COMPOSE_PROJECT}", 0,
            [Step("prune dangling images",
                  ["docker", "image", "prune", "-f", "--filter",
                   f"label=com.docker.compose.project={COMPOSE_PROJECT}"], main)]))
    sections.append(("caches", cache_acts))

    # data/ is shown, never removed: tracked name lists, not downloads.
    data = main / "data"
    sections.append(("never", [Action(f"KEEP   {data}  tracked name lists  [{size(du_kb(data))}]")
                               if data.is_dir() else Action(f"KEEP   {data}  absent")]))
    return sections


# ── Running ──────────────────────────────────────────────────────────────────

def run_step(s: Step) -> tuple[bool, str]:
    timeout = UV_PRUNE_TIMEOUT if s.cmd[0] == "uv" else None
    try:
        r = subprocess.run(s.cmd, cwd=s.cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    tail = (r.stderr.strip() or r.stdout.strip()).splitlines()
    return r.returncode == 0, "" if r.returncode == 0 else (tail[-1] if tail else "failed")


def apply(actions: list[Action], yes: bool) -> tuple[int, int]:
    """The steps of the listed actions. Returns (freed KB, failed steps): an item's size is
    freed only when all its steps ran, and an item stops at its first failed step."""
    freed = 0
    failed = 0
    for a in actions:
        if not yes:
            for s in a.steps:
                print(f"      → {' '.join(s.cmd)}")
            continue
        if a.guard and (why := a.guard()):
            print(f"    — {a.name or a.line}: skipped — {why} (the plan's verdict no longer holds)")
            failed += 1
            continue
        ok_all = True
        for s in a.steps:
            ok, note = run_step(s)
            line = f"    {'✓' if ok else '✗'} {a.name + ': ' if a.name else ''}{s.label}"
            if note:
                line += f" — {note}"
            print(line)
            if not ok:
                failed += 1
                ok_all = False
                break
        if ok_all and a.kb:
            freed += a.kb
    return freed, failed


def show(sections: list[tuple[str, list[Action]]]) -> None:
    for section, acts in sections:
        print(f"\n{section}")
        for a in acts:
            print(f"  {a.line}")


def cmd_clean(yes: bool) -> int:
    actions, stale, facts = plan_worktrees()
    interactive = not yes and sys.stdin.isatty()

    def arrows(acts: list[Action]) -> None:
        for a in acts:
            for s in a.steps:
                print(f"      → {' '.join(s.cmd)}")

    print("worktrees")
    for a in actions:
        print(f"  {a.line}")
    if not yes and not interactive:
        arrows(actions)

    rest: list[tuple[str, list[Action]]] | None = None
    if not yes:
        # The plan a person (or a dry run) sees is computed on the world as it stands:
        # kept trees survive, nothing is gone that is not gone already.
        survivors = [(p, b) for p, b in dev_env.worktrees() if not stale.get(str(p))]
        gone = [p for p, s in stale.items() if s and not Path(p).is_dir()]
        rest = plan_rest(survivors, gone, facts)
        for section, acts in rest:
            print(f"\n{section}")
            for a in acts:
                print(f"  {a.line}")
            if not interactive:
                arrows(acts)
        if not interactive:
            would = sum(a.kb or 0 for a in actions) + sum(
                a.kb or 0 for _, acts in rest for a in acts)
            print(f"\ndry run — nothing removed. Would free ~{size(would)}; "
                  "re-run with --yes to apply.")
            return 0
        try:
            answer = input("\napply all of it? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing removed.")
            return 0

    # Applying: the worktree pass goes first, then the rest is planned AGAIN on the world it
    # leaves — a retired tree's branch and databases only then read as done and orphaned.
    # The process facts are re-taken too: the retires just changed who runs where.
    freed, failed = apply(actions, True)
    survivors = [(p, b) for p, b in dev_env.worktrees() if p.is_dir()]
    gone = [p for p, s in stale.items() if s and not Path(p).is_dir()]
    if rest is None or any(stale.values()):
        facts["dirs"], facts["ps"] = cwds(), process_table()
        rest = plan_rest(survivors, gone, facts)
        show(rest)
    for _, acts in rest:
        f, x = apply(acts, True)
        freed += f
        failed += x
    print(f"\nfreed {size(freed)}" + (f"; {failed} step(s) failed" if failed else ""))
    return 1 if failed else 0


def cmd_retire(args: list[str]) -> int:
    """`retire <path> [--force | --decide=delete|keep|stash]` — one worktree, the order
    `retire_plan` spells, on demand rather than on mergedness: whoever calls this has already
    decided the work is done; the guards are dirt and live processes."""
    usage = "usage: dev_clean.py retire <worktree-path> [--force | --decide=delete|keep|stash]"
    if not args:
        raise SystemExit(usage)
    path = Path(args[0]).resolve()
    decides = args[1:]
    if any(d not in ("--force", "--decide=delete", "--decide=keep", "--decide=stash")
           for d in decides):
        raise SystemExit(usage)
    decide = decides[0] if decides else ""
    trees = repo_worktrees()
    main = trees[0][0]
    if path == main:
        raise SystemExit(f"{path} is the main worktree")
    if path not in [p for p, _ in trees]:
        raise SystemExit(f"{path} is not a worktree of this repository")
    if decide == "--decide=keep":
        print(f"kept {path}: decided keep, nothing removed")
        return 0
    if not path.is_dir():
        # The directory is already gone; all that is left is git's entry.
        s = retire_plan(path, main, exists=False, claimed=set())[0]
        ok, note = run_step(s)
        print(("✓ " if ok else "✗ ") + s.label + (f" — {note}" if note else ""))
        return 0 if ok else 1
    dirty = dirty_count(path)
    if dirty is None:
        print(f"{path}: git status could not be read; refusing", file=sys.stderr)
        return 1
    if dirty and decide == "":
        print(f"{path} has uncommitted work; commit it, or pass --decide=delete|keep or --force",
              file=sys.stderr)
        return 1
    if dirty and decide == "--decide=stash":
        if sh(["git", "-C", str(path), "stash", "push", "-u", "-m", "retired worktree"]) is None:
            print(f"{path}: could not stash; refusing", file=sys.stderr)
            return 1
        print(f"stashed the uncommitted work of {path}")
    if decide not in ("--decide=delete", "--force"):
        branch = (sh(["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"]) or "").strip()
        if branch == "HEAD":
            n = unpushed_count(path)
            if n is None:
                print(f"{path}: its unpushed commits could not be counted; refusing",
                      file=sys.stderr)
                return 1
            if n > 0:
                print(f"{path} is detached with {n} unpushed commit(s) no ref keeps; "
                      "refusing — pass --decide=delete or --force", file=sys.stderr)
                return 1
    nested = next((p for p, _ in trees
                   if p != path and str(p).startswith(str(path) + "/")), None)
    if nested:
        print(f"{path} holds another worktree ({nested}); refusing — retire it first",
              file=sys.stderr)
        return 1
    # An env file copied from another tree names a foreign database: its `db.sh` step would
    # drop THAT — refuse the whole retire so a person looks at the env.
    claimed = live_db_names([p for p, _ in trees if p != path and p.is_dir()])
    problem = env_db_problem(path, claimed)
    if problem:
        print(f"{path}'s .env.worktree {problem}; its env is wrong — fix it by hand, "
              "refusing", file=sys.stderr)
        return 1
    if decide != "--force":
        problem = retire_db_problem(path)
        if problem:
            print(f"{path}: {problem}; refusing to retire it", file=sys.stderr)
            return 1
    ps = process_table()
    dirs = cwds()
    if dirs is None and decide != "--force":
        print("lsof could not list working directories; refusing", file=sys.stderr)
        return 1
    dirs = dirs or {}
    own = own_service_pids(path, ps, dirs)
    foreign = [f"pid {p} — {ps.get(p, (0, '?'))[1]}"
               for p, d in dirs.items()
               if p not in own and p != os.getpid()
               and (d == str(path) or d.startswith(str(path) + "/"))]
    if foreign and decide != "--force":
        print(f"{path} still has processes rooted in it:\n  " + "\n  ".join(foreign)
              + "\nrefusing to remove it — move or kill them, or pass --force", file=sys.stderr)
        return 1
    if foreign:
        print(f"forcing past them: {', '.join(foreign)}", file=sys.stderr)
    failed = 0
    for s in retire_plan(path, main, exists=True, claimed=claimed):
        # Decided past real changes: git must not second-guess the decision at the last step.
        if dirty and s.label == "remove the worktree":
            s = Step(s.label, ["git", "worktree", "remove", "--force", str(path)], s.cwd)
        ok, note = run_step(s)
        print(("✓ " if ok else "✗ ") + s.label + (f" — {note}" if note else ""))
        if not ok:
            failed += 1
            break
    return 1 if failed else 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0] == "retire":
        sys.exit(cmd_retire(argv[1:]))
    bad = [a for a in argv if a != "--yes"]
    if bad:
        print(f"dev clean: unknown argument {bad[0]} (usage: ./dev clean [--yes])",
              file=sys.stderr)
        sys.exit(2)
    sys.exit(cmd_clean("--yes" in argv))
