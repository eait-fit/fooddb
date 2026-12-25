#!/bin/sh
# Lists what stayed behind: one line for each thing that belongs to NO existing
# worktree, as "<bytes or -> <name>". Prints nothing when nothing is left.
# Removes nothing.
#
# The listing itself is the repository's own: `./dev clean` with stdin off a tty is a
# dry run that only names what it would drop, delete or leave for a hand — this script
# reprints those lines in the fleet's shape and invents no judgement of its own. Sizes
# are the dry run's own human ones. A STALE worktree still exists, so its line is not
# this listing's to print, unless only its registration is left. A listing that could not
# be made (Postgres down, no lsof) prints as such: silence means nothing is left.
set -eu
cd "$(dirname "$0")/.."

# `</dev/null`: run by hand on a terminal, `./dev clean` would ask "apply all of it?" —
# forced off a tty it is only ever the dry listing. And the listing is captured BEFORE
# the pipe: a failed `./dev clean` exits this script through `set -e` instead of
# reading as an empty all-clear through awk's own success.
out=$(./dev clean </dev/null)

printf '%s\n' "$out" | awk '
  /^  (DROP|KEEP)   database / { sub(/^  (DROP|KEEP)   database /, ""); print "- " $0; next }
  /^  DELETE branch /          { sub(/^  DELETE branch /, "");          print "- " $0; next }
  /^[a-z]+$/                   { section = $0; next }
  /^  SKIP / && (section == "databases" || section == "processes") {
                                 sub(/^  SKIP +/, "");                  print "- could not look for left " section ": " $0; next }
  /^  STALE .*only a registration left/ { sub(/^  STALE /, "");      print "- " $0; next }
  /^  LEAVE  /                 { sub(/^  LEAVE +/, "");                 print "- " $0; next }
'
