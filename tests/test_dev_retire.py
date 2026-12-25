"""`.agent-fleet/retire.sh` → `./dev retire` on a real repository, with the real scripts.

The worktree's own `./dev` is a stub that logs its calls, so "nothing was stopped, nothing was
dropped" is a fact about that log. `scripts/db.sh` is proven apart, with a stub `docker`.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
OWN = "FOODDB_DB_NAME=fooddb_t\nFOODDB_TEST_DB_NAME=fooddb_t__test\n"


def git(cwd, *args, **env):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                       capture_output=True, text=True, env={**os.environ, **env})
    assert r.returncode == 0, f"git {args}: {r.stderr}"
    return r.stdout


class Lab:
    def __init__(self, root: Path):
        self.root, self.main, self.tree, self.log = root, root / "main", root / "tree", root / "calls.log"
        self.main.mkdir()
        git(self.main, "init", "-q", "-b", "main")
        for d in ("scripts", ".agent-fleet"):
            shutil.copytree(REPO / d, self.main / d, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(REPO / "dev", self.main / "dev")
        (self.main / ".gitignore").write_text(".dev/\n.env.worktree\n__pycache__/\n.cache/\n")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-qm", "a")
        git(self.main, "worktree", "add", "-q", "-b", "t", str(self.tree))
        self.stub()
        self.commit("stub")
        self.env_file(OWN)

    def stub(self, on_down: str = ""):
        (self.tree / "dev").write_text(f'#!/bin/sh\necho "$*" >> "{self.log}"\n[ "$1" != down ] || {{ :; {on_down}\n}}\n')

    def commit(self, name):
        git(self.tree, "add", "-A")
        git(self.tree, "commit", "-q", "--allow-empty", "-m", name)

    def env_file(self, text):
        (self.tree / ".env.worktree").write_text(text)

    def retire(self, *args, tree=None, **env):
        r = subprocess.run([self.main / ".agent-fleet" / "retire.sh", str(tree or self.tree), *args],
                           cwd=self.root, capture_output=True, text=True, env={**os.environ, **env})
        return r.returncode, r.stdout + r.stderr

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def refused(self, why, *args, **env):
        """A refusal says why and changes nothing."""
        code, out = self.retire(*args, **env)
        assert code != 0 and why in out, out
        assert self.calls() == []
        assert self.tree.is_dir()


@pytest.fixture()
def lab(tmp_path):
    return Lab(tmp_path.resolve())


@pytest.fixture()
def sitting(lab):
    """Start a process in the tree; every one is stopped at the end."""
    procs = []

    def start(cmd):
        # Its first line says that it, and any child it has, is up.
        p = subprocess.Popen(["bash", "-c", cmd], cwd=lab.tree, stdout=subprocess.PIPE, text=True,
                             start_new_session=True)
        assert p.stdout.readline() == "up\n"
        procs.append(p)
        return p

    yield start
    for p in procs:
        try:
            os.killpg(p.pid, 9)
        except ProcessLookupError:
            pass
        p.wait()


def test_a_finished_tree_goes_whole_and_its_branch_stays(lab):
    code, out = lab.retire()
    assert code == 0, out
    assert lab.calls() == ["down", "db drop --yes"]
    assert not lab.tree.exists()
    assert str(lab.tree) not in git(lab.main, "worktree", "list", "--porcelain")
    assert git(lab.main, "branch", "--list", "t").strip() == "t"


def test_a_tree_that_was_never_up_has_no_database_to_drop(lab):
    (lab.tree / ".env.worktree").unlink()
    code, out = lab.retire()
    assert code == 0, out
    assert lab.calls() == ["down"] and not lab.tree.exists()


def test_a_tree_already_gone_is_done(lab):
    code, out = lab.retire(tree=lab.root / "nowhere")
    assert code == 0 and "already gone" in out


def test_a_relative_path_is_a_usage_error_not_already_gone(lab):
    code, out = lab.retire(tree="tree")
    assert code == 2 and "usage" in out and lab.tree.is_dir()


def test_only_a_linked_worktree_of_this_repository(lab):
    code, out = lab.retire(tree=lab.main)
    assert code != 0 and "main worktree" in out
    other = lab.root / "other"
    other.mkdir()
    code, out = lab.retire(tree=other)
    assert code != 0 and "not a worktree of this repository" in out and other.is_dir()


class TestWork:
    def test_uncommitted_changes_refuse_until_they_are_accepted(self, lab):
        (lab.tree / "new").write_text("unsaved\n")
        lab.refused("uncommitted change")
        code, out = lab.retire("--decide=delete")
        assert code == 0, out
        assert not lab.tree.exists()

    def test_a_status_git_cannot_read_refuses(self, lab):
        index = Path(git(lab.tree, "rev-parse", "--absolute-git-dir").strip()) / "index"
        index.write_text("garbage")
        lab.refused("git status could not be read")
        lab.refused("git status could not be read", "--decide=delete")

    def test_a_paused_rebase_refuses_though_status_is_clean(self, lab):
        lab.commit("b")
        git(lab.tree, "rebase", "-i", "--keep-empty", "HEAD~1", GIT_SEQUENCE_EDITOR="sed -i '1i break'")
        assert git(lab.tree, "status", "--porcelain") == ""
        lab.refused("a rebase is in progress")
        lab.refused("a rebase is in progress", "--decide=delete")

    def test_a_worktree_nested_in_an_ignored_folder_refuses(self, lab):
        inner = lab.tree / ".cache" / "inner"
        git(lab.main, "worktree", "add", "-q", "-b", "inner", str(inner))
        (inner / "new").write_text("unsaved\n")
        lab.refused("holds another worktree")
        lab.refused("holds another worktree", "--decide=delete")
        assert (inner / "new").exists()

    def test_commits_on_no_branch_refuse(self, lab):
        git(lab.tree, "checkout", "-q", "--detach")
        lab.commit("only here")
        lab.refused("on no branch")

    def test_a_locked_tree_refuses(self, lab):
        git(lab.main, "worktree", "lock", str(lab.tree))
        lab.refused("locked")


@pytest.mark.parametrize("text, why", [
    ('FOODDB_DB_NAME="fooddb"\nFOODDB_TEST_DB_NAME="fooddb__test"\n', "main checkout's"),
    (OWN + "export FOODDB_DB_NAME=fooddb\n", "main checkout's"),
    ("FOODDB_DB_NAME=fooddb_t\nFOODDB_TEST_DB_NAME=fooddb__test\n", "main checkout's"),
    ("FOODDB_DB_NAME='a b'\nFOODDB_TEST_DB_NAME=x\n", "not a safe database name"),
    ("FOODDB_DB_NAME=fooddb_t\n", "not a safe database name"),
    (OWN + "exit 3\n", "could not be read"),
    ("FOODDB_DB_NAME=fooddb_u\nFOODDB_TEST_DB_NAME=fooddb_u__test\n", "already belongs to"),
])
def test_a_database_that_is_not_the_trees_own_refuses(lab, text, why):
    other = lab.root / "other"
    git(lab.main, "worktree", "add", "-q", "-b", "u", str(other))
    (other / ".env.worktree").write_text('FOODDB_DB_NAME="fooddb_u"\nFOODDB_TEST_DB_NAME=fooddb_u__test\n')
    lab.env_file(text)
    # What the caller has exported must not stand in for what the file does not say.
    lab.refused(why, FOODDB_TEST_DB_NAME="fooddb_t__test")


# How another tree's file can name fooddb_u so that its own db.sh really uses it.
SPELLINGS = ["FOODDB_DB_NAME=fooddb_u", 'FOODDB_DB_NAME="fooddb_u"', "export FOODDB_DB_NAME=fooddb_u",
             "FOODDB_DB_NAME=fooddb_u ", "FOODDB_DB_NAME=fooddb_u # mine", "exit 3"]


@pytest.mark.parametrize("line", SPELLINGS)
def test_another_trees_claim_counts_however_its_file_spells_it(lab, line):
    """The last one cannot be read at all: nobody knows what that tree owns."""
    other = lab.root / "other"
    git(lab.main, "worktree", "add", "-q", "-b", "u", str(other))
    (other / ".env.worktree").write_text(f"{line}\nFOODDB_TEST_DB_NAME=fooddb_u__test\n")
    lab.env_file("FOODDB_DB_NAME=fooddb_u\nFOODDB_TEST_DB_NAME=fooddb_t__test\n")
    lab.refused(str(other))


def test_a_branch_name_is_never_shell_code(lab):
    """The file `setup` writes is sourced by its own tree and by every other one."""
    branch = "fix-(x)$(touch${IFS}ran)'q"
    odd = lab.root / "odd"
    git(lab.main, "worktree", "add", "-q", "-b", branch, str(odd))

    def env(tree, cmd):
        r = subprocess.run([sys.executable, "scripts/dev_env.py", cmd], cwd=tree, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout + r.stderr

    env(odd, "setup")
    first = (odd / ".env.worktree").read_text()
    env(odd, "setup")  # a second run reads its own file back
    assert (odd / ".env.worktree").read_text() == first
    assert env(odd, "branch-check") == "" and branch in env(odd, "ls")
    r = subprocess.run(["sh", "-euc", '. ./.env.worktree; printf %s "$FOODDB_BRANCH"'], cwd=odd, capture_output=True, text=True)
    assert r.stdout == branch, r.stderr
    code, out = lab.retire()  # and the odd neighbour is in nobody's way
    assert code == 0, out
    assert not list(lab.root.rglob("ran"))


def without(lab, tool):
    """A PATH with every tool these scripts use but one."""
    bin = lab.root / f"no-{tool}"
    bin.mkdir()
    for name in ("sh", "bash", "git", "uv", "ps", "lsof", "dirname", "awk", "sed", "cat", "du", "docker", "env"):
        if name != tool and (real := shutil.which(name)):
            (bin / name).symlink_to(real)
    return str(bin)


class TestProcesses:
    SERVICE = 'exec -a "fooddb worker" bash -c "sleep 300 & echo up; wait"'

    def pidfile(self, lab, name, pid):
        (lab.tree / ".dev").mkdir(exist_ok=True)
        (lab.tree / ".dev" / f"{name}.pid").write_text(f"{pid}\n")

    def test_somebody_in_the_tree_refuses(self, lab, sitting):
        p = sitting("echo up; sleep 300; true")
        lab.refused("not its services")
        # A pidfile is no proof on its own: the pid must run that service.
        self.pidfile(lab, "worker", p.pid)
        lab.refused("not its services")

    def test_a_service_without_its_pidfile_is_somebody(self, lab, sitting):
        p = sitting(self.SERVICE)
        lab.refused("not its services")
        self.pidfile(lab, "api", p.pid)  # `./dev down` would not stop it as the api
        lab.refused("not its services")

    def test_its_own_service_and_the_children_do_not(self, lab, sitting):
        p = sitting(self.SERVICE)
        self.pidfile(lab, "worker", p.pid)
        lab.stub(on_down=f"kill -9 -{p.pid}; sleep 1")
        lab.commit("down stops it")
        code, out = lab.retire()
        assert code == 0, out
        assert lab.calls() == ["down", "db drop --yes"] and not lab.tree.exists()

    def test_a_service_that_outlives_down_keeps_the_databases(self, lab, sitting):
        p = sitting(self.SERVICE)
        self.pidfile(lab, "worker", p.pid)
        code, out = lab.retire()
        assert code != 0 and "its services are stopped, nothing else changed" in out
        assert lab.calls() == ["down"] and lab.tree.is_dir()

    def test_no_answer_from_lsof_refuses(self, lab):
        lsof = lab.root / "bin" / "lsof"
        lsof.parent.mkdir()
        lsof.write_text("#!/bin/sh\nexit 1\n")
        lsof.chmod(0o755)
        lab.refused("lsof", PATH=f"{lsof.parent}:{os.environ['PATH']}")


def test_no_lsof_or_ps_at_all_refuses_with_a_reason(lab, sitting):
    lab.refused("lsof listed no working directories", PATH=without(lab, "lsof"))
    # Without ps nothing proves that the process is the tree's own service.
    p = sitting(TestProcesses.SERVICE)
    TestProcesses().pidfile(lab, "worker", p.pid)
    lab.refused("not its services", PATH=without(lab, "ps"))


def test_work_that_appears_while_the_services_stop_keeps_the_databases(lab):
    lab.stub(on_down="echo late > new")
    lab.commit("a late writer")
    code, out = lab.retire()
    assert code != 0 and "uncommitted change" in out
    assert lab.calls() == ["down"] and (lab.tree / "new").exists()


class TestDbSh:
    def db(self, lab, where, *args):
        docker = lab.root / "bin" / "docker"
        docker.parent.mkdir(exist_ok=True)
        docker.write_text(f'#!/bin/sh\necho "$*" >> "{lab.root}/docker.log"\n')
        docker.chmod(0o755)
        r = subprocess.run(["sh", "scripts/db.sh", *args], cwd=where, capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}"})
        log = lab.root / "docker.log"
        return r.returncode, r.stdout + r.stderr, log.read_text() if log.exists() else ""

    @pytest.mark.parametrize("cmd", ["drop", "reset"])
    @pytest.mark.parametrize("name", ['"fooddb"', "fooddb", "fooddb_u", "'a b'"])
    def test_another_checkouts_database_is_refused_before_docker_is_asked(self, lab, cmd, name):
        other = lab.root / "other"
        git(lab.main, "worktree", "add", "-q", "-b", "u", str(other))
        (other / ".env.worktree").write_text("FOODDB_DB_NAME=fooddb_u\nFOODDB_TEST_DB_NAME=fooddb_u__test\n")
        lab.env_file(OWN.replace("fooddb_t\n", f"{name}\n") + "FOODDB__BACKEND__DATABASE_URL=x\nFOODDB_TEST_DATABASE_URL=x\n")
        code, out, docker = self.db(lab, lab.tree, cmd, "--yes")
        assert code != 0 and "nothing was dropped" in out, out
        assert docker == ""

    def test_a_tree_drops_its_own_two(self, lab):
        # The same port as another tree's is no reason to keep a database.
        (lab.main / ".env.worktree").write_text("FOODDB__BACKEND__API_PORT=9640\n")
        lab.env_file(OWN + "FOODDB__BACKEND__API_PORT=9640\nFOODDB__BACKEND__DATABASE_URL=x\nFOODDB_TEST_DATABASE_URL=x\n")
        code, out, docker = self.db(lab, lab.tree, "drop", "--yes")
        assert code == 0, out
        assert [l.split('"')[1] for l in docker.splitlines() if "drop database" in l] == ["fooddb_t", "fooddb_t__test"]

    def test_the_main_checkout_still_resets_its_own(self, lab):
        (lab.main / ".env.worktree").write_text(
            "FOODDB_DB_NAME=fooddb\nFOODDB_TEST_DB_NAME=fooddb__test\nFOODDB__BACKEND__DATABASE_URL=x\nFOODDB_TEST_DATABASE_URL=x\n")
        _, out, docker = self.db(lab, lab.main, "reset", "--yes")
        assert 'drop database if exists "fooddb" with (force)' in docker, out


@pytest.fixture()
def with_origin(lab):
    """`./dev clean` fetches first."""
    """The dry run's words are left.sh's input: this fails when either side is reworded alone."""
    origin = lab.root / "origin.git"
    git(lab.root, "clone", "-q", "--bare", str(lab.main), str(origin))
    git(lab.main, "remote", "add", "origin", str(origin))
    git(lab.main, "fetch", "-q", "origin")
    return lab


def left(lab, **env):
    r = subprocess.run([lab.main / ".agent-fleet" / "left.sh"], capture_output=True, text=True,
                       env={**os.environ, "FOODDB_CLEAN_PG_CONTAINER": "fooddb-no-such-container", **env})
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_left_says_when_it_could_not_look(with_origin):
    """The dry run's words are left.sh's input: this fails when either side is reworded alone."""
    lab = with_origin
    git(lab.main, "worktree", "add", "-q", "-b", "ghost", str(lab.root / "ghost"))
    shutil.rmtree(lab.root / "ghost")
    out = left(lab)
    assert "- could not look for left databases: the shared Postgres is not running" in out
    assert f"- {lab.root}/ghost  directory gone" in out
    assert str(lab.tree) not in out  # it exists: not left behind


def test_left_says_when_there_is_no_lsof(with_origin):
    out = left(with_origin, PATH=without(with_origin, "lsof"))
    assert "- could not look for left processes: leftover processes  lsof did not answer" in out
