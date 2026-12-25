"""`./dev clean` must never remove what still holds work, and a dry run must remove nothing.

The pure verdicts are proven on facts; the whole command is proven on a real repository in a
temp directory, because "would it remove a dirty tree" is a question about git, not about a
function's arguments. Worktrees are retired by `agent-fleet retire --worktree` when the
fleet is there — FOODDB_CLEAN_NO_MACHINE also switches that off, so in these tests a stale
tree is NAMED and nothing of it is removed.
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "dev_clean", Path(__file__).parents[1] / "scripts" / "dev_clean.py"
)
dev_clean = importlib.util.module_from_spec(spec)
sys.modules["dev_clean"] = dev_clean  # @dataclass resolves its __module__ through sys.modules
spec.loader.exec_module(dev_clean)

DONE = dev_clean.Facts(blocker=None, exists=True, procs=[], merged="on origin/main", unpushed=0)


class TestVerdict:
    """Every keep reason the issue names, and that an unanswerable question is a KEEP."""

    def test_a_merged_clean_pushed_idle_worktree_is_stale(self):
        assert dev_clean.verdict(DONE) == (True, "on origin/main")

    def test_blockers_keep(self):
        for b in ("it is the main worktree", "you are standing in it",
                  "its .git file is gone", "it has 1 uncommitted change",
                  "its git status could not be read"):
            f = dev_clean.Facts(**{**DONE.__dict__, "blocker": b})
            assert dev_clean.verdict(f) == (False, b)

    def test_a_live_process_keeps_it(self):
        f = dev_clean.Facts(**{**DONE.__dict__, "procs": ["pid 7 claude"]})
        assert dev_clean.verdict(f) == (False, "live process: pid 7 claude")

    def test_unpushed_commits_keep_it_even_when_merged(self):
        f = dev_clean.Facts(**{**DONE.__dict__, "unpushed": 2})
        assert dev_clean.verdict(f) == (False, "2 unpushed commit(s)")

    def test_an_unmerged_worktree_is_kept(self):
        f = dev_clean.Facts(**{**DONE.__dict__, "merged": None})
        assert dev_clean.verdict(f) == (False, "unmerged")

    def test_a_question_git_could_not_answer_keeps_it(self):
        f = dev_clean.Facts(**{**DONE.__dict__, "procs": None})
        assert dev_clean.verdict(f)[0] is False
        f = dev_clean.Facts(**{**DONE.__dict__, "unpushed": None})
        assert dev_clean.verdict(f)[0] is False

    def test_a_gone_directory_is_stale_whatever_else(self):
        f = dev_clean.Facts(blocker=None, exists=False, procs=None, merged=None, unpushed=None)
        assert dev_clean.verdict(f) == (True, "directory gone")


class TestSlotDatabases:
    def test_is_slot_db(self):
        assert dev_clean.is_slot_db("fooddb_dv_207")
        assert dev_clean.is_slot_db("fooddb_dv_207__test")
        for other in ("fooddb", "fooddb__gate_1", "fooddb__test", "fooddb_",
                      "postgres", "eait_fix"):
            assert not dev_clean.is_slot_db(other), other

    def test_db_verdict_keeps_hand_made_rows(self):
        db = dev_clean.Db(bytes=1, owner="fooddb", conns=0)
        ok, why = dev_clean.db_verdict("fooddb_a", db, {"merge_log": 2, "cannot_link": 0, "food_name": 0})
        assert not ok and "hand-made rows" in why and "merge_log: 2" in why
        ok, why = dev_clean.db_verdict("fooddb_a", db, None)
        assert not ok and "could not be read" in why
        ok, why = dev_clean.db_verdict("fooddb_a", db, {"merge_log": 0, "cannot_link": 0, "food_name": 0})
        assert ok and "empty" in why
        ok, why = dev_clean.db_verdict("fooddb_a__test", db, None)
        assert ok and "test database" in why

    def test_a_test_database_without_the_prefix_is_an_orphan_under_the_same_rules(self):
        """Hand-named test databases (`orv204_r2_s2__test` and similar) end in `__test`
        but have no `fooddb_` slot prefix: listed, and droppable on the same verdict —
        but one in use, owned by another role, or unanswerable is a KEEP that says why."""
        db = dev_clean.Db(bytes=1, owner="fooddb", conns=0)
        ok, why = dev_clean.db_verdict("orv206_a__test", db, None)
        assert ok and "test database" in why
        ok, why = dev_clean.db_verdict("orv206_a__test", dev_clean.Db(1, "fooddb", 2), None)
        assert not ok and "connection" in why
        ok, why = dev_clean.db_verdict("orv206_a__test", dev_clean.Db(1, "eait", 0), None)
        assert not ok and "owned by eait" in why
        ok, why = dev_clean.db_verdict("orv206_a__test", dev_clean.Db(1, None, 0), None)
        assert not ok and "owner" in why and "could not" in why
        ok, why = dev_clean.db_verdict("orv206_a__test", dev_clean.Db(1, "fooddb", None), None)
        assert not ok and "connections could not" in why

    def test_orphans_are_slot_databases_no_worktree_names(self):
        candidates = ["fooddb", "fooddb_a", "fooddb_a__test", "fooddb_b__test", "fooddb__gate_x"]
        live = {"fooddb_a", "fooddb_a__test"}
        assert dev_clean.orphan_dbs(candidates, live) == ["fooddb_b__test"]

    def test_a_claim_counts_as_the_shell_reads_it(self, tmp_path):
        """A database is an orphan only when no tree's own db.sh would use it."""
        env = tmp_path / ".env.worktree"
        env.write_text("export FOODDB_DB_NAME=fooddb_u # mine\nFOODDB_TEST_DB_NAME='fooddb_u__test'\n")
        assert dev_clean.live_db_names([tmp_path]) == {"fooddb", "fooddb_u", "fooddb_u__test"}
        env.write_text("exit 3\n")
        assert dev_clean.live_db_names([tmp_path]) is None

    def test_orphans_include_test_databases_named_by_hand(self):
        candidates = ["fooddb", "fooddb_a", "orv204_r2_s2__test", "orv206_a__test",
                      "scratch", "postgres"]
        live = {"fooddb_a", "orv204_r2_s2__test"}
        assert dev_clean.orphan_dbs(candidates, live) == ["orv206_a__test"]
        # The main pair is never an orphan, even if no worktree's env names it.
        assert dev_clean.orphan_dbs(["fooddb", "fooddb__test"], set()) == []

    def test_pg_databases_lists_test_dbs_with_owner_and_connections(self, monkeypatch):
        seen = []

        def fake_sh(args, cwd=dev_clean.ROOT, env=None):
            seen.append(" ".join(args))
            return "orv206_a__test|fooddb|8192|0\nfooddb_a|eait|4096|2\n"

        monkeypatch.setattr(dev_clean, "sh", fake_sh)
        dbs = dev_clean.pg_databases()
        assert "__test" in seen[0], "the query must list databases ending in __test"
        assert dbs["orv206_a__test"].bytes == 8192
        assert dbs["orv206_a__test"].owner == "fooddb"
        assert dbs["orv206_a__test"].conns == 0
        assert dbs["fooddb_a"].owner == "eait" and dbs["fooddb_a"].conns == 2


