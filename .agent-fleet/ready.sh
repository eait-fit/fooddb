#!/bin/sh
# The fleet runs this in a NEW worktree, before the agent starts. $1 is the worktree and
# also the working directory. A non-zero exit fails the spawn. Keep it quick: services
# start when the agent asks (`./dev up --all`), not here.
set -eu
cd "$1"

# `./dev up` with no service flags does all of it: `uv sync`, scripts/dev_env.py setup
# (.env.worktree + .fooddb-slot, this worktree's own API port and database names), the
# shared Postgres, and this worktree's dev + __test databases created and the dev one
# migrated. `./dev test` works from this point on.
#
# It does not bring the main checkout's .env (secrets/settings the checkout does not
# hold): ./dev has no command that provisions it, so nothing is copied.
./dev up
