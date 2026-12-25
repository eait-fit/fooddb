#!/bin/sh
# The fleet runs this to retire a worktree, in the main checkout. $1 is the worktree;
# $2 is --decide=delete when its uncommitted changes were accepted for deletion.
# Exit 0: the worktree is gone. Any other exit: refused, and what prints says why —
# a refusal changes nothing.
#
# The fleet has already refused uncommitted work, unpushed work in a repository inside
# the tree, commits on no branch and a locked worktree. Seeing to the rest is THIS
# script's job: a tree somebody is working in, the tree's own services, its two
# databases and its registration — stopped, dropped and removed by this tree's own
# commands, never another tree's.
set -eu
tree=$1
die() { echo "retire: refusing — $*" >&2; exit 1; }

# A registration whose directory is gone has no services and no databases to drop.
[ -d "$tree" ] || { echo "retire: $tree is already gone"; exit 0; }
tree=$(cd "$tree" && pwd -P)
root=$(cd "$(dirname "$0")/.." && pwd -P)
[ "$tree" != "$root" ] || die "$tree is the main checkout"

# The fleet checks uncommitted work before it calls this, but a retire run by hand —
# or a commit made between the check and here — must not drop the databases and only
# then fail the removal. Untracked files count, ignored ones do not (.env.worktree,
# .venv — every ready worktree has those).
if [ "${2:-}" != --decide=delete ] \
   && [ -n "$(git -C "$tree" -c status.showUntrackedFiles=normal \
              status --porcelain --ignore-submodules=none)" ]; then
  die "$tree has uncommitted changes (rerun with --decide=delete to drop them)"
fi

# A mis-derived .env.worktree that names the main databases: `./dev db drop` would drop
# THOSE. Refuse the tree rather than trust the file.
if [ -f "$tree/.env.worktree" ]; then
  for _db in $(sed -n 's/^FOODDB_DB_NAME=//p; s/^FOODDB_TEST_DB_NAME=//p' "$tree/.env.worktree"); do
    case "$_db" in
      fooddb|fooddb__test) die "$tree's .env.worktree names the main database $_db" ;;
    esac
  done
fi

# Who is in the tree: every pid whose working directory sits under it. Missing lsof or
# an EMPTY answer is not "nobody" — this script itself always has a cwd, so empty
# means the question went unanswered, and `db drop` (drop ... with (force)) must not
# follow it.
command -v lsof >/dev/null 2>&1 || die 'no lsof — cannot prove the tree is empty'
pids_in_tree() {
  awk -v root="$tree" '
    /^p/ { pid = substr($0, 2) }
    /^n/ { d = substr($0, 2); sub(/ \(deleted\)$/, "", d)
           if (d == root || index(d, root "/") == 1) print pid }'
}
_t=$(lsof -a -d cwd -Fpn 2>/dev/null || true)
[ -n "$_t" ] || die 'lsof listed no working directories — cannot prove the tree is empty'

# Before `./dev down`, so a refusal changes nothing: everything rooted in the tree
# except the services its own pidfiles name (alive, running that service — the same
# proof ./dev uses) is somebody working in it.
_foreign=$(printf '%s\n' "$_t" | pids_in_tree)
for _pf in "$tree"/.dev/*.pid; do
  [ -f "$_pf" ] || continue
  _pid=$(cat "$_pf" 2>/dev/null) || continue
  kill -0 "$_pid" 2>/dev/null || continue
  ps -o command= -p "$_pid" 2>/dev/null | grep -qE 'fooddb (serve|worker)' || continue
  # Excluding the last foreign pid empties the list: grep answers 1 for "no lines out",
  # which `set -e` would read as a failure.
  _foreign=$(printf '%s\n' "$_foreign" | grep -vxF "$_pid" || true)
done
if [ -n "$_foreign" ]; then
  for _p in $_foreign; do ps -o pid=,command= -p "$_p" 2>/dev/null || true; done >&2
  die "process(es) rooted in $tree are not its services (listed above)"
fi

# `./dev down` stops only the services THIS worktree started (pidfile + cwd proof);
# the shared Postgres stays up — the other worktrees use it.
( cd "$tree" && ./dev down )

# What it started is stopped; anything still rooted in the tree is foreign, and the
# databases must not go while it lives.
_t=$(lsof -a -d cwd -Fpn 2>/dev/null || true)
[ -n "$_t" ] || die 'lsof listed no working directories — cannot prove the tree is empty'
_in=$(printf '%s\n' "$_t" | pids_in_tree)
if [ -n "$_in" ]; then
  for _p in $_in; do ps -o pid=,command= -p "$_p" 2>/dev/null || true; done >&2
  die "process(es) still rooted in $tree (listed above)"
fi

# Drop this worktree's dev and __test databases, only where a derivation exists: a
# tree that was never `./dev up` has no .env.worktree and no databases.
if [ -f "$tree/.env.worktree" ]; then
  ( cd "$tree" && ./dev db drop --yes )
fi
[ -f "$tree/STATE.md" ] && echo "retire: $tree/STATE.md goes with the tree" || true

# Remove the worktree; its .venv, .dev state and downloads go with it (`./dev` has no
# worktree-remove command).
if [ "${2:-}" = --decide=delete ]; then
  git -C "$root" worktree remove --force "$tree"
else
  git -C "$root" worktree remove "$tree"
fi
