"""`./dev clean` — remove everything stale this repo leaves behind, in one pass.

    python scripts/dev_clean.py           dry run: each thing it would remove, its reason and
                                          size; nothing is removed
    python scripts/dev_clean.py --yes     applies the listed steps; non-zero on a failed step;
                                          the last line is the space freed

Ported from calodex_app's `./dev clean` (scripts/dev-ls clean + worktree-sweep) and the
kirmalyshev/calodex port (#1073). Same `KEEP|STALE <path> <reason>` verdict shape, so one fleet
host reads both the same way. What is kept is the part this repo has: worktrees, their stacks,
their databases and their caches. Simulators, DerivedData and Maestro runs do not exist here.

STALE needs ALL of: not the main checkout, not the one you stand in, a clean tree (untracked
files count, ignored ones do not), no process rooted in it at all — its own `./dev` stack
included, since the fleet's retire stops those and nothing here may call them safe — every
commit on a remote, and merged: the tip on origin/main, or its PR merged — or closed —
at this very head (a patch-id match is no proof — `git cherry` ignores white space, so a
squash or a re-indenting pick used to read a live branch as finished). A question that
cannot be answered is a KEEP:
"git did not answer" and "nothing to lose" must not resolve the same way when the next step
drops a database.

A STALE worktree is retired BY THE FLEET: the only step is `agent-fleet retire --worktree`,
which owns the dirty/live/env/proof checks and removes only trees it can prove the fleet
made. Where `agent-fleet` is not installed the tree is only named — retire it by hand. A
tree whose directory is gone is only a registration: the fleet's retire answers "was
already retired" and removes nothing, so it is named for a hand to prune and its branch
stays checked out.
This script never runs `git worktree remove`, never kills a process and never stashes:
a leftover pid is LEAVE-d for a hand, and a branch goes by `git branch -d` where its tip
is an ancestor of origin/main and `-D` where a merged PR at its tip is the only proof —
the tip is re-read the moment before either, and git refuses a branch anything still holds.

ALSO SWEPT (the issue's correction): what `dumps/` holds in a dev tree is regenerable —
half-written `.part` files, dump files beyond the newest `DUMP_KEEP` days, stale
`fooddb-match-*` work dirs, anything a hand download left there — but ONLY a file at
least a day old that no process holds open, rechecked the moment it goes.
Orphan databases are the slot names plus ANY database ending in `__test` — named by
hand or not — that no live worktree claims; open connections or a foreign or
unreadable owner keep any of them, hand-made rows keep a dev database only, and a
`__test` one goes with whatever it holds. The uv cache prune is advisory:
a held `.lock` in the cache dir keeps it, and a prune that cannot run is reported
but does not fail the clean.

NEVER: the main checkout, its `fooddb` and `fooddb__test` databases and the `fooddb-pg18`
and `fooddb_dumps` volumes, `data/` (tracked name lists — the size is shown, it is not
removed), `.env` files of live trees, a match work folder a live run uses, anything of
another project, anything on the production host.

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
CACHE_DIRS = (".pytest_cache", ".ruff_cache", ".mypy_cache")
DUMP_PREFIX = "fooddb-off-odbl-"
DUMP_KEEP = 3                    # FOODDB__BACKEND__DUMP_KEEP's default; the app keeps this many
TEMP_MIN_AGE_SECONDS = 24 * 3600  # a dump/temp file must be at least a day old to sweep
SERVICE_NEEDLE = re.compile(r"(^|/)fooddb (serve|worker)( |$)")
COMPOSE_PROJECT = os.environ.get("FOODDB_CLEAN_COMPOSE_PROJECT", "fooddb")
PG_CONTAINER = os.environ.get("FOODDB_CLEAN_PG_CONTAINER", "fooddb-db")
PG_USER = os.environ.get("FOODDB_CLEAN_PG_USER", "fooddb")
# Test seam: with this set, every external resource (the shared Postgres, docker, the
# machine-wide uv cache) answers SKIP — the filesystem plan still runs for real.
NO_MACHINE = bool(os.environ.get("FOODDB_CLEAN_NO_MACHINE"))
# `uv cache prune` blocks on the cache's `.lock` file while another uv process runs —
# that wait, not a slow prune, is what ate the first real run's 120 s. A held lock is
# probed out before the step is ever listed (`--force` is never the answer: the lock
# means another uv is using the cache). The limit that remains is for a genuinely
# long prune of a big cache.
UV_PRUNE_TIMEOUT = 600
# ps and lsof print paths and commands; under an ASCII locale (ssh, a timer) they mangle
# non-ASCII bytes, and a process rooted in such a path goes unseen. `UTF-8` is the name
# macOS knows for what glibc calls C.UTF-8.
PROC_ENV = {**os.environ,
            "LC_ALL": "UTF-8" if sys.platform == "darwin" else "C.UTF-8"}


# ── Little IO helpers ────────────────────────────────────────────────────────

def sh(args: list[str], cwd: Path | str = ROOT, env: dict | None = None) -> str | None:
    """stdout on success, else None — None is 'could not ask', never an empty answer."""
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=env)
    except OSError:   # the tool is not there
        return None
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
    procs: list[str] | None       # rooted in the tree; None = unreadable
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
                   all_paths: list[Path], accept_dirt: bool = False) -> str | None:
    """`accept_dirt`: its uncommitted changes were accepted for deletion (dev_retire.py). A
    status that cannot be read still refuses."""
    if path == main:
        return "it is the main worktree"
    if path == cwd or str(cwd).startswith(str(path) + "/"):
        return "you are standing in it"
    # A worktree nested under an ignored dir of this one is invisible to `git status` —
    # a retire of the parent would take it and its uncommitted work with it.
    nested = next((p for p in all_paths
                   if p != path and str(p).startswith(str(path) + "/")), None)
    if nested:
        return f"it holds another worktree ({nested})"
    # A husk IS a refusal: a registration whose directory stands without its `.git` file is
    # a question for a person, not a step this command runs.
    if exists and not (path / ".git").exists():
        return "its .git file is gone; clear the registration by hand"
    if not exists:
        return None
    dirty = dirty_count(path)
    if dirty is None:
        return "its git status could not be read"
    if dirty > 0 and not accept_dirt:
        return f"it has {dirty} uncommitted change{'' if dirty == 1 else 's'}"
    mid = in_progress(path)
    if mid:
        return mid
    return None


def in_progress(path: Path) -> str | None:
    """A rebase, merge, cherry-pick or revert stopped halfway is work in flight — and
    `git status` does not always show it: a rebase paused on `break`, or a conflict
    resolved and then `git reset`, reads clean. git keeps the state in the worktree's
    own git dir (`.git/worktrees/<name>` under the main checkout for a linked tree —
    `--path-format=absolute` answers it whether `.git` is a dir or a file). Checked
    AFTER the dirty count: an interrupted operation that left changes reads better as
    uncommitted work, which it also is."""
    gd = sh(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-dir"])
    if gd is None:
        return None
    d = Path(gd.strip())
    for name, what in (("rebase-merge", "a rebase"), ("rebase-apply", "a rebase"),
                       ("MERGE_HEAD", "a merge"), ("CHERRY_PICK_HEAD", "a cherry-pick"),
                       ("REVERT_HEAD", "a revert")):
        if (d / name).exists():
            return f"{what} is in progress"
    return None


def rebase_branch(path: Path) -> str | None:
    """The branch a stopped rebase in this tree is rewriting. Such a tree reads as
    detached in `worktree list`, so nothing else counts the branch as held — and
    deleting it would cut the rebase's legs."""
    gd = sh(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-dir"])
    if gd is None:
        return None
    for d in ("rebase-merge", "rebase-apply"):
        try:
            text = (Path(gd.strip()) / d / "head-name").read_text().strip()
        except OSError:
            continue
        if text:
            return text.removeprefix("refs/heads/")
    return None


# ── Databases (pure) ─────────────────────────────────────────────────────────

@dataclass
class Db:
    bytes: int
    owner: str | None     # the role datdba resolves to; None when it cannot be told
    conns: int | None     # open connections; None when pg_stat_activity cannot be read


def is_slot_db(name: str) -> bool:
    """A name `dev_env.py` can make for a worktree: `fooddb_<slug>` with no `__` in the slug
    (the slug folds every run of separators to one `_`), plus the `__test` suffix. Anything
    else — `fooddb` itself, `fooddb__gate_*`, a hand-made scratch database — is not a
    worktree's and is not this command's to drop."""
    dev = name[:-len("__test")] if name.endswith("__test") else name
    slug = dev.removeprefix("fooddb_")
    return slug != dev and slug != "" and not slug.startswith("_") and "__" not in slug


def orphan_dbs(candidates: list[str], live: set[str]) -> list[str]:
    """Orphans: slot-shaped names, plus ANY database ending in `__test` — one named by
    hand has no `fooddb_` prefix but is a test database all the same — that no live
    worktree claims. The main pair is refused by name whatever the listing said."""
    return [d for d in candidates
            if (is_slot_db(d) or d.endswith("__test")) and d not in live
            and d not in NEVER_DB]


# The tables a person can write: merges decided by a reviewer (`by` is set), link refusals,
# names that did not come out of the `mt` pipeline, hand-review of an observation, and a
# group verdict a reviewer made (`groups.decide` writes no merge_log row for `refused` —
# this table is the only place that decision exists). Fetched data, automatic merges and
# dev-stack rows (accounts, keys, admin audit) are regenerable or routine — not this check.
HAND_TABLES = {
    "merge_log": '"by" is not null',
    "cannot_link": "true",
    "food_name": "origin <> 'mt'",
    "observation": "reviewed_by is not null",
    "product_group": "decided_by is not null",
}


def db_human_rows(db: str) -> dict[str, int] | None:
    """Hand-made row counts per table, or None when the database cannot be asked.
    A table the schema predates counts -1; only tables that exist are counted, because a
    `from missing_table` fails at parse time even behind a guard."""
    psql = ["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", PG_USER, "-d", db]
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


def db_verdict(name: str, db: Db, human: dict[str, int] | None) -> tuple[bool, str]:
    """(droppable, reason) for an orphan database — a slot name or any `__test` name
    no live worktree claims. Live connections or a foreign or unreadable owner keep
    any of them; hand-made rows keep a dev database — a `__test` one is droppable
    with whatever it holds. The size is shown either way."""
    if db.conns is None:
        return False, "its connections could not be counted — keeping it"
    if db.conns:
        return False, f"it has {db.conns} live connection{'s' if db.conns > 1 else ''} — keeping it"
    if db.owner is None:
        return False, "its owner could not be told — keeping it"
    if db.owner != PG_USER:
        return False, f"it is owned by {db.owner}, not {PG_USER} — keeping it"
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
                  on_main: bool, merged_pr: int | None) -> str | None:
    """Why a local branch is merged — or None, which keeps it. A branch checked out anywhere
    is never a deletion candidate; a merged PR must have had this very tip (a reused name is
    not merged); a `git cherry` patch-id match is no proof — it ignores white space."""
    if name in checked_out:
        return None
    if on_main:
        return "tip is on origin/main"
    if merged_pr is not None:
        return f"PR #{merged_pr} merged at this tip"
    return None


