"""`./dev clean` must never remove what still holds work, and a dry run must remove nothing.

The pure verdicts are proven on facts; the whole command is proven on a real repository in a
temp directory, because "would it remove a dirty tree" is a question about git, not about a
function's arguments. The retire steps are the target worktree's own commands, so the 'done'
worktree carries stub `dev`, `scripts/db.sh` and `scripts/dev_env.py` that record what ran.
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
        ok, why = dev_clean.db_verdict("fooddb_a", 1, {"merge_log": 2, "cannot_link": 0, "food_name": 0})
        assert not ok and "hand-made rows" in why and "merge_log: 2" in why
        ok, why = dev_clean.db_verdict("fooddb_a", 1, None)
        assert not ok and "could not be read" in why
        ok, why = dev_clean.db_verdict("fooddb_a", 1, {"merge_log": 0, "cannot_link": 0, "food_name": 0})
        assert ok and "empty" in why
        ok, why = dev_clean.db_verdict("fooddb_a__test", 1, None)
        assert ok and "test database" in why

    def test_orphans_are_slot_databases_no_worktree_names(self):
        candidates = ["fooddb", "fooddb_a", "fooddb_a__test", "fooddb_b__test", "fooddb__gate_x"]
        live = {"fooddb_a", "fooddb_a__test"}
        assert dev_clean.orphan_dbs(candidates, live) == ["fooddb_b__test"]


class TestRetirePlan:
    main = Path("/repo/main")

    def test_a_gone_tree_needs_only_its_entry_cleared(self):
        steps = dev_clean.retire_plan(Path("/repo/gone"), self.main, exists=False,
                                      claimed=set())
        assert [s.cmd for s in steps] == [
            ["git", "worktree", "remove", "--force", "/repo/gone"]]
        assert steps[0].cwd == self.main

    def test_steps_are_the_worktrees_own_commands(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / ".dev").mkdir(parents=True)
        (wt / "scripts").mkdir()
        (wt / "dev").touch()
        (wt / "scripts" / "db.sh").touch()
        (wt / "scripts" / "dev_env.py").touch()
        (wt / ".env.worktree").write_text(
            "FOODDB_DB_NAME=fooddb_x\nFOODDB_TEST_DB_NAME=fooddb_x__test\n")
        steps = dev_clean.retire_plan(wt, self.main, exists=True, claimed=set())
        assert [(s.label, s.cmd, s.cwd) for s in steps] == [
            ("stop the stack", [str(wt / "dev"), "down"], wt),
            ("drop the databases fooddb_x and fooddb_x__test",
             ["sh", "scripts/db.sh", "drop", "--yes"], wt),
            ("remove its env files",
             ["uv", "run", "--no-project", "python", "scripts/dev_env.py", "clean"], wt),
            ("remove the worktree", ["git", "worktree", "remove", str(wt)], self.main),
        ]

    def test_no_env_file_means_no_drop_step_never_a_default(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / "scripts").mkdir(parents=True)
        (wt / "scripts" / "db.sh").touch()
        steps = dev_clean.retire_plan(wt, self.main, exists=True, claimed=set())
        assert not any("drop" in s.label for s in steps)

    def test_an_env_naming_anothers_database_gets_no_drop_step(self, tmp_path):
        """A `.env.worktree` copied from elsewhere must not hand `db.sh` a foreign or a
        non-slot name to drop — the reviewer watched it offer to drop `fooddb` itself."""
        wt = tmp_path / "wt"
        (wt / "scripts").mkdir(parents=True)
        (wt / "scripts" / "db.sh").touch()
        (wt / ".env.worktree").write_text("FOODDB_DB_NAME=fooddb\n")
        steps = dev_clean.retire_plan(wt, self.main, exists=True, claimed=set())
        assert not any("drop" in s.label for s in steps)
        (wt / ".env.worktree").write_text("FOODDB_DB_NAME=fooddb_x\n")
        steps = dev_clean.retire_plan(wt, self.main, exists=True,
                                      claimed={"fooddb", "fooddb_x"})
        assert not any("drop" in s.label for s in steps)
        # ...and a test name that is not the derived one vetoes it too — `db.sh` drops the
        # name the FILE holds (the reviewer's repro dropped `fooddb` through this door).
        (wt / ".env.worktree").write_text(
            "FOODDB_DB_NAME=fooddb_done\nFOODDB_TEST_DB_NAME=fooddb\n")
        steps = dev_clean.retire_plan(wt, self.main, exists=True, claimed=set())
        assert not any("drop" in s.label for s in steps)
        assert "test name" in dev_clean.env_db_problem(wt, set())


class TestPidfiles:
    """A pidfile is never trusted on its own — dev.sh's rule: alive + this service +
    this worktree. A stale file that names a recycled pid excuses nothing."""

    def test_a_stale_pidfile_excuses_nothing(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / ".dev").mkdir(parents=True)
        (wt / ".dev" / "worker.pid").write_text("7")
        ps = {7: (1, "sleep 60"), 8: (1, "fooddb serve"), 9: (8, "uv run x")}
        dirs = {7: str(wt), 8: str(wt), 9: str(wt)}
        # 7's cmd is not the service needle: its pidfile excuses nothing.
        assert dev_clean.own_service_pids(wt, ps, dirs) == set()
        # A verified service excuses itself and its children.
        (wt / ".dev" / "worker.pid").write_text("8")
        assert dev_clean.own_service_pids(wt, ps, dirs) == {8, 9}
        # ...but only while it is rooted in THIS tree.
        assert dev_clean.own_service_pids(
            wt, ps, {**dirs, 8: "/repo/other", 9: str(wt)}) == set()

    def test_the_main_databases_are_refused_by_name(self):
        # Whatever the plan said, the last step before a drop refuses these.
        assert dev_clean.db_still_orphan("fooddb") == "it is the main database"
        assert dev_clean.db_still_orphan("fooddb__test") == "it is the main database"

    def test_db_still_orphan_fails_closed_when_git_does_not_answer(self, monkeypatch):
        def boom():
            raise subprocess.CalledProcessError(1, "git worktree list")
        monkeypatch.setattr(dev_clean.dev_env, "worktrees", boom)
        assert dev_clean.db_still_orphan("fooddb_x") == "its claims could not be re-read"

    def test_kill_guard_rechecks_the_pid(self, monkeypatch):
        monkeypatch.setattr(dev_clean, "cwds", lambda: {7: "/repo/gone", 8: "/elsewhere"})
        monkeypatch.setattr(dev_clean, "process_table",
                            lambda: {7: (1, "fooddb serve"), 8: (1, "vim")})
        assert dev_clean.kill_guard(7, "/repo/gone") is None
        assert dev_clean.kill_guard(9, "/repo/gone") == "it already exited"
        assert "recycled" in dev_clean.kill_guard(8, "/repo/gone")
        monkeypatch.setattr(dev_clean, "process_table", lambda: {7: (1, "bash")})
        assert "not ours" in dev_clean.kill_guard(7, "/repo/gone")
        monkeypatch.setattr(dev_clean, "cwds", lambda: None)
        assert "could not be re-listed" in dev_clean.kill_guard(7, "/repo/gone")

    def test_dumps_guard_rechecks_the_tree(self, monkeypatch):
        monkeypatch.setattr(dev_clean, "cwds", lambda: {7: "/repo/wt/dumps"})
        assert dev_clean.dumps_guard("/repo/wt") == "a process is running in it now"
        monkeypatch.setattr(dev_clean, "cwds", lambda: None)
        assert "could not be re-listed" in dev_clean.dumps_guard("/repo/wt")
        monkeypatch.setattr(dev_clean, "cwds", lambda: {7: "/elsewhere"})
        assert dev_clean.dumps_guard("/repo/wt") is None

    def test_a_retire_probes_its_own_database(self, tmp_path, monkeypatch):
        """The same hand-made rows that keep an orphan alive keep a retiring tree's db."""
        wt = tmp_path / "wt"
        (wt / "scripts").mkdir(parents=True)
        (wt / "scripts" / "db.sh").touch()
        (wt / ".env.worktree").write_text("FOODDB_DB_NAME=fooddb_x\n")
        monkeypatch.setattr(dev_clean, "pg_running", lambda: True)
        empty = {"merge_log": 0, "cannot_link": 0, "food_name": 0, "observation": 0}
        monkeypatch.setattr(dev_clean, "db_human_rows",
                            lambda n: {**empty, "observation": 3})
        assert "hand-made rows" in dev_clean.retire_db_problem(wt)
        monkeypatch.setattr(dev_clean, "db_human_rows", lambda n: None)
        assert "could not be read" in dev_clean.retire_db_problem(wt)
        monkeypatch.setattr(dev_clean, "db_human_rows", lambda n: dict(empty))
        assert dev_clean.retire_db_problem(wt) is None

    def test_branch_still_free(self, repo, monkeypatch):
        root, _ = repo
        trees = [(root / "unmerged", "unmerged"), (root / "main", "main")]
        monkeypatch.setattr(dev_clean.dev_env, "worktrees", lambda: trees)
        assert dev_clean.branch_still_free("unmerged") == \
            f"checked out in {root}/unmerged"
        assert dev_clean.branch_still_free("merged-branch") is None
        gd = subprocess.run(
            ["git", "-C", str(root / "unmerged"), "rev-parse", "--git-dir"],
            capture_output=True, text=True).stdout.strip()
        gd = Path(gd) if Path(gd).is_absolute() else root / "unmerged" / gd
        (gd / "rebase-merge").mkdir()
        (gd / "rebase-merge" / "head-name").write_text("refs/heads/merged-branch\n")
        assert "mid-rebase" in dev_clean.branch_still_free("merged-branch")

    def test_no_cwd_answer_means_no_excused_pids(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / ".dev").mkdir(parents=True)
        (wt / ".dev" / "worker.pid").write_text("8")
        ps = {8: (1, "fooddb serve")}
        assert dev_clean.own_service_pids(wt, ps, None) == set()


