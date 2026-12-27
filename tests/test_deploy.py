import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent


def test_start_limit_directives_are_in_unit_section():
    text = (ROOT / "deploy/dwellerd.service").read_text()
    unit, service = text.split("[Service]", 1)

    assert "StartLimitIntervalSec=60" in unit
    assert "StartLimitBurst=5" in unit
    assert "StartLimitIntervalSec" not in service
    assert "StartLimitBurst" not in service


def test_supplementary_groups_remain_whitespace_separated():
    text = (ROOT / "deploy/install.sh").read_text()

    assert 'SUPP_GROUPS="$SUPP"' in text
    assert 'SUPP_GROUPS="${SUPP// /,}"' not in text


def test_unit_can_be_reloaded_with_sighup():
    # `systemctl reload` must send SIGHUP to the daemon, not just fail with
    # "job type reload is not applicable".
    text = (ROOT / "deploy/dwellerd.service").read_text()
    service = text.split("[Service]", 1)[1]
    assert "ExecReload=/bin/kill -HUP $MAINPID" in service


# ── auto-update units and the SSH setup ──────────────────────────────────


def test_update_units_keep_checking_after_a_failure():
    service = (ROOT / "deploy/dwellerd-update.service").read_text()
    timer = (ROOT / "deploy/dwellerd-update.timer").read_text()
    # OnUnitInactiveSec counts from the end of a run, failed or not.
    assert "OnUnitInactiveSec=" in timer and "OnActiveSec=" in timer
    assert "WantedBy=timers.target" in timer
    assert "--branch=__BRANCH__" in service and "Type=oneshot" in service


@pytest.mark.parametrize("script", ["update.sh", "bootstrap.sh"])
def test_scripts_that_replace_themselves_are_read_whole_first(script):
    assert (ROOT / "deploy" / script).read_text().rstrip().endswith('main "$@"; exit')


@pytest.fixture
def remote(tmp_path):
    """Run deploy/remote.sh with an `ssh` that records its arguments."""
    ssh = tmp_path / "ssh"
    ssh.write_text(
        '#!/bin/bash\nprintf "%s\\n" "$*" >> "$LOG"\n'
        'case "$*" in *mktemp*) cat > "$LOG.sent"; echo motd; echo "${ANSWER-/tmp/x}" ;;\n'
        '  *"bash /tmp/x"*) exit "${RC:-0}" ;; esac\n')
    ssh.chmod(0o755)
    log = tmp_path / "log"

    def run(*args, **env):
        done = subprocess.run(
            ["bash", str(ROOT / "deploy/remote.sh"), *args], stdin=subprocess.DEVNULL,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "LOG": str(log), **env},
            capture_output=True, text=True)
        return done.returncode, done.stderr, log.read_text() if log.exists() else ""
    run.sent = tmp_path / "log.sent"
    return run


def test_remote_sends_the_bootstrap_and_passes_options(remote):
    code, err, log = remote("root@box", "-p", "2222", "--", "--branch=main", "--dir=/a b")
    assert code == 0, err
    assert remote.sent.read_text() == (ROOT / "deploy/bootstrap.sh").read_text()
    assert "-p 2222" in log and "root@box" in log
    assert r"bash /tmp/x --branch=main --dir=/a\ b" in log
    assert "-O exit" in log                      # the shared connection is closed


def test_remote_returns_the_hosts_exit_code(remote):
    assert remote("root@box", RC="7")[0] == 7


@pytest.mark.parametrize("args", [
    ("root@box", "-p", "22x"), ("root@box", "-i", "/no/such/key"), ("a b",), ("--what",), (),
])
def test_remote_refuses_bad_input_before_connecting(remote, args):
    code, _, log = remote(*args)
    assert code != 0 and log == ""


def test_remote_stops_on_an_unexpected_answer(remote):
    code, err, log = remote("root@box", ANSWER="restricted shell")
    assert code != 0 and "unexpected answer" in err and "sudo bash" not in log