def branch_tip_still(main: Path, name: str, tip: str) -> str | None:
    """Rechecked just before `git branch -d/-D` runs: the merged verdict was for THIS tip —
    a branch that gained a commit while the plan waited is not the branch it judged."""
    out = sh(["git", "-C", str(main), "rev-parse", "--verify", f"refs/heads/{name}"])
    if out is None:
        return "its tip could not be re-read"
    if out.strip() != tip:
        return "its tip moved since the plan was made"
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


def retire_steps(path: Path, here: Path) -> list[Step]:
    """A finished worktree is retired BY THE FLEET — `agent-fleet retire --worktree` owns
    the dirty/live/env/database checks and only fires on a tree it can prove it made.
    Without the fleet this command names the tree and removes nothing of it. A tree whose
    directory is gone is only a registration: the fleet answers "was already retired" and
    removes nothing, so it gets no step — a hand prunes it, and its branch stays."""
    if not path.is_dir() or NO_MACHINE or shutil.which("agent-fleet") is None:
        return []
    return [Step("retire the worktree through agent-fleet",
                 ["agent-fleet", "retire", "--worktree", str(path)], here)]


# ── Machine facts ────────────────────────────────────────────────────────────

def cwds() -> dict[int, str] | None:
    """Every process's working directory; None when lsof cannot answer (an EMPTY answer is
    the failure — this very process always has a cwd)."""
    # From /, not the default cwd: lsof lists itself, and a cwd inside the repo would read
    # as a live process rooted in a tree — the very thing this scan is there to rule out.
    try:
        r = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fpn"], cwd="/",
                           capture_output=True, text=True, env=PROC_ENV)
    except OSError:   # no lsof here
        return None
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
    for line in (sh(["ps", "-eo", "pid=,ppid=,command="], env=PROC_ENV) or "").splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(.*)", line)
        if m:
            out[int(m[1])] = (int(m[2]), m[3])
    return out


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
    # `git cherry` is not a merge proof: its patch-id ignores white space, so a commit
    # whose patch landed under another sha (a squash, a re-indenting pick) reads as
    # merged while the branch still holds work. Ancestor or merged-PR tip, or KEEP.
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