class TestMergedReason:
    """The PR part of mergedness: open is a KEEP, and a PR proves merged only at THIS tip."""

    def test_an_open_pr_is_a_keep(self, repo):
        root, _ = repo
        merged, note = dev_clean.merged_reason(
            root / "unmerged", "unmerged",
            {"unmerged": {"open": 20, "closed": (9, "closed", "oldsha")}})
        assert merged is None and "#20" in note

    def test_a_closed_pr_at_another_tip_proves_nothing(self, repo):
        root, _ = repo
        merged, note = dev_clean.merged_reason(
            root / "unmerged", "unmerged",
            {"unmerged": {"closed": (9, "merged", "notthetip")}})
        assert merged is None and "#9" in note and "closed unmerged" in note

    def test_a_merged_pr_at_this_tip_marks_it(self, repo):
        root, _ = repo
        head = subprocess.run(["git", "-C", str(root / "unmerged"), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        merged, _ = dev_clean.merged_reason(
            root / "unmerged", "unmerged",
            {"unmerged": {"closed": (9, "merged", head)}})
        assert merged is not None and "#9" in merged


class TestBranches:
    def test_merged_reasons(self):
        checked = {"main": "/repo/main", "wt": "/repo/wt"}
        assert dev_clean.branch_reason("main", "a1", checked, True, False, None) is None
        assert dev_clean.branch_reason("wt", "a1", checked, True, False, None) is None
        assert dev_clean.branch_reason("b", "a1", {}, True, False, None) == "tip is on origin/main"
        assert dev_clean.branch_reason("b", "a1", {}, False, True, None) == \
            "every commit is in origin/main"
        assert dev_clean.branch_reason("b", "a1", {}, False, False, 7) == \
            "PR #7 merged at this tip"
        assert dev_clean.branch_reason("b", "a1", {}, False, False, None) is None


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


def make_repo(root: Path) -> tuple[Path, Path]:
    """A real repository: main, a merged-and-clean worktree with the stub commands retire
    runs, a git-listed tree whose directory is gone, a dirty one and an unmerged one, and
    a `dumps/` in main holding old dumps, a half download and a stale match dir.
    The real `dev_clean.py`/`dev_env.py` are committed into it — a checkout's scripts act
    on their own repo, so the copy under test is the temp repo's own."""

    def git(cwd, *args):
        r = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=cwd, capture_output=True, text=True)
        assert r.returncode == 0, f"git {args}: {r.stderr}"
        return r.stdout

    marker = root / "marker.log"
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
    # The dumps dir: four days of ODbL dumps (the app keeps the newest 3), a half-written
    # `.part`, a file a hand download left, and a match-work dir a killed run abandoned.
    dumps = main / "dumps"
    (dumps / "match-work" / "fooddb-match-dead99").mkdir(parents=True)
    for i, day in enumerate(("2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04")):
        (dumps / f"fooddb-off-odbl-{day}.json").write_text("{}")
        (dumps / f"fooddb-off-odbl-{day}.ndjson.gz").write_bytes(b"x" * (i + 1))
    (dumps / "fooddb-off-odbl-2026-01-05.ndjson.gz.part").write_text("half")
    (dumps / "off-products-hand-download.json.gz").write_text("big")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "a")
    git(main, "push", "-q", "origin", "main")

    # A merged, clean, idle worktree carrying the stub commands retire runs.
    git(main, "worktree", "add", "-q", "-b", "done", str(root / "done"))
    done = root / "done"
    (done / "dev").write_text(
        f'#!/bin/sh\n[ "$1" = down ] && echo down >> "{marker}"\n')
    (done / "dev").chmod(0o755)
    (done / "scripts" / "db.sh").write_text(
        f'#!/bin/sh\n[ "$1" = drop ] && echo "db $*" >> "{marker}"\n')
    (done / "scripts" / "dev_env.py").write_text(
        "import os, sys\n"
        "if 'clean' in sys.argv:\n"
        "    for f in ('.env.worktree', '.fooddb-slot'):\n"
        "        try: os.unlink(f)\n"
        "        except OSError: pass\n")
    git(done, "add", "-A")
    git(done, "commit", "-qm", "stubs")
    git(done, "push", "-q", "origin", "done")
    # Merged for real: `-s ours` keeps main's content (its real scripts) while done's tip
    # becomes main's ancestor — the same verdict a squash merge leaves.
    git(main, "merge", "-q", "-s", "ours", "done", "-m", "merge done")
    git(main, "push", "-q", "origin", "main")
    (done / ".dev").mkdir()
    (done / ".env.worktree").write_text(
        "FOODDB_DB_NAME=fooddb_done\nFOODDB_TEST_DB_NAME=fooddb_done__test\n")
    (done / ".fooddb-slot").write_text("1\n")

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

    return root, marker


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
        root, marker = repo
        code, out = clean(root)
        assert code == 0
        assert f"KEEP  {root}/main" in out and "it is the main worktree" in out
        assert f"STALE {root}/done" in out
        assert f"STALE {root}/ghost" in out and "directory gone" in out
        assert f"KEEP  {root}/dirty" in out and "uncommitted change" in out
        assert f"KEEP  {root}/unmerged" in out and "unmerged" in out
        # A worktree nested under outer's ignored dir saves them both.
        assert f"KEEP  {root}/outer" in out and "holds another worktree" in out
        assert f"KEEP  {root}/outer/.cache/inner" in out
        # A fresh tree: tip IS main's, no commits — a spawn looks exactly like this.
        assert f"KEEP  {root}/fresh" in out and "no work of its own" in out
        assert f"KEEP  {root}/detached" in out and "unpushed" in out
        assert "KEEP  branch main" in out
        assert "DELETE branch merged-branch" in out
        assert "KEEP  branch unmerged-branch" in out
        # Its merge commit alone adds a file — cherry cannot see that work.
        assert "KEEP  branch mrgw" in out and "DELETE branch mrgw" not in out
        # The dumps dir: the oldest dump pair, the half download, the hand file and the
        # stale match dir go; the newest three days do not.
        assert re.search(r"RM +.*2026-01-01\.json  ", out)
        assert "half-written download" in out
        assert "hand download" in out
        assert "stale match work dir" in out
        for day in ("2026-01-02", "2026-01-03", "2026-01-04"):
            assert not re.search(rf"RM +.*{day}", out), day
        # A dry run prints the commands it would run.
        assert "→ git" in out and "worktree" in out
        assert "dry run" in out
        assert not marker.exists()
        for name in ("done", "dirty", "unmerged", "outer", "outer/.cache/inner",
                     "fresh", "detached"):
            assert (root / name).is_dir(), name
        assert (root / "done" / ".env.worktree").exists()
        # A second dry run sees the same world — nothing ran, nothing was spent.
        assert clean(root)[0] == 0

    def test_apply(self, fresh_repo):
        root, marker = fresh_repo
        code, out = clean(root, "--yes")
        assert code == 0, out
        assert not (root / "done").exists()
        entries = marker.read_text()
        assert "down" in entries and "db drop --yes" in entries
        assert "✓ done: remove the worktree" in out
        assert "✓ ghost" in out
        assert (root / "dirty" / "new").exists()
        assert (root / "unmerged").is_dir()
        # Its branch went with it; the unmerged one stays.
        heads = subprocess.run(["git", "-C", str(root / "main"), "branch", "--format=%(refname:short)"],
                               capture_output=True, text=True).stdout.split()
        assert {"done", "ghost", "merged-branch"}.isdisjoint(heads)
        assert {"unmerged", "unmerged-branch", "dirty", "main", "outer", "inner",
                "fresh"} <= set(heads)
        assert (root / "outer" / ".cache" / "inner").is_dir()
        assert (root / "fresh").is_dir() and (root / "detached").is_dir()
        # The dumps sweep: stale pieces gone, the newest three days kept.
        dumps = root / "main" / "dumps"
        for day in ("2026-01-02", "2026-01-03", "2026-01-04"):
            assert (dumps / f"fooddb-off-odbl-{day}.json").exists(), day
            assert (dumps / f"fooddb-off-odbl-{day}.ndjson.gz").exists(), day
        for gone in ("fooddb-off-odbl-2026-01-01.json",
                     "fooddb-off-odbl-2026-01-01.ndjson.gz",
                     "fooddb-off-odbl-2026-01-05.ndjson.gz.part",
                     "off-products-hand-download.json.gz",
                     "match-work/fooddb-match-dead99"):
            assert not (dumps / gone).exists(), gone

    def test_unknown_argument_is_a_usage_error(self, repo):
        root, _ = repo
        code, out = clean(root, "--bogus")
        assert code == 2 and "usage" in out

    def test_retire_hook_refuses_a_dirty_tree_and_forces_on_decision(self, repo):
        root, _ = repo
        dirty = root / "dirty"
        code, out = clean(root, "retire", str(dirty))
        assert code == 1 and "uncommitted" in out
        assert dirty.is_dir()
        code, out = clean(root, "retire", str(dirty), "--decide=keep")
        assert code == 0 and dirty.is_dir()
        code, out = clean(root, "retire", str(dirty), "--force")
        assert code == 0, out
        assert not dirty.exists()

    def test_retire_refuses_a_detached_head_with_unpushed_commits(self, fresh_repo):
        root, _ = fresh_repo
        code, out = clean(root, "retire", str(root / "detached"))
        assert code == 1 and "detached" in out
        assert (root / "detached").is_dir()
        # On a branch the ref keeps the commits; detached, nothing does.
        code, out = clean(root, "retire", str(root / "detached"), "--decide=delete")
        assert code == 0, out
        assert not (root / "detached").exists()

    def test_retire_refuses_an_env_naming_mains_database(self, fresh_repo):
        """The reviewer's repro: `.env.worktree` copied from main names `fooddb` — the
        tree's own `db.sh drop` would then drop the main database."""
        root, _ = fresh_repo
        unmerged = root / "unmerged"
        (unmerged / ".env.worktree").write_text("FOODDB_DB_NAME=fooddb\n")
        code, out = clean(root, "retire", str(unmerged))
        assert code == 1 and "fooddb" in out and "env" in out
        assert unmerged.is_dir()
        # ...and through the test-name door: the file names the names, not the derivation.
        (unmerged / ".env.worktree").write_text(
            "FOODDB_DB_NAME=fooddb_unmerged\nFOODDB_TEST_DB_NAME=fooddb\n")
        code, out = clean(root, "retire", str(unmerged))
        assert code == 1 and "test name" in out
        assert unmerged.is_dir()

    def test_retire_refuses_a_tree_holding_another_worktree(self, fresh_repo):
        root, _ = fresh_repo
        code, out = clean(root, "retire", str(root / "outer"))
        assert code == 1 and "holds another worktree" in out
        assert (root / "outer" / ".cache" / "inner").is_dir()

    def test_retire_stash_refuses_a_detached_head_with_unpushed_commits(self, fresh_repo):
        root, _ = fresh_repo
        code, out = clean(root, "retire", str(root / "detached"), "--decide=stash")
        assert code == 1 and "detached" in out
        assert (root / "detached").is_dir()

    def test_a_process_keeps_the_dumps_it_may_be_writing(self, fresh_repo):
        """Any process rooted in the tree — not only `fooddb serve|worker` — keeps its
        dumps: a `run match` or a curl download writes exactly there."""
        root, _ = fresh_repo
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


