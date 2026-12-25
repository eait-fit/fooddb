#!/bin/sh
# The fleet runs this to retire a worktree, in the main checkout. $1 is the worktree;
# $2 is --decide=delete when its uncommitted changes were accepted for deletion.
# Exit 0: the worktree is gone. Any other exit: refused, and what prints says why.
# The refusals and the order of the steps are the repository's own: scripts/dev_retire.py.
set -eu
cd "$(dirname "$0")/.."
exec ./dev retire "$@"