def pg_databases() -> dict[str, Db] | None:
    """Every `fooddb%` database on the shared server — plus any database ending in
    `__test`, named by hand or not — with size, owner and live-connection count,
    or None when it cannot be asked."""
    out = sh(["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", PG_USER,
              "-d", "postgres", "-c",
              "select d.datname, pg_get_userbyid(d.datdba), "
              "pg_database_size(d.datname), count(a.datid) "
              "from pg_database d left join pg_stat_activity a on a.datname = d.datname "
              "where d.datname like 'fooddb%' or right(d.datname, 6) = '__test' "
              "group by d.datname, d.datdba order by 1"])
    if out is None:
        return None
    dbs: dict[str, Db] = {}
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) != 4:
            continue
        name, owner, nbytes, conns = parts
        try:
            dbs[name] = Db(int(nbytes), owner or None, int(conns))
        except ValueError:
            dbs[name] = Db(0, None, None)   # a row that reads funny keeps the database
    return dbs


def live_db_names(paths: list[Path]) -> set[str] | None:
    """The databases these worktrees claim, read as db.sh reads them. None when one tree's claim
    cannot be read: then no database is proven an orphan."""
    live = {"fooddb"}
    for p in paths:
        if not (p / dev_env.ENV_FILE).exists():
            continue
        names = dev_env.sourced_names(p)
        if names is None:
            return None
        live.update(n for n in names if n)
    return live


