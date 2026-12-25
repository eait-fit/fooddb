"""`./dev retire <worktree> [--decide=delete]` — take one finished worktree away whole.

Stops the services the tree started, drops its two databases and removes the tree, in that order,
by the tree's own `./dev down` and `./dev db drop`. The shared Postgres stays up. The branch and its
commits stay: whether they are pushed is the caller's question (`agent-fleet retire` asks it).

Exit 0: the worktree is gone. Anything else: refused or failed, and what prints says why. EVERY
REFUSAL COMES BEFORE THE FIRST CHANGE, and a question nobody answered is a refusal. The refusals are
`dev_clean.py`'s own (`retire_blocker`, `cwds`) plus what only a removal needs to know.

`--decide=delete` accepts the tree's uncommitted changes for deletion, and nothing else.

Stdlib only: this runs where `uv sync` has not.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_clean  # noqa: E402
import dev_env  # noqa: E402

USAGE = "usage: ./dev retire <absolute path of a worktree> [--decide=delete]"
# dev.sh's svc_needle: `./dev down` stops a pidfile's process only when it runs that very service.
SERVICES = {"api": re.compile(r"(^|/)fooddb serve( |$)"),
            "worker": re.compile(r"(^|/)fooddb worker( |$)")}


def git_blocker(tree: Path, trees: list[Path], accept_dirt: bool) -> str | None:
    if tree not in trees:
        return "it is not a worktree of this repository"
    # A registration whose directory is gone holds nothing a removal could take.
    here = [p for p in trees if p.is_dir()]
    if why := dev_clean.retire_blocker(tree, True, trees[0], Path.cwd().resolve(), here, accept_dirt):
        return why
    lock = dev_clean.sh(["git", "-C", str(tree), "rev-parse", "--path-format=absolute",
                         "--git-path", "locked"])
    if lock is None:
        return "whether it is locked could not be read"
    if Path(lock.strip()).exists():
        return "it is locked (`git worktree unlock`)"
    lost = dev_clean.sh(["git", "-C", str(tree), "rev-list", "--count", "HEAD",
                         "--not", "--branches", "--remotes"])
    if lost is None:
        return "its commits could not be counted"
    if int(lost) > 0:
        return f"it has {int(lost)} commit(s) on no branch"
    return None


def db_blocker(tree: Path) -> str | None:
    """The names `./dev db drop` would drop must be this tree's own. No `.env.worktree`: the tree
    was never `./dev up`, and there is nothing to drop."""
    if not (tree / dev_env.ENV_FILE).exists():
        return None
    names = dev_env.sourced_names(tree)
    if names is None:
        return f"the database names in its {dev_env.ENV_FILE} could not be read"
    return dev_env.name_problem(names, tree)


def own_services(tree: Path, table: dict[int, tuple[int, str]]) -> set[int]:
    """The pids `./dev down` stops: what the tree's pidfiles name, proven to be that service, and
    every process descended from it (the worker forks one per task)."""
    own = set()
    for name, needle in SERVICES.items():
        try:
            pid = int((tree / ".dev" / f"{name}.pid").read_text())
        except (OSError, ValueError):
            continue
        if needle.search(table.get(pid, (0, ""))[1]):
            own.add(pid)
    while more := {p for p, (parent, _) in table.items() if parent in own} - own:
        own |= more
    return own


def process_blocker(tree: Path, allow_services: bool) -> str | None:
    dirs = dev_clean.cwds()
    if dirs is None:
        return "lsof listed no working directories, so nobody knows who is in it"
    table = dev_clean.process_table()
    inside = {p for p, d in dirs.items() if d == str(tree) or d.startswith(f"{tree}/")}
    if allow_services:
        inside -= own_services(tree, table)
    if not inside:
        return None
    return "process(es) in it are not its services:" + "".join(
        f"\n  {p} {table.get(p, (0, '?'))[1]}" for p in sorted(inside))


def blocker(tree: Path, accept_dirt: bool, allow_services: bool) -> str | None:
    trees = [p for p, _ in dev_clean.repo_worktrees()]
    return (git_blocker(tree, trees, accept_dirt) or db_blocker(tree)
            or process_blocker(tree, allow_services))


def run(cmd: list[str], cwd: Path) -> None:
    sys.stdout.flush()
    if subprocess.run(cmd, cwd=cwd).returncode != 0:
        raise SystemExit(f"retire: `{' '.join(cmd)}` failed in {cwd}; stopped there")


def retire(tree: Path, accept_dirt: bool) -> None:
    if not tree.is_dir():
        print(f"retire: {tree} is already gone")
        return
    if why := blocker(tree, accept_dirt, allow_services=True):
        raise SystemExit(f"retire: refusing {tree}: {why}")
    main = dev_clean.repo_worktrees()[0][0]
    run(["./dev", "down"], tree)
    # The world moved while the services stopped, and a drop is not undone.
    if why := blocker(tree, accept_dirt, allow_services=False):
        raise SystemExit(f"retire: its services are stopped, nothing else changed; refusing {tree}: {why}")
    if (tree / dev_env.ENV_FILE).exists():
        run(["./dev", "db", "drop", "--yes"], tree)
    if (tree / "STATE.md").exists():
        print(f"retire: {tree}/STATE.md goes with the tree")
    run(["git", "worktree", "remove", *(["--force"] if accept_dirt else []), str(tree)], main)
    print(f"retire: {tree} is gone")


if __name__ == "__main__":
    flags = [a for a in sys.argv[1:] if a.startswith("-")]
    paths = [a for a in sys.argv[1:] if not a.startswith("-")]
    # `./dev` has changed directory by now: a relative path would name another place, and a wrong
    # path reads as "already gone".
    if len(paths) != 1 or not Path(paths[0]).is_absolute() or set(flags) - {"--decide=delete"}:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    retire(Path(paths[0]).resolve(), bool(flags))
