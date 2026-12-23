#!/bin/sh
# The agent-fleet `retire` hook: called as `retire.sh <worktree> [--decide=…]` from the main
# checkout when the fleet retires a worktree. The deciding lives in dev_clean.py so a by-hand
# `./dev clean` retires a worktree the same way the fleet does.
exec uv run --no-project python "$(dirname "$0")/dev_clean.py" retire "$@"