class TestRetireSteps:
    """A finished worktree is the fleet's to retire: the only step is
    `agent-fleet retire --worktree`, and without the fleet there is no step at all.
    A tree whose directory is gone gets no step either — the real retire answers
    "was already retired" and removes nothing, so the registration is named only."""

    def test_the_fleet_retires_it(self, monkeypatch, tmp_path):
        monkeypatch.setattr(dev_clean, "NO_MACHINE", False)
        monkeypatch.setattr(dev_clean.shutil, "which", lambda x: "/usr/bin/agent-fleet")
        steps = dev_clean.retire_steps(tmp_path, Path("/repo/main"))
        assert [s.cmd for s in steps] == [
            ["agent-fleet", "retire", "--worktree", str(tmp_path)]]

    def test_a_gone_directory_is_named_only(self, monkeypatch, tmp_path):
        monkeypatch.setattr(dev_clean, "NO_MACHINE", False)
        monkeypatch.setattr(dev_clean.shutil, "which", lambda x: "/usr/bin/agent-fleet")
        assert dev_clean.retire_steps(tmp_path / "gone", Path("/repo/main")) == []

    def test_no_fleet_means_only_a_name(self, monkeypatch, tmp_path):
        monkeypatch.setattr(dev_clean, "NO_MACHINE", False)
        monkeypatch.setattr(dev_clean.shutil, "which", lambda x: None)
        assert dev_clean.retire_steps(tmp_path, Path("/repo/main")) == []
        monkeypatch.setattr(dev_clean, "NO_MACHINE", True)
        monkeypatch.setattr(dev_clean.shutil, "which", lambda x: "/usr/bin/agent-fleet")
        assert dev_clean.retire_steps(tmp_path, Path("/repo/main")) == []


class TestLastStepGuards:
    """The checks re-run the moment before a destructive step — the world can have moved
    while the plan waited for an answer."""

    def test_a_branch_tip_is_re_read_before_the_delete(self, repo):
        main = repo / "main"
        tip = subprocess.run(
            ["git", "-C", str(main), "rev-parse", "refs/heads/merged-branch"],
            capture_output=True, text=True).stdout.strip()
        assert dev_clean.branch_tip_still(main, "merged-branch", tip) is None
        assert "moved" in dev_clean.branch_tip_still(main, "merged-branch", "0" * 40)
        assert "could not be re-read" in dev_clean.branch_tip_still(main, "nosuch", tip)

    def test_hand_tables_cover_a_reviewers_group_decisions(self, monkeypatch):
        """A refused group exists ONLY as product_group.decided_by — groups.decide writes
        no merge_log row for it — so the hand-made probe must ask that table."""
        queries = []
        monkeypatch.setattr(dev_clean, "sh",
                            lambda args, cwd=dev_clean.ROOT: queries.append(" ".join(args)) or "")
        dev_clean.db_human_rows("fooddb_x")
        assert "product_group" in queries[0]
        assert dev_clean.HAND_TABLES["product_group"] == "decided_by is not null"

    def test_the_main_databases_are_refused_by_name(self):
        # Whatever the plan said, the last step before a drop refuses these.
        assert dev_clean.db_still_orphan("fooddb") == "it is the main database"
        assert dev_clean.db_still_orphan("fooddb__test") == "it is the main database"

    def test_db_still_orphan_fails_closed_when_git_does_not_answer(self, monkeypatch):
        def boom():
            raise subprocess.CalledProcessError(1, "git worktree list")
        monkeypatch.setattr(dev_clean.dev_env, "worktrees", boom)
        assert dev_clean.db_still_orphan("fooddb_x") == "its claims could not be re-read"

    def test_dumps_guard_rechecks_the_tree(self, tmp_path, monkeypatch):
        f = tmp_path / "old.part"
        f.write_text("x")
        old = time.time() - dev_clean.TEMP_MIN_AGE_SECONDS - 60
        os.utime(f, (old, old))
        monkeypatch.setattr(dev_clean, "cwds", lambda: {7: "/repo/wt/dumps"})
        assert "running" in dev_clean.dumps_guard("/repo/wt", f)
        monkeypatch.setattr(dev_clean, "cwds", lambda: None)
        assert "could not be re-listed" in dev_clean.dumps_guard("/repo/wt", f)
        monkeypatch.setattr(dev_clean, "cwds", lambda: {7: "/elsewhere"})
        monkeypatch.setattr(dev_clean, "held_open_pids", lambda t: "")
        assert dev_clean.dumps_guard("/repo/wt", f) is None
        # ...and a held-open file is refused even past the day.
        monkeypatch.setattr(dev_clean, "held_open_pids", lambda t: "4242")
        assert dev_clean.dumps_guard("/repo/wt", f) == "it is held open"
        monkeypatch.setattr(dev_clean, "held_open_pids", lambda t: "")
        # And lsof not answering fails closed.
        monkeypatch.setattr(dev_clean, "held_open_pids", lambda t: None)
        assert dev_clean.dumps_guard("/repo/wt", f) == "lsof did not answer"
        monkeypatch.setattr(dev_clean, "held_open_pids", lambda t: "")
        # A file younger than a day is refused even with nothing running.
        f2 = tmp_path / "fresh.part"
        f2.write_text("x")
        assert dev_clean.dumps_guard("/repo/wt", f2) == "younger than a day now"