NEVER_DB = set(dev_env.MAIN_DBS)


def dumps_guard(tree: str, target: Path) -> str | None:
    """Rechecked just before a dumps/match-work removal: a writer can have started while
    the plan waited, and only a file a day old that nobody holds open may go."""
    dirs = cwds()
    if dirs is None:
        return "its processes could not be re-listed"
    if any(d == tree or d.startswith(tree + "/")
           for p, d in dirs.items() if p != os.getpid()):
        return "a process is running in it now"
    try:
        young = time.time() - target.stat().st_mtime < TEMP_MIN_AGE_SECONDS
    except OSError:
        return "it is gone"
    if young:
        return "younger than a day now"
    pids = held_open_pids(target)
    if pids is None:
        return "lsof did not answer"
    if pids:
        return "it is held open"
    return None


def held_open_pids(target: Path) -> str | None:
    """Pids holding the file or dir open, "" for none, None when lsof cannot answer —
    it exits 1 when nobody holds the target, which is an answer, not a failure."""
    args = ["lsof", "-t", "+D", str(target)] if target.is_dir() \
        else ["lsof", "-t", str(target)]
    r = subprocess.run(args, cwd="/", capture_output=True, text=True, env=PROC_ENV)
    if r.returncode > 1 or (r.returncode == 1 and r.stderr.strip()):
        return None
    return r.stdout.strip()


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
    if live is None:
        return "its claims could not be re-read"
    if name in live:
        return "a worktree now names it"
    out = sh(["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", PG_USER,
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


def uv_cache_lock_blocker(udir: Path) -> str | None:
    """Why `uv cache prune` cannot run: another uv process holds the cache's `.lock`
    file (probed by taking it non-blocking — a lock we get is released by the close).
    None means free to prune; a missing `.lock` file is free — uv creates it when it
    takes the lock. A probe that cannot answer fails closed."""
    import fcntl  # POSIX-only like the rest of this file (lsof, ps, docker)
    try:
        fd = os.open(udir / ".lock", os.O_RDWR)
    except FileNotFoundError:
        return None
    except OSError:
        return "the uv cache lock file could not be opened — keeping the cache"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return "another uv process holds the cache lock — keeping the cache"
    except OSError:
        return "the uv cache lock could not be probed — keeping the cache"
    finally:
        os.close(fd)
    return None


def uv_prune_action(main: Path) -> Action:
    """The uv cache sweep is opportunistic maintenance: a held lock is a KEEP, and a
    prune that still cannot run is reported but never fails the clean — it removed
    nothing the plan listed."""
    if not shutil.which("uv"):
        return Action("SKIP   uv cache  uv is not on PATH")
    udir_lines = (sh(["uv", "cache", "dir"], cwd=main) or "").splitlines()
    udir = udir_lines[0].strip() if udir_lines else ""
    blocker = uv_cache_lock_blocker(Path(udir)) if udir else None
    if blocker:
        return Action(f"KEEP   uv cache prune  {blocker}")
    ukb = du_kb(Path(udir)) if udir else None
    return Action(
        f"RUN    uv cache prune  unused entries in {udir}  [{size(ukb)}]", 0,
        [Step("prune uv cache", ["uv", "cache", "prune"], main)],
        advisory=True,
        guard=(lambda: uv_cache_lock_blocker(Path(udir)) if udir else None))


# ── The plan ─────────────────────────────────────────────────────────────────

@dataclass
class Action:
    line: str                     # what the dry run prints
    kb: int | None = None         # measured size, when there is one
    steps: list[Step] = field(default_factory=list)
    name: str = ""                # what its applied steps are reported as: `✓ <name>: <label>`
    guard: object = None          # () -> str | None: rechecked just before its steps run —
                                  # a non-None answer skips them, the world moved
    advisory: bool = False        # maintenance, not a removal the plan listed: a skip or
                                  # a failed step is reported but does not fail the run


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
        blocker = retire_blocker(path, exists, main, cwd, all_paths)
        procs = None if (blocker or not exists or dirs is None) else [
            f"pid {p} {ps.get(p, (0, '?'))[1].split()[0].split('/')[-1]}"
            for p, d in dirs.items()
            if p != os.getpid()
            and (d == str(path) or d.startswith(str(path) + "/"))]
        merged, note = (None, None) if (blocker or not exists) else merged_reason(path, branch, prs)
        unpushed = None if (blocker or not exists) else unpushed_count(path)
        is_stale, reason = verdict(Facts(blocker, exists, procs, merged, unpushed, note))
        stale[str(path)] = is_stale
        if not is_stale:
            actions.append(Action(f"KEEP  {path}  {reason}"))
            continue
        steps = retire_steps(path, main)
        kb = du_kb(path) if exists else None
        line = f"STALE {path}  {reason}"
        if kb is not None:
            line += f"  [{size(kb)}]"
        if not steps:
            line += ("  — only a registration left; prune it by hand" if not exists
                     else "  — no agent-fleet here; retire it by hand")
        actions.append(Action(line, kb, steps, name=branch or path.name))
    return actions, stale, facts


def plan_rest(survivors: list[tuple[Path, str]], gone: list[tuple[Path, str]], facts: dict) -> list[tuple[str, list[Action]]]:
    """Branches, databases, leftover processes and caches, decided on the world AFTER the
    worktree pass — the survivors in dry mode are the trees the verdicts kept. `gone` is
    the STALE trees whose directories are already gone: still registered, so they keep
    their branches and still mark roots for leftover-process naming."""
    main: Path = facts["main"]
    prs, ps, dirs = facts["prs"], facts["ps"], facts["dirs"]
    gone_roots = [str(p) for p, _ in gone]
    sections: list[tuple[str, list[Action]]] = []

    # A gone tree is still registered, so its branch is still checked out — naming the
    # registration for a hand must not open the door to deleting the branch under it.
    checked = {b: str(p) for p, b in [*survivors, *gone] if b}
    # A worktree stopped mid-rebase reads as detached: the branch the rebase is
    # rewriting is still held by it, not a deletion candidate.
    for p, b in [*survivors, *gone]:
        if not b and p.is_dir():
            rb = rebase_branch(p)
            if rb:
                checked[rb] = str(p)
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
        merged_pr = pr[0] if pr and pr[1] == "merged" and pr[2] == tip else None
        reason = branch_reason(name, tip, checked, name in on_main, merged_pr)
        if reason:
            # `-d` only where the tip is an ancestor of origin/main — it refuses a
            # PR-merged tip that is not, which goes by `-D`. Either way the tip is
            # re-read the moment before: the verdict was for THIS commit, and a branch
            # that moved while the plan waited is skipped, not deleted.
            flag = "-d" if name in on_main else "-D"
            branch_acts.append(Action(
                f"DELETE branch {name}  {reason}", 0,
                [Step(f"delete branch {name}",
                      ["git", "-C", str(main), "branch", flag, name], main)],
                name=name,
                guard=lambda n=name, t=tip: branch_tip_still(main, n, t)))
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
        live = live_db_names([p for p, _ in survivors])
        if dbs is None:
            db_acts.append(Action("SKIP   psql did not answer — orphan databases stay"))
        elif live is None:
            db_acts.append(Action(f"SKIP   a worktree's {dev_env.ENV_FILE} could not be read — "
                                  "orphan databases stay"))
        else:
            for name in orphan_dbs(sorted(dbs), live):
                db = dbs[name]
                # Hand tables can hold work only a dev database would have; a `__test`
                # one is droppable on its name alone and needs no probe.
                human = None if name.endswith("__test") else db_human_rows(name)
                droppable, reason = db_verdict(name, db, human)
                verb = "DROP  " if droppable else "KEEP  "
                db_acts.append(Action(
                    f"{verb} database {name}  {reason}  [{size(db.bytes // 1024)}]",
                    db.bytes // 1024 if droppable else None,
                    [Step(f"drop database {name}",
                          ["docker", "exec", "-i", PG_CONTAINER, "psql", "-XqtA", "-U", PG_USER,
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
            # Named, never signalled: a stale list is seconds old and a recycled pid is
            # somebody else's process.
            proc_acts.append(Action(f"LEAVE  pid {pid}  {why} — stop it by hand"))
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
        cutoff = time.time() - TEMP_MIN_AGE_SECONDS
        for f in sorted(dumpdir.iterdir()):
            if not f.is_file() or f.name in keep:
                continue
            try:
                age_ok = f.stat().st_mtime < cutoff
            except OSError:
                continue
            if f.suffix == ".part":
                why = "half-written download"
            elif f.name.startswith(DUMP_PREFIX):
                why = f"past the newest {DUMP_KEEP} dumps"
            else:
                why = "a hand download left in dumps/"
            if not age_ok:
                cache_acts.append(Action(f"KEEP   {f}  {why}, but younger than a day"))
                continue
            kb = f.stat().st_size // 1024
            cache_acts.append(Action(f"RM     {f}  {why}  [{size(kb)}]", kb,
                                     [Step(f"remove {f.name}", ["rm", "-f", str(f)], tree_p)],
                                     name=f.name,
                                     guard=lambda t=tree, g=f: dumps_guard(t, g)))
        for d in sorted((dumpdir / "match-work").glob("fooddb-match-*")):
            if d.is_dir():
                try:
                    if d.stat().st_mtime >= cutoff:
                        cache_acts.append(Action(
                            f"KEEP   {d}  match work dir younger than a day"))
                        continue
                except OSError:
                    continue
                kb = du_kb(d)
                cache_acts.append(Action(f"RM     {d}  stale match work dir  [{size(kb)}]",
                                         kb, [Step(f"remove {d.name}", ["rm", "-rf", str(d)],
                                                   tree_p)],
                                         name=d.name,
                                         guard=lambda t=tree, g=d: dumps_guard(t, g)))
    if NO_MACHINE:
        cache_acts.append(Action("SKIP   uv cache and docker prune  external resources off"))
    else:
        cache_acts.append(uv_prune_action(main))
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
        why = (" — the uv cache lock was taken or the prune was still running"
               if s.cmd[0] == "uv" else "")
        return False, f"timed out after {timeout}s{why}"
    tail = (r.stderr.strip() or r.stdout.strip()).splitlines()
    return r.returncode == 0, "" if r.returncode == 0 else (tail[-1] if tail else "failed")


def apply(actions: list[Action], yes: bool) -> tuple[int, int]:
    """The steps of the listed actions. Returns (freed KB, failed steps): an item's size is
    freed only when all its steps ran, and an item stops at its first failed step.
    What makes the run fail goes to stderr with its reason, apart from the long listing."""
    def say(line: str, fails: bool) -> None:
        sys.stdout.flush()  # one log of both streams keeps their order
        print(line, file=sys.stderr if fails else sys.stdout)

    freed = 0
    failed = 0
    for a in actions:
        if not yes:
            for s in a.steps:
                print(f"      → {' '.join(s.cmd)}")
            continue
        if a.guard and (why := a.guard()):
            say(f"    — {a.name or a.line}: skipped — {why} (the plan's verdict no longer holds)", not a.advisory)
            if not a.advisory:
                failed += 1
            continue
        ok_all = True
        for s in a.steps:
            ok, note = run_step(s)
            line = f"    {'✓' if ok else '✗'} {a.name + ': ' if a.name else ''}{s.label}"
            if note:
                line += f" — {note}"
            say(line, not ok and not a.advisory)
            if not ok:
                if not a.advisory:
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
        trees = dev_env.worktrees()
        survivors = [(p, b) for p, b in trees if not stale.get(str(p))]
        gone = [(p, b) for p, b in trees if stale.get(str(p)) and not p.is_dir()]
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
    trees = dev_env.worktrees()
    survivors = [(p, b) for p, b in trees if p.is_dir()]
    gone = [(p, b) for p, b in trees if stale.get(str(p)) and not p.is_dir()]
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


if __name__ == "__main__":
    argv = sys.argv[1:]
    bad = [a for a in argv if a != "--yes"]
    if bad:
        print(f"dev clean: unknown argument {bad[0]} (usage: ./dev clean [--yes])",
              file=sys.stderr)
        sys.exit(2)
    sys.exit(cmd_clean("--yes" in argv))
