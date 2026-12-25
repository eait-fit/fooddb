#!/bin/sh
# The fleet runs this in the main checkout when the disk is short, while agents work.
# The repository's own `./dev clean --yes` does the whole pass: it refuses a worktree
# somebody is in, uncommitted or unpushed work, a database with hand-made rows or live
# connections — and applies only the stale half: finished worktrees (through
# `agent-fleet retire`, which re-proves every refusal), merged branches, orphan
# databases, tool caches, stale dumps, the uv cache and dangling images.
set -eu
cd "$(dirname "$0")/.."
exec ./dev clean --yes