def in_pty(root, answer: bytes, on_prompt=None) -> tuple[int, str]:
    """`./dev clean` on a real terminal: it must show the plan, ask, and act on the answer.
    `on_prompt` runs between the question and the answer — the world can move in between."""
    import pty
    import select
    script = root / "main" / "scripts" / "dev_clean.py"
    env = {**os.environ, "FOODDB_CLEAN_NO_MACHINE": "1"}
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
        root, _ = fresh_repo
        code, out = in_pty(root, b"y\n")
        assert "apply all of it?" in out
        assert code == 0, out
        assert "✓ done: remove the worktree" in out
        assert not (root / "done").exists()

    def test_terminal_asks_and_no_removes_nothing(self, fresh_repo):
        root, marker = fresh_repo
        code, out = in_pty(root, b"n\n")
        assert code == 0 and "nothing removed" in out
        assert (root / "done").is_dir()
        assert not marker.exists()

    def test_the_verdict_is_rechecked_after_the_prompt(self, fresh_repo):
        """The answer applies a plan of seconds ago — a tree that gained work while the
        prompt waited is skipped, not removed."""
        root, _ = fresh_repo
        code, out = in_pty(
            root, b"y\n",
            on_prompt=lambda: (root / "done" / "late.txt").write_text("started\n"))
        assert "skipped" in out and "uncommitted" in out
        assert (root / "done" / "late.txt").exists()

    def test_a_writer_started_during_the_prompt_keeps_its_dumps(self, fresh_repo):
        root, _ = fresh_repo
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
        root, _ = fresh_repo

        def add_wt():
            subprocess.run(
                ["git", "-C", str(root / "main"), "worktree", "add", "-q",
                 str(root / "wt2"), "merged-branch"], check=True, capture_output=True)

        code, out = in_pty(root, b"y\n", on_prompt=add_wt)
        assert code == 0, out
        # The second plan sees wt2 holding merged-branch: KEEP, no delete was ever listed.
        assert (root / "wt2").is_dir()
        r = subprocess.run(["git", "-C", str(root / "main"), "rev-parse", "--verify",
                            "refs/heads/merged-branch"], capture_output=True)
        assert r.returncode == 0
