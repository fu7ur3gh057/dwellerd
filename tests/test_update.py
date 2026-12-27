"""deploy/update.sh against real git repositories.

Only the edges are faked: systemctl, being root, and install.sh, which has
its own end-to-end test on a real systemd (tests/e2e).
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

STUBS = {
    "id": 'echo 0',
    "sudo": 'while [ "$1" != env ]; do shift; done; exec "$@"',
    "journalctl": 'echo "journal: Traceback"',
    "systemctl": '''
case "$*" in
  *ActiveState*) cat "$FAKE/state" ;;
  *MainPID*) cat "$FAKE/pid" ;;
  *User*) cat "$FAKE/user" ;;
  *is-active*) [ "$(cat "$FAKE/state")" = active ] ;;
esac''',
    # While it "sleeps", a crash-looping service gets a new pid.
    "sleep": '[ ! -f "$FAKE/crashloop" ] || echo 999 > "$FAKE/pid"',
}

INSTALL = '''
[ -f "$DWELLERD_UPDATE_FLAG" ] || echo "no flag" >> "$FAKE/installs"
echo "$(cat "$(dirname "$0")/../version") $*" >> "$FAKE/installs"
rm -f "$FAKE/crashloop"
echo active > "$FAKE/state"; echo 100 > "$FAKE/pid"
'''


class Host:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        self.dev = tmp / "dev"
        self.dir = tmp / "host"
        self.fake = tmp / "fake"
        self.state = tmp / "state"
        self.config = tmp / "config.yaml"
        self.config.write_text("hostname: box\n")
        self.fake.mkdir()
        bin_ = tmp / "bin"
        bin_.mkdir()
        stubs = dict(STUBS)
        if not shutil.which("flock"):
            stubs["flock"] = "exit 0"
        for name, body in stubs.items():
            (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
            (bin_ / name).chmod(0o755)
        for name, value in {"state": "active", "pid": "100", "user": "dwellerd"}.items():
            (self.fake / name).write_text(value)
        self.env = {
            **os.environ, "PATH": f"{bin_}:{os.environ['PATH']}",
            "FAKE": str(self.fake), "DWELLERD_CONFIG": str(self.config),
            "DWELLERD_UPDATE_STATE": str(self.state),
            "DWELLERD_UPDATE_FLAG": str(tmp / "flag"), "DWELLERD_HEALTH_SECONDS": "0",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{who}_{what}": "t@example.com"
               for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")},
        }
        self.env.pop("PYTHONPATH", None)

        self.git(tmp, "init", "-q", "--bare", str(self.origin))
        self.git(tmp, "init", "-q", "-b", "stable", str(self.dev))
        self.git(self.dev, "remote", "add", "origin", str(self.origin))
        shutil.copytree(ROOT / "dwellerd", self.dev / "dwellerd",
                        ignore=shutil.ignore_patterns("__pycache__"))
        (self.dev / "deploy").mkdir()
        shutil.copy(ROOT / "deploy/update.sh", self.dev / "deploy")
        self.first = self.push("v1", {"deploy/install.sh": INSTALL, "requirements.txt": ""})
        self.git(tmp, "clone", "-q", "-b", "stable", str(self.origin), str(self.dir))
        python = self.dir / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)

    def git(self, cwd, *args) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def push(self, version, files=None, *flags) -> str:
        for name, text in {"version": version, **(files or {})}.items():
            (self.dev / name).write_text(text)
        self.git(self.dev, "add", "-A")
        self.git(self.dev, "commit", "-q", "-m", f"release {version}")
        self.git(self.dev, "push", "-q", *flags, "origin", "stable")
        return self.git(self.dev, "rev-parse", "HEAD")

    def update(self, *args):
        done = subprocess.run(
            ["bash", str(self.dir / "deploy/update.sh"), "--branch=stable", *args],
            env=self.env, capture_output=True, text=True, timeout=120,
        )
        assert not (self.tmp / "flag").exists()     # never outlives the update
        return done.returncode, done.stdout + done.stderr

    @property
    def head(self):
        return self.git(self.dir, "rev-parse", "HEAD")

    @property
    def installs(self):
        path = self.fake / "installs"
        return [line.strip() for line in path.read_text().splitlines()] if path.exists() else []

    def marker(self, name):
        path = self.state / name
        return path.read_text().strip() if path.exists() else None


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_nothing_new_does_nothing(host):
    code, out = host.update()
    assert code == 0 and "up to date" in out
    assert host.installs == []


def test_a_new_commit_is_installed_and_reported_once(host):
    new = host.push("v2")
    code, out = host.update()
    assert code == 0, out
    assert host.head == new and host.installs == ["v2"]
    assert f"updated: {host.first[:7]} → {new[:7]}" in out and "release v2" in out
    assert host.git(host.dir, "branch", "--show-current") == "stable"
    assert host.marker("pending") is None

    code, out = host.update()
    assert code == 0 and "up to date" in out and host.installs == ["v2"]


def test_other_branches_are_ignored(host):
    host.git(host.dev, "checkout", "-q", "-b", "main")
    host.git(host.dev, "commit", "-q", "--allow-empty", "-m", "wip")
    host.git(host.dev, "push", "-q", "origin", "main")
    assert host.update()[0] == 0
    assert host.head == host.first and host.installs == []


def test_a_root_install_stays_a_root_install(host):
    (host.fake / "user").write_text("root")
    host.push("v2")
    assert host.update()[0] == 0
    assert host.installs == ["v2 --as-root"]


@pytest.mark.parametrize("broken", [
    INSTALL + "exit 1\n",                       # does not start
    INSTALL + 'touch "$FAKE/crashloop"\n',      # starts, then keeps dying
    INSTALL + 'echo 0 > "$FAKE/pid"\n',         # no process at all
], ids=["install-fails", "crash-loop", "no-process"])
def test_a_broken_version_is_rolled_back_and_not_retried(host, broken):
    bad = host.push("v2", {"deploy/install.sh": broken})
    code, out = host.update()
    assert code == 1
    assert host.head == host.first and host.installs == ["v2", "v1"]
    assert "update_failed" in out and host.marker("failed") == bad
    assert host.marker("pending") is None

    code, out = host.update()
    assert code == 0 and "failed before" in out and host.installs == ["v2", "v1"]

    fixed = host.push("v3", {"deploy/install.sh": INSTALL})
    assert host.update()[0] == 0
    assert host.head == fixed and host.marker("failed") is None


def test_retry_gives_a_failed_commit_another_chance(host):
    host.push("v2", {"deploy/install.sh": INSTALL + '[ -f "$FAKE/fixed" ] || exit 1\n'})
    assert host.update()[0] == 1
    (host.fake / "fixed").touch()
    assert host.update()[0] == 0 and host.head == host.first
    code, out = host.update("--retry")
    assert code == 0 and host.installs[-1] == "v2", out


def test_a_failed_rollback_is_reported_once_and_tried_again(host):
    flaky = INSTALL + '[ ! -f "$FAKE/down" ] || exit 1\n'
    good = host.push("v2", {"deploy/install.sh": flaky})
    assert host.update()[0] == 0
    (host.fake / "down").touch()
    host.push("v3")
    code, out = host.update()
    assert code == 1 and "update_rollback_failed" in out
    code, out = host.update()
    assert code == 1 and "update_rollback_failed" not in out

    (host.fake / "down").unlink()
    code, out = host.update()
    assert "update_failed" in out
    assert host.head == good and host.installs[-1] == "v2"
    assert host.marker("pending") is None


@pytest.mark.parametrize("files, reason", [
    ({"dwellerd/daemon.py": "import nope_missing\n"}, "does not import"),
    ({"requirements.txt": "./no-such-package\n"}, "dependencies do not install"),
    ({"dwellerd/validate.py": (ROOT / "dwellerd/validate.py").read_text()
      + "\ndef validate(raw):\n    return [Problem('error', 'x', 'new rule')]\n"},
     "rejects this host's config"),
], ids=["import", "requirements", "config"])
def test_problems_found_on_the_copy_never_touch_the_install(host, files, reason):
    host.push("v2", files)
    code, out = host.update()
    assert code == 1 and reason in out and "update_blocked" in out
    assert host.head == host.first and host.installs == []
    assert list(host.state.glob("stage.*")) == []

    code, out = host.update()
    assert code == 1 and "update_blocked" not in out      # said once


def test_a_config_that_was_already_invalid_does_not_block_updates(host):
    host.config.write_text("checks:\n  cpu: {warn: 95, crit: 90}\n")
    host.push("v2")
    code, out = host.update()
    assert code == 0 and "had them before" in out and host.installs == ["v2"]


def test_a_version_without_the_updater_is_refused(host):
    (host.dev / "deploy/update.sh").unlink()
    host.push("v2")
    code, out = host.update()
    assert code == 1 and "no auto-update support" in out and host.installs == []


def test_local_changes_are_never_overwritten(host):
    (host.dir / "version").write_text("my hack")
    host.push("v2")
    code, out = host.update()
    assert code == 1 and "local changes" in out
    assert (host.dir / "version").read_text() == "my hack" and host.installs == []


def test_unpushed_commits_are_never_dropped(host):
    host.git(host.dir, "commit", "-q", "--allow-empty", "-m", "local")
    mine = host.head
    host.push("v2")
    code, out = host.update()
    assert code == 1 and "unpushed" in out and host.head == mine


def test_untracked_files_survive(host):
    (host.dir / "notes.txt").write_text("keep")
    host.push("v2")
    assert host.update()[0] == 0
    assert (host.dir / "notes.txt").read_text() == "keep"


def test_an_untracked_file_in_the_way_blocks_instead_of_being_lost(host):
    (host.dir / "notes.txt").write_text("keep")
    host.push("v2", {"notes.txt": "theirs"})
    code, out = host.update()
    assert code == 1 and "checkout failed" in out
    assert host.head == host.first and host.marker("pending") is None
    assert (host.dir / "notes.txt").read_text() == "keep"


def test_a_branch_moved_back_by_force_is_followed(host):
    host.push("v2")
    assert host.update()[0] == 0
    host.git(host.dev, "reset", "-q", "--hard", host.first)
    host.git(host.dev, "push", "-q", "-f", "origin", "stable")
    code, out = host.update()
    assert code == 0, out
    assert host.head == host.first and host.installs == ["v2", "v1"]


def test_an_interrupted_update_is_finished(host):
    new = host.push("v2")
    host.git(host.dir, "fetch", "-q")
    host.git(host.dir, "reset", "-q", "--hard", "origin/stable")
    host.state.mkdir()
    (host.state / "pending").write_text(host.first)
    code, out = host.update()
    assert code == 0 and "interrupted" in out
    assert host.head == new and host.installs == ["v2"]
    assert host.marker("pending") is None


def test_a_stopped_service_is_not_started(host):
    (host.fake / "state").write_text("inactive")
    host.push("v2")
    code, out = host.update()
    assert code == 0 and "stopped" in out and host.installs == []


def test_a_crashed_service_can_be_fixed_by_an_update(host):
    (host.fake / "state").write_text("failed")
    host.push("v2")
    assert host.update()[0] == 0 and host.installs == ["v2"]


def test_an_unreachable_remote_changes_nothing(host):
    host.origin.rename(host.tmp / "gone")
    code, out = host.update()
    assert code == 1 and "cannot fetch" in out
    assert host.installs == [] and host.marker("failed") is None


@pytest.mark.parametrize("arg", ["--branch=", "--branch=-x", "--branch=a b", "--branch=a;id", "--x"])
def test_bad_arguments_are_refused(host, arg):
    code, _ = host.update(arg)
    assert code == 2 and host.installs == []


@pytest.mark.skipif(not shutil.which("flock"), reason="needs flock (Linux)")
def test_two_updates_do_not_overlap(host):
    host.push("v2")
    host.state.mkdir()
    with subprocess.Popen(["flock", str(host.state / "lock"), "cat"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as holder:
        holder.stdin.write(b"x\n")
        holder.stdin.flush()
        holder.stdout.read(1)      # the lock is held once cat echoes
        code, out = host.update()
        holder.stdin.close()
    assert code == 0 and "another update" in out and host.installs == []