class TestMergedReason:
    """The PR part of mergedness: open is a KEEP, and a PR proves merged only at THIS tip."""

    def test_an_open_pr_is_a_keep(self, repo):
        root = repo
        merged, note = dev_clean.merged_reason(
            root / "unmerged", "unmerged",
            {"unmerged": {"open": 20, "closed": (9, "closed", "oldsha")}})
        assert merged is None and "#20" in note

    def test_a_closed_pr_at_another_tip_proves_nothing(self, repo):
        root = repo
        merged, note = dev_clean.merged_reason(
            root / "unmerged", "unmerged",
            {"unmerged": {"closed": (9, "merged", "notthetip")}})
        assert merged is None and "#9" in note and "closed unmerged" in note

    def test_a_merged_pr_at_this_tip_marks_it(self, repo):
        root = repo
        head = subprocess.run(["git", "-C", str(root / "unmerged"), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        merged, _ = dev_clean.merged_reason(
            root / "unmerged", "unmerged",
            {"unmerged": {"closed": (9, "merged", head)}})
        assert merged is not None and "#9" in merged


class TestBranches:
    def test_merged_reasons(self):
        """Merged is an ancestor of origin/main or the head of a merged PR — nothing else.
        `git cherry`'s patch-id ignores white space, so a commit whose patch landed under
        another sha (a squash, a re-indenting cherry-pick) used to read as merged; it
        holds real work the verdict must keep."""
        checked = {"main": "/repo/main", "wt": "/repo/wt"}
        assert dev_clean.branch_reason("main", "a1", checked, True, None) is None
        assert dev_clean.branch_reason("wt", "a1", checked, True, None) is None
        assert dev_clean.branch_reason("b", "a1", {}, True, None) == "tip is on origin/main"
        assert dev_clean.branch_reason("b", "a1", {}, False, 7) == "PR #7 merged at this tip"
        assert dev_clean.branch_reason("b", "a1", {}, False, None) is None


class TestProcessLocale:
    def test_ps_and_lsof_run_under_a_utf8_locale(self, monkeypatch, tmp_path):
        """ssh and timer environments can lack a UTF-8 locale: ps and lsof then mangle
        non-ASCII paths, and a live process under one goes unseen. The calls that read
        paths run with LC_ALL set to a UTF-8 locale (C.UTF-8; UTF-8 on macOS)."""
        calls = []

        class Out:
            stdout = stderr = ""
            returncode = 0

        monkeypatch.setattr(dev_clean.subprocess, "run",
                            lambda args, **kw: calls.append(kw.get("env")) or Out())
        dev_clean.cwds()
        dev_clean.process_table()
        dev_clean.held_open_pids(tmp_path / "x")
        assert len(calls) == 3
        for env in calls:
            assert env is not None and "UTF-8" in env["LC_ALL"]


class TestLeftoverProcesses:
    def test_only_ours_and_only_in_gone_roots(self):
        procs = [
            (1, "fooddb serve", "/repo/main"),                       # live root
            (2, "/repo/gone/.venv/bin/fooddb worker", "/repo/gone"), # gone, ours
            (3, "vim x.py", "/repo/gone"),                           # gone, not ours
            (4, "fooddb worker", "/other/place"),                    # not this repo's tree
        ]
        gone = ["/repo/gone"]
        assert dev_clean.leftover_pids(procs, gone) == [
            (2, "fooddb worker rooted in retired worktree /repo/gone")]


class TestUvCachePrune:
    """`uv cache prune` waits on the cache's `.lock` file — a held lock, not a slow
    prune, is what ate the first run's 120 s (proven on a held lock in a temp
    UV_CACHE_DIR: prune blocked until killed; free, it finishes at once). The plan
    names a held lock as a KEEP, never `--force`s it, and a prune that cannot run is
    reported but does not fail the clean."""

    def test_the_lock_probe_reads_a_held_lock(self, tmp_path):
        import fcntl
        fd = os.open(tmp_path / ".lock", os.O_CREAT | os.O_RDWR)
        try:
            assert dev_clean.uv_cache_lock_blocker(tmp_path) is None  # free
            fcntl.flock(fd, fcntl.LOCK_EX)
            why = dev_clean.uv_cache_lock_blocker(tmp_path)
            assert why is not None and "uv process" in why
        finally:
            os.close(fd)
        assert dev_clean.uv_cache_lock_blocker(tmp_path) is None  # released

    def test_a_missing_lock_file_is_free(self, tmp_path):
        assert dev_clean.uv_cache_lock_blocker(tmp_path) is None

    def test_a_held_lock_is_a_keep_line_a_free_one_a_run(self, tmp_path, monkeypatch):
        import fcntl
        monkeypatch.setattr(dev_clean.shutil, "which", lambda x: "/usr/bin/uv")
        monkeypatch.setattr(dev_clean, "sh", lambda *a, **kw: f"{tmp_path}\n")
        monkeypatch.setattr(dev_clean, "du_kb", lambda p: None)
        a = dev_clean.uv_prune_action(tmp_path.parent)
        assert a.line.startswith("RUN") and a.advisory and a.steps
        fd = os.open(tmp_path / ".lock", os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            a = dev_clean.uv_prune_action(tmp_path.parent)
            assert a.line.startswith("KEEP") and "uv process" in a.line
            assert not a.steps  # a KEEP has nothing to run
        finally:
            os.close(fd)

    def test_the_timeout_message_names_the_lock(self, monkeypatch):
        def boom(*a, **kw):
            raise subprocess.TimeoutExpired("uv", dev_clean.UV_PRUNE_TIMEOUT)
        monkeypatch.setattr(dev_clean.subprocess, "run", boom)
        ok, note = dev_clean.run_step(
            dev_clean.Step("prune uv cache", ["uv", "cache", "prune"], Path("/x")))
        assert not ok and "lock" in note and str(dev_clean.UV_PRUNE_TIMEOUT) in note

    def test_a_prune_that_cannot_run_does_not_fail_the_clean(self, capsys):
        held = dev_clean.Action(
            "RUN    uv cache prune", 0,
            [dev_clean.Step("prune uv cache", ["false"], Path("/"))],
            guard=lambda: "another uv process holds the cache lock",
            advisory=True)
        freed, failed = dev_clean.apply([held], True)
        assert failed == 0 and "skipped" in capsys.readouterr().out
        errored = dev_clean.Action(
            "RUN    uv cache prune", 0,
            [dev_clean.Step("prune uv cache", ["false"], Path("/"))],
            advisory=True)
        freed, failed = dev_clean.apply([errored], True)
        assert failed == 0 and "✗" in capsys.readouterr().out

    def test_what_fails_the_clean_is_on_stderr_with_its_reason(self, capsys):
        def action(name, cmd, **kw):
            return dev_clean.Action(name, 0, [dev_clean.Step("retire it", cmd, Path("/"))], name=name, **kw)
        freed, failed = dev_clean.apply([
            action("fine", ["true"]),
            action("refused", ["sh", "-c", "echo 'the checkout is old; nothing removed' >&2; exit 1"]),
            action("changed", ["true"], guard=lambda: "somebody is in it"),
            action("cache", ["false"], advisory=True)], True)
        said = capsys.readouterr()
        assert failed == 2
        assert said.err.splitlines() == [
            "    ✗ refused: retire it — the checkout is old; nothing removed",
            "    — changed: skipped — somebody is in it (the plan's verdict no longer holds)"]
        assert "✓ fine" in said.out and "✗ cache" in said.out


def make_repo(root: Path) -> Path:
    """A real repository: main, a merged-and-clean worktree, a git-listed tree whose
    directory is gone, a dirty one and an unmerged one, and a `dumps/` in main holding
    aged dumps, a half download, a fresh file and a stale match dir.
    The real `dev_clean.py`/`dev_env.py` are committed into it — a checkout's scripts act
    on their own repo, so the copy under test is the temp repo's own."""

    def git(cwd, *args):
        r = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=cwd, capture_output=True, text=True)
        assert r.returncode == 0, f"git {args}: {r.stderr}"
        return r.stdout

    git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
    git(root, "clone", "-q", "origin.git", "main")
    main = root / "main"
    scripts = Path(__file__).parents[1] / "scripts"
    (main / "scripts").mkdir()
    for f in ("dev_clean.py", "dev_env.py"):
        shutil.copy(scripts / f, main / "scripts" / f)
    (main / ".gitignore").write_text(
        ".venv/\n.dev/\n.env.worktree\n.fooddb-slot\ndumps/\n.cache/\n")
    (main / "a").write_text("a\n")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "a")
    git(main, "push", "-q", "origin", "main")

    # The dumps dir: four days of ODbL dumps (the app keeps the newest 3), a half-written
    # `.part`, a file a hand download left, a fresh `.part` still writing, and a match-work
    # dir a killed run abandoned — the sweepable ones aged past a day.
    dumps = main / "dumps"
    (dumps / "match-work" / "fooddb-match-dead99").mkdir(parents=True)
    for i, day in enumerate(("2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04")):
        (dumps / f"fooddb-off-odbl-{day}.json").write_text("{}")
        (dumps / f"fooddb-off-odbl-{day}.ndjson.gz").write_bytes(b"x" * (i + 1))
    (dumps / "fooddb-off-odbl-2026-01-05.ndjson.gz.part").write_text("half")
    (dumps / "off-products-hand-download.json.gz").write_text("big")
    (dumps / "fresh-download.part").write_text("still writing")
    old = time.time() - dev_clean.TEMP_MIN_AGE_SECONDS - 3600
    for f in [dumps / "fooddb-off-odbl-2026-01-01.json",
              dumps / "fooddb-off-odbl-2026-01-01.ndjson.gz",
              dumps / "fooddb-off-odbl-2026-01-05.ndjson.gz.part",
              dumps / "off-products-hand-download.json.gz",
              dumps / "match-work" / "fooddb-match-dead99"]:
        os.utime(f, (old, old))

    # A merged, clean, idle worktree.
    git(main, "worktree", "add", "-q", "-b", "done", str(root / "done"))
    done = root / "done"
    (done / "stub").write_text("s\n")
    git(done, "add", "-A")
    git(done, "commit", "-qm", "stubs")
    git(done, "push", "-q", "origin", "done")
    # Merged for real: `-s ours` keeps main's content (its real scripts) while done's tip
    # becomes main's ancestor — the same verdict a squash merge leaves.
    git(main, "merge", "-q", "-s", "ours", "done", "-m", "merge done")
    git(main, "push", "-q", "origin", "main")

    # A worktree git lists whose directory is gone.
    git(main, "worktree", "add", "-q", "-b", "ghost", str(root / "ghost"))
    shutil.rmtree(root / "ghost")

    # Merged but dirty: work that exists nowhere else.
    git(main, "worktree", "add", "-q", "-b", "dirty", str(root / "dirty"))
    (root / "dirty" / "new").write_text("unsaved\n")

    # Pushed but never merged.
    git(main, "worktree", "add", "-q", "-b", "unmerged", str(root / "unmerged"))
    (root / "unmerged" / "b").write_text("b\n")
    git(root / "unmerged", "add", "b")
    git(root / "unmerged", "commit", "-qm", "b")
    git(root / "unmerged", "push", "-q", "origin", "unmerged")

    # A worktree nested under an ignored folder of another: `outer`'s git status cannot
    # see `inner`, so only the registered-worktrees check saves it.
    git(main, "worktree", "add", "-q", "-b", "outer", str(root / "outer"))
    git(main, "worktree", "add", "-q", "-b", "inner",
        str(root / "outer" / ".cache" / "inner"))

    # Fresh out of the box: its tip IS main's, no commits of its own yet — a spawn or a
    # paused agent looks exactly like this.
    git(main, "worktree", "add", "-q", "-b", "fresh", str(root / "fresh"))

    # Detached with an unpushed commit no ref keeps.
    git(main, "worktree", "add", "-q", "--detach", str(root / "detached"))
    (root / "detached" / "d").write_text("d\n")
    git(root / "detached", "add", "d")
    git(root / "detached", "commit", "-qm", "d")

    # A branch whose MERGE COMMIT alone adds work: its parents are both on main, so
    # `git cherry` sees nothing — the reviewer's repro deleted exactly this.
    git(main, "worktree", "add", "-q", "-b", "mrgw", str(root / "mrgw"))
    (main / "x.txt").write_text("x\n")
    git(main, "add", "x.txt")
    git(main, "commit", "-qm", "x")
    git(main, "push", "-q", "origin", "main")
    subprocess.run(["git", "-C", str(root / "mrgw"), "merge", "--no-commit", "main"],
                   capture_output=True, check=True)
    (root / "mrgw" / "w.txt").write_text("work only the merge holds\n")
    git(root / "mrgw", "add", "w.txt")
    git(root / "mrgw", "commit", "-qm", "merge main, plus work")
    git(main, "worktree", "remove", "--force", str(root / "mrgw"))

    # A merged local branch checked out nowhere.
    git(main, "branch", "merged-branch")
    # And an unmerged one.
    git(main, "branch", "unmerged-branch", "unmerged")

    # A squash-merge lookalike with no PR: its one commit was cherry-picked onto main, so
    # `git cherry` cleared it while its tip is no ancestor — the proof #213 removes,
    # because patch-id ignores white space and this branch holds work.
    git(main, "worktree", "add", "-q", "-b", "cherry", str(root / "cherrywt"))
    (root / "cherrywt" / "c").write_text("c\n")
    git(root / "cherrywt", "add", "c")
    git(root / "cherrywt", "commit", "-qm", "c")
    tip = git(root / "cherrywt", "rev-parse", "HEAD").strip()
    # A distinct committer date: identical tree+parent+message+second would give the pick
    # the SAME sha, and the branch would read as an ancestor instead.
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "cherry-pick", tip],
        cwd=main, capture_output=True, check=True,
        env={**os.environ, "GIT_COMMITTER_DATE": "2000-01-01T00:00:00"})
    git(main, "push", "-q", "origin", "main")
    git(main, "worktree", "remove", "--force", str(root / "cherrywt"))

    # A merged, pushed, CLEAN worktree stopped mid-rebase: the `break` leaves
    # `rebase-merge/` behind with nothing in `git status` — at work, and invisible
    # to the uncommitted-changes check.
    git(main, "worktree", "add", "-q", "-b", "midwork", str(root / "midwork"))
    mw = root / "midwork"
    (mw / "m").write_text("m\n")
    git(mw, "add", "m")
    git(mw, "commit", "-qm", "m")
    git(mw, "push", "-q", "origin", "midwork")
    git(main, "merge", "-q", "-s", "ours", "midwork", "-m", "merge midwork")
    git(main, "push", "-q", "origin", "main")
    subprocess.run(
        ["git", "-C", str(mw), "rebase", "-i", "HEAD~1"], capture_output=True, check=True,
        env={**os.environ, "GIT_SEQUENCE_EDITOR": "sed -i '1i break'"})

    return root


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    return make_repo(tmp_path_factory.mktemp("dev-clean").resolve())


@pytest.fixture()
def fresh_repo(tmp_path):
    """A repo of its own, for tests that apply: the module fixture is shared read-mostly."""
    return make_repo(tmp_path.resolve())


def clean(root, *args):
    script = root / "main" / "scripts" / "dev_clean.py"
    env = {**os.environ, "FOODDB_CLEAN_NO_MACHINE": "1"}
    r = subprocess.run([sys.executable, str(script), *args], cwd=root / "main",
                       capture_output=True, text=True, env=env)
    return r.returncode, r.stdout + r.stderr


class TestOnARealRepository:
    """The verdict on real git objects, and that a dry run removes nothing."""

    def test_dry_run_removes_nothing(self, repo):
        root = repo
        code, out = clean(root)
        assert code == 0
        assert f"KEEP  {root}/main" in out and "it is the main worktree" in out
        # Stale trees are NAMED — the fleet retires them, and there is none here.
        assert f"STALE {root}/done" in out and "retire it by hand" in out
        assert f"STALE {root}/ghost" in out and "directory gone" in out
        assert f"KEEP  {root}/dirty" in out and "uncommitted change" in out
        assert f"KEEP  {root}/unmerged" in out and "unmerged" in out
        # A worktree nested under outer's ignored dir saves them both.
        assert f"KEEP  {root}/outer" in out and "holds another worktree" in out
        assert f"KEEP  {root}/outer/.cache/inner" in out
        # A fresh tree: tip IS main's, no commits — a spawn looks exactly like this.
        assert f"KEEP  {root}/fresh" in out and "no work of its own" in out
        assert f"KEEP  {root}/detached" in out and "unpushed" in out
        # Merged, pushed and CLEAN — but stopped mid-rebase: work in flight is a KEEP
        # even when `git status` reads empty.
        assert f"KEEP  {root}/midwork" in out and "rebase" in out
        assert "KEEP  branch main" in out
        # ghost's registration still stands, so its branch is still checked out — named
        # for a hand, not deleted under it.
        assert f"KEEP  branch ghost  checked out in {root}/ghost" in out
        assert "DELETE branch merged-branch" in out
        # cherry's patch is on main under another sha, but its tip is no ancestor and no
        # PR closed at it: patch-id is not a merge proof any more — it is a KEEP.
        assert "KEEP  branch cherry" in out and "DELETE branch cherry" not in out
        assert "KEEP  branch unmerged-branch" in out
        # Its merge commit alone adds a file — cherry cannot see that work.
        assert "KEEP  branch mrgw" in out and "DELETE branch mrgw" not in out
        # The dumps dir: the AGED stale pieces go; the newest three days and the fresh
        # `.part` do not.
        assert re.search(r"RM +.*2026-01-01\.json  ", out)
        assert "half-written download" in out
        assert "hand download" in out
        assert "stale match work dir" in out
        assert "younger than a day" in out
        for day in ("2026-01-02", "2026-01-03", "2026-01-04"):
            assert not re.search(rf"RM +.*{day}", out), day
        # A dry run prints the commands it would run.
        assert "→ git" in out and "branch" in out
        assert "dry run" in out
        for name in ("done", "dirty", "unmerged", "outer", "outer/.cache/inner",
                     "fresh", "detached"):
            assert (root / name).is_dir(), name
        # A second dry run sees the same world — nothing ran, nothing was spent.
        assert clean(root)[0] == 0

    def test_apply(self, fresh_repo):
        root = fresh_repo
        code, out = clean(root, "--yes")
        # No fleet in the test environment: stale trees are named, never removed. ghost's
        # registration still holds its branch — it is KEPT, no delete is ever attempted.
        assert code == 0, out
        assert f"KEEP  branch ghost  checked out in {root}/ghost" in out
        assert "cannot delete branch" not in out
        assert (root / "done").is_dir() and "retire it by hand" in out
        assert (root / "dirty" / "new").exists()
        assert (root / "unmerged").is_dir()
        heads = subprocess.run(["git", "-C", str(root / "main"), "branch", "--format=%(refname:short)"],
                               capture_output=True, text=True).stdout.split()
        # merged-branch is deleted by `git branch -d`; cherry reads unmerged now and stays.
        assert "merged-branch" not in heads and "cherry" in heads
        assert {"done", "ghost", "unmerged", "unmerged-branch", "dirty", "main", "outer",
                "inner", "fresh", "mrgw", "midwork"} <= set(heads)
        assert (root / "outer" / ".cache" / "inner").is_dir()
        assert (root / "fresh").is_dir() and (root / "detached").is_dir()
        assert (root / "midwork").is_dir()  # mid-rebase is at work, kept
        # The dumps sweep: aged stale pieces gone, the newest three days and the fresh
        # `.part` kept.
        dumps = root / "main" / "dumps"
        for day in ("2026-01-02", "2026-01-03", "2026-01-04"):
            assert (dumps / f"fooddb-off-odbl-{day}.json").exists(), day
            assert (dumps / f"fooddb-off-odbl-{day}.ndjson.gz").exists(), day
        assert (dumps / "fresh-download.part").exists()
        for gone in ("fooddb-off-odbl-2026-01-01.json",
                     "fooddb-off-odbl-2026-01-01.ndjson.gz",
                     "fooddb-off-odbl-2026-01-05.ndjson.gz.part",
                     "off-products-hand-download.json.gz",
                     "match-work/fooddb-match-dead99"):
            assert not (dumps / gone).exists(), gone

    def test_unknown_argument_is_a_usage_error(self, repo):
        code, out = clean(repo, "--bogus")
        assert code == 2 and "usage" in out

    def test_a_process_keeps_the_dumps_it_may_be_writing(self, fresh_repo):
        """Any process rooted in the tree — not only `fooddb serve|worker` — keeps its
        dumps: a `run match` or a curl download writes exactly there."""
        root = fresh_repo
        dumps = root / "unmerged" / "dumps"
        dumps.mkdir()
        (dumps / "x.part").write_text("half")
        sleeper = subprocess.Popen(["sleep", "300"], cwd=dumps)
        try:
            code, out = clean(root)
        finally:
            sleeper.terminate()
            sleeper.wait()
        assert code == 0, out
        assert f"KEEP   {dumps}" in out and "a process is running" in out
        assert (dumps / "x.part").exists()

    def test_its_own_dev_stack_keeps_a_worktree(self, fresh_repo):
        """A merged, clean, pushed tree whose `./dev` stack is still running is a KEEP:
        the fleet's retire stops the stack — nothing here may call it safe to take down,
        pidfile or no pidfile."""
        root = fresh_repo
        done = root / "done"
        (done / ".dev").mkdir()
        proc = subprocess.Popen(
            ["bash", "-c", 'exec -a "fooddb serve" sleep 300'], cwd=done)
        (done / ".dev" / "serve.pid").write_text(str(proc.pid))
        try:
            code, out = clean(root)
        finally:
            proc.terminate()
            proc.wait()
        assert code == 0, out
        assert f"KEEP  {done}" in out and "live process" in out

    def test_the_fleet_retires_a_stale_tree(self, fresh_repo):
        """With `agent-fleet` on PATH, a stale tree's one step is the fleet's retire —
        a hand-made stub binary records the call."""
        root = fresh_repo
        fleet_stub(root)
        script = root / "main" / "scripts" / "dev_clean.py"
        env = {**os.environ, "FOODDB_CLEAN_NO_MACHINE": "",
               "PATH": f"{root}/fleetbin:{os.environ['PATH']}"}
        r = subprocess.run([sys.executable, str(script), "--yes"], cwd=root / "main",
                           capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (root / "fleet.log").read_text()
        assert f"agent-fleet retire --worktree {root}/done" in calls
        # A gone tree is only a registration: the fleet is never asked about it (the real
        # retire would answer "was already retired" and clear nothing), its branch stays.
        assert f"retire --worktree {root}/ghost" not in calls
        assert "✓ done: retire the worktree through agent-fleet" in r.stdout
        # The tree's own removal stays the fleet's — this script never deletes it;
        # its branch then goes with the tree the fleet took away.
        assert not (root / "done").exists()
        heads = subprocess.run(["git", "-C", str(root / "main"), "branch",
                                "--format=%(refname:short)"],
                               capture_output=True, text=True).stdout.split()
        assert {"done", "merged-branch"}.isdisjoint(heads)
        assert "ghost" in heads and "cherry" in heads


def fleet_stub(root: Path) -> Path:
    """A stand-in `agent-fleet` on a bin dir: logs its argv, and refuses `retire
    --worktree` on a dirty tree the way the real one does — the dirty/live/proof
    checks live there, not in this script. `docker` and `uv` are stubbed too, so the
    run needs no FOODDB_CLEAN_NO_MACHINE and the fleet lookup is really exercised."""
    stubdir = root / "fleetbin"
    stubdir.mkdir(exist_ok=True)
    (stubdir / "agent-fleet").write_text(
        f'#!/bin/sh\necho "agent-fleet $*" >> "{root}/fleet.log"\n'
        '[ "$1" = retire ] && [ "$2" = --worktree ] || exit 1\n'
        # A missing directory is a registration the fleet did not retire — the real
        # command answers so and removes nothing; the stub must answer the same.
        '[ -d "$3" ] || { echo "was already retired"; exit 0; }\n'
        '[ -n "$(git -C "$3" status --porcelain 2>/dev/null)" ] && {\n'
        '  echo "refusing: the worktree is dirty" >&2; exit 1; }\n'
        'git -C "$(dirname "$3")/main" worktree remove --force "$3"\n')
    (stubdir / "docker").write_text(
        f'#!/bin/sh\necho "docker $*" >> "{root}/fleet.log"\nexit 1\n')
    (stubdir / "uv").write_text(
        f'#!/bin/sh\necho "uv $*" >> "{root}/fleet.log"\nexit 0\n')
    for f in ("agent-fleet", "docker", "uv"):
        (stubdir / f).chmod(0o755)
    return stubdir


def in_pty(root, answer: bytes, on_prompt=None, path_extra: Path | None = None) -> tuple[int, str]:
    """`./dev clean` on a real terminal: it must show the plan, ask, and act on the answer.
    `on_prompt` runs between the question and the answer — the world can move in between."""
    import pty
    import select
    script = root / "main" / "scripts" / "dev_clean.py"
    env = {**os.environ, "FOODDB_CLEAN_NO_MACHINE": "1"}
    if path_extra is not None:
        env["PATH"] = f"{path_extra}:{env['PATH']}"
        # The fleet stub dir shadows docker/uv too, so NO_MACHINE can go off and the
        # real `shutil.which("agent-fleet")` path runs.
        env["FOODDB_CLEAN_NO_MACHINE"] = ""
    master, slave = pty.openpty()
    p = subprocess.Popen([sys.executable, str(script)], cwd=root / "main",
                         stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    buf, sent = b"", False
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if not sent and b"apply all of it?" in buf:
            if on_prompt:
                on_prompt()
            os.write(master, answer)
            sent = True
        if p.poll() is not None:
            break
        r, _, _ = select.select([master], [], [], 2)
        if r:
            try:
                buf += os.read(master, 65536)
            except OSError:
                break
    p.wait(timeout=30)
    try:
        while chunk := os.read(master, 65536):
            buf += chunk
    except OSError:
        pass
    os.close(master)
    return p.returncode, buf.decode(errors="replace")


class TestInteractive:
    def test_terminal_asks_and_yes_applies(self, fresh_repo):
        root = fresh_repo
        code, out = in_pty(root, b"y\n")
        assert "apply all of it?" in out
        # The branch deletes and the dumps sweep applied; the stale trees were only named
        # (no agent-fleet in this environment) and ghost's branch is KEPT, so nothing
        # fails.
        assert code == 0, out
        assert "✓ merged-branch" in out and "KEEP  branch cherry" in out
        assert f"KEEP  branch ghost  checked out in {root}/ghost" in out
        assert (root / "done").is_dir()
        assert not (root / "main" / "dumps" / "fooddb-off-odbl-2026-01-01.json").exists()

    def test_terminal_asks_and_no_removes_nothing(self, fresh_repo):
        root = fresh_repo
        code, out = in_pty(root, b"n\n")
        assert code == 0 and "nothing removed" in out
        assert (root / "done").is_dir()
        assert (root / "main" / "dumps" / "fooddb-off-odbl-2026-01-01.json").exists()

    def test_the_fleet_rechecks_the_verdict_after_the_prompt(self, fresh_repo):
        """The answer applies a plan of seconds ago — a tree that gained work while the
        prompt waited is refused by the fleet's own retire, not re-verdicted here."""
        root = fresh_repo
        stubdir = fleet_stub(root)
        code, out = in_pty(
            root, b"y\n", path_extra=stubdir,
            on_prompt=lambda: (root / "done" / "late.txt").write_text("started\n"))
        # The retire call still went out; the FLEET refused the now-dirty tree.
        assert "✗ done:" in out
        assert (root / "done" / "late.txt").exists()
        assert (root / "done").is_dir()

    def test_a_writer_started_during_the_prompt_keeps_its_dumps(self, fresh_repo):
        root = fresh_repo
        dumps = root / "unmerged" / "dumps"
        dumps.mkdir()
        (dumps / "live.part").write_text("half")
        holder = {}

        def start():
            holder["p"] = subprocess.Popen(["sleep", "300"], cwd=dumps)

        try:
            code, out = in_pty(root, b"y\n", on_prompt=start)
        finally:
            holder.get("p") and holder["p"].terminate()
        # The second plan is taken after the prompt — it sees the writer and keeps the dir.
        assert "a process is running" in out and (dumps / "live.part").exists()

    def test_a_branch_checked_out_during_the_prompt_is_not_deleted(self, fresh_repo):
        root = fresh_repo

        def add_wt():
            subprocess.run(
                ["git", "-C", str(root / "main"), "worktree", "add", "-q",
                 str(root / "wt2"), "merged-branch"], check=True, capture_output=True)

        code, out = in_pty(root, b"y\n", on_prompt=add_wt)
        # `merged-branch` was re-verdicted KEEP the moment wt2 took it.
        assert code == 0, out
        assert f"KEEP  branch merged-branch  checked out in {root}/wt2" in out
        # The second plan sees wt2 holding merged-branch: KEEP, no delete was ever listed.
        assert (root / "wt2").is_dir()
        r = subprocess.run(["git", "-C", str(root / "main"), "rev-parse", "--verify",
                            "refs/heads/merged-branch"], capture_output=True)
        assert r.returncode == 0

    def test_a_branch_tip_that_moved_during_the_prompt_is_not_deleted(self, tmp_path):
        """With no stale worktree the printed plan is reused after the prompt: a branch
        delete judged one tip but deletes whatever the name points to when it runs. The
        guard re-reads the tip and skips a branch that moved."""
        root = tmp_path.resolve()

        def git(cwd, *args):
            r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                               cwd=cwd, capture_output=True, text=True)
            assert r.returncode == 0, f"git {args}: {r.stderr}"
            return r.stdout

        git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
        git(root, "clone", "-q", "origin.git", "main")
        main = root / "main"
        scripts = Path(__file__).parents[1] / "scripts"
        (main / "scripts").mkdir()
        for f in ("dev_clean.py", "dev_env.py"):
            shutil.copy(scripts / f, main / "scripts" / f)
        git(main, "add", "-A")
        git(main, "commit", "-qm", "s")
        git(main, "push", "-q", "origin", "main")
        # `sq`: merged for real — its tip is an ancestor of main's, checked out nowhere,
        # so DELETE by -d. Only main is a worktree, so nothing is stale and the prompt's
        # plan is the one applied.
        git(main, "worktree", "add", "-q", "-b", "sq", str(root / "wt"))
        (root / "wt" / "w").write_text("w\n")
        git(root / "wt", "add", "w")
        git(root / "wt", "commit", "-qm", "w")
        git(main, "merge", "-q", "-m", "merge sq", "sq")
        git(main, "push", "-q", "origin", "main")
        git(main, "worktree", "remove", str(root / "wt"))
        moved = []

        def move():
            git(main, "worktree", "add", "-q", str(root / "wt"), "sq")
            (root / "wt" / "late").write_text("late\n")
            git(root / "wt", "add", "late")
            git(root / "wt", "commit", "-qm", "late")
            moved.append(git(root / "wt", "rev-parse", "HEAD").strip())
            git(main, "worktree", "remove", "--force", str(root / "wt"))

        code, out = in_pty(root, b"y\n", on_prompt=move)
        assert "DELETE branch sq" in out
        assert "skipped" in out and "its tip moved" in out
        assert code == 1
        still = subprocess.run(["git", "-C", str(main), "rev-parse",
                                "refs/heads/sq"], capture_output=True, text=True)
        assert still.returncode == 0 and still.stdout.strip() == moved[0]
