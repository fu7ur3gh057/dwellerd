"""deploy/tokens.py end to end: `ssh` runs the command on this machine, and
"the host" is a temporary config with a fake Telegram and systemctl."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("tokens", ROOT / "deploy/tokens.py")
tokens = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tokens)

OLD = "1111111:" + "O" * 35
NEW = "2222222:" + "N" * 35
OTHER = "3333333:" + "X" * 35
LINK = "https://t.me/c/1234567890/12"
CONFIG = f'''# mine
hostname: box
telegram:
  bot_token: "{OLD}"   # old
  chat_id: "42"
  lang: ru
checks: {{}}
'''
FAKE_TELEGRAM = '''
import json, os, httpx
class Client:
    def __init__(self, **kw): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def post(self, url, json=None, **kw):
        token, method = url.split("/bot")[1].split("/")
        log(token, method, json)
        if token in os.environ.get("DEAD", ""):
            return httpx.Response(401, json={"description": "Unauthorized"})
        if method == "sendMessage" and os.environ.get("REFUSE"):
            return httpx.Response(400, json={"description": "chat not found"})
        result = {"getMe": {"id": 5, "username": "new_bot"}, "getChat": {"id": json.get("chat_id")},
                  "getChatMember": {"status": os.environ.get("MEMBER", "administrator")}}
        return httpx.Response(200, json={"ok": True, "result": result.get(method, {})})
def log(*what):
    with open(os.environ["LOG"] + ".tg", "a") as f: f.write(json.dumps(what) + "\\n")
httpx.AsyncClient = Client
'''


@pytest.fixture
def box(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "log"
    for name, body in {
        "ssh": 'printf "%s\\n" "$*" >> "$LOG"\ncase "$*" in *"-O exit"*|"-G "*) exit 0 ;; '
               '*deadhost*) exit 255 ;; esac\nfor last; do :; done\nexec sh -c "$last"',
        "sudo": 'exec "$@"',
        "systemctl": 'echo "systemctl $*" >> "$LOG"\n[ "$1" != "${BROKEN-}" ]',
    }.items():
        (bin_ / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_ / name).chmod(0o755)
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(FAKE_TELEGRAM)
    command = tmp_path / "dwellerd"
    command.write_text(f'#!/bin/sh\nexport PYTHONPATH="{site}:{ROOT}" X=1\n'
                       f'exec "{sys.executable}" -m dwellerd "$@"\n')
    conf = tmp_path / "config.yaml"
    conf.write_text(CONFIG)
    conf.chmod(0o640)
    (tmp_path / "tmp").mkdir()
    for key, value in {"PATH": f"{bin_}:{os.environ['PATH']}", "LOG": str(log),
                       "DWELLERD_CONFIG": str(conf), "TMPDIR": str(tmp_path / "tmp")}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(tokens, "COMMAND", str(command))

    class Box:
        config, hosts = conf, tmp_path / "tokens.txt"
        telegram = property(lambda self: yaml.safe_load(conf.read_text())["telegram"])

        def run(self, *lines):
            self.hosts.write_text("\n".join(lines) + "\n")
            return tokens.main([str(self.hosts)])

        def ssh(self):
            return log.read_text() if log.exists() else ""

        def messages(self):
            f = Path(f"{log}.tg")
            calls = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
            return [(t, p["chat_id"], p.get("message_thread_id")) for t, m, p in calls if m == "sendMessage"]
    return Box()


def test_a_token_and_a_topic(box, capfd):
    assert box.run("# comment", "", f"root@box  {NEW}\t{LINK}") == 0
    assert box.telegram == {"bot_token": NEW, "chat_id": "-1001234567890", "topic": 12, "lang": "ru"}
    assert box.messages() == [(NEW, "-1001234567890", 12)]
    assert "# mine" in box.config.read_text() and box.config.stat().st_mode & 0o777 == 0o640
    assert "systemctl reload dwellerd" in box.ssh()
    out = "".join(capfd.readouterr())
    assert "@new_bot: saved, topic 12" in out and "done: 1 of 1" in out


def test_a_token_never_shows_up_on_a_command_line_or_stays_behind(box, capfd):
    box.run(f"root@box {NEW} {LINK}")
    assert NEW not in box.ssh() and NEW not in "".join(capfd.readouterr())
    assert list(Path(os.environ["TMPDIR"]).iterdir()) == []
    assert box.hosts.stat().st_mode & 0o777 == 0o600


def test_without_a_link_the_chat_stays(box):
    assert box.run(f"root@box {NEW}") == 0
    assert box.telegram == {"bot_token": NEW, "chat_id": "42", "lang": "ru"}


def test_a_second_run_changes_and_sends_nothing(box, capfd):
    box.run(f"root@box {NEW} {LINK}")
    before = box.config.read_text()
    assert box.run(f"root@box {NEW} {LINK}") == 0
    assert box.config.read_text() == before and len(box.messages()) == 1
    assert "already set" in capfd.readouterr().out


@pytest.mark.parametrize("env, why", [
    ({"DEAD": NEW}, "does not know this token"), ({"REFUSE": "1"}, "chat not found")])
def test_a_token_that_does_not_work_changes_nothing(box, monkeypatch, capfd, env, why):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert box.run(f"root@box {NEW} {LINK}") == 1
    assert box.config.read_text() == CONFIG and "reload" not in box.ssh()
    assert why in "".join(capfd.readouterr())


def test_one_bad_host_does_not_stop_the_others(box, capfd):
    assert box.run(f"root@deadhost {OTHER}", f"root@box {NEW}") == 1
    assert box.telegram["bot_token"] == NEW
    out = capfd.readouterr().out
    assert "done: 1 of 2" in out and "failed: root@deadhost" in out


@pytest.mark.parametrize("broken, why", [
    ("is-active", "not running"), ("reload", "reload failed")])
def test_a_service_that_does_not_pick_it_up_is_a_failure(box, monkeypatch, capfd, broken, why):
    monkeypatch.setenv("BROKEN", broken)
    assert box.run(f"root@box {NEW}") == 1 and why in "".join(capfd.readouterr())


def test_a_host_without_dwellerd(box, monkeypatch, capfd):
    monkeypatch.setattr(tokens, "COMMAND", "/no/such/dwellerd")
    assert box.run(f"root@box {NEW}") == 1 and "not installed" in capfd.readouterr().err


def test_an_unusual_config_is_left_alone(box, capfd):
    odd = f"telegram: {{bot_token: '{OLD}', chat_id: '42'}}\n"
    box.config.write_text(odd)
    assert box.run(f"root@box {NEW}") == 1
    assert box.config.read_text() == odd and "by hand" in capfd.readouterr().err
    assert box.messages() == []


def test_a_bot_that_is_not_an_admin_is_mentioned(box, monkeypatch, capfd):
    monkeypatch.setenv("MEMBER", "member")
    assert box.run(f"root@box {NEW} {LINK}") == 0 and "not an admin" in capfd.readouterr().out


@pytest.mark.parametrize("lines, why", [
    ([f"root@a {NEW}", f"root@b {NEW}"], "same bot"), ([f"root@a {NEW}", f"root@a {OTHER}"], "same host"),
    (["root@a"], "expected"), (["root@a nonsense"], "not a bot token"),
    ([f"root@a {NEW} https://t.me/+x"], "not a link"), ([f"-oProxyCommand=x {NEW}"], "bad host"),
    ([f"root@a {NEW} {LINK} extra"], "expected"), (["# nothing"], "no hosts")])
def test_mistakes_are_found_before_any_connection(box, capfd, lines, why):
    assert box.run(*lines) == 2
    err = capfd.readouterr().err
    assert why in err and NEW not in err and box.ssh() == ""


def test_the_file_is_private_and_git_ignores_it(tmp_path):
    assert tokens.main([str(tmp_path / "none.txt")]) == 2
    assert "/tokens.txt" in (ROOT / ".gitignore").read_text().splitlines()


# ── the questions ────────────────────────────────────────────────────────


@pytest.fixture
def answers(monkeypatch):
    """Types the answers; the hidden ones come from their own list."""
    def use(typed, hidden):
        typed, hidden = iter(typed), iter(hidden)

        def next_or_end(it):
            try:
                return next(it)
            except StopIteration:
                raise EOFError
        monkeypatch.setattr("builtins.input", lambda prompt="": next_or_end(typed))
        monkeypatch.setattr(tokens.getpass, "getpass", lambda prompt="": next_or_end(hidden))
    return use


def test_it_asks_and_applies_host_by_host(box, answers, capfd):
    answers(["box", "", "", LINK, ""], [NEW])
    assert tokens.main([]) == 0
    assert box.telegram["bot_token"] == NEW and box.telegram["topic"] == 12
    out = capfd.readouterr().out
    assert "✓ done" in out and "done: 1" in out and NEW not in out + box.ssh()
    assert "root@box" in box.ssh()


def test_mistakes_are_asked_again(box, answers, capfd):
    answers(["a b", "-x", "me@box", "99999", "me@box", "2222", "https://t.me/+x", LINK, ""],
            ["nonsense", "", NEW])
    assert tokens.main([]) == 0
    assert "ssh://me@box:2222" in box.ssh() and box.telegram["bot_token"] == NEW


def test_a_failed_host_can_be_retried_and_a_bot_is_not_used_twice(box, answers, capfd, monkeypatch):
    monkeypatch.setenv("DEAD", OTHER)
    answers(["box", "", "", "", "box", "", "", "", "two", "", "", ""], [OTHER, NEW, NEW])
    assert tokens.main([]) == 0
    out = capfd.readouterr().out
    assert "✗ failed" in out and "root@box has this bot already" in out
    assert "done: 1" in out and "\nfailed:" not in out and "two" not in box.ssh().split("-G two")[-1]


def test_a_host_that_stays_broken_is_reported(box, answers, capfd):
    answers(["deadhost", "", "", "", ""], [OTHER])
    assert tokens.main([]) == 1 and "failed: root@deadhost" in capfd.readouterr().out


def test_the_user_and_port_from_ssh_config_are_offered(box, answers, monkeypatch, tmp_path):
    ssh = tmp_path / "bin/ssh"
    ssh.write_text(ssh.read_text().replace('case "$*" in', 'case "$*" in "-G "*) '
                                           'printf "user deploy\\nport 2200\\n"; exit 0 ;; ', 1))
    answers(["box", "", "", "", ""], [NEW])
    assert tokens.main([]) == 0
    # The port is left to ssh, which knows it anyway.
    assert "deploy@box" in box.ssh() and "ssh://" not in box.ssh()


def test_ctrl_c_ends_politely(box, monkeypatch, capfd):
    def stop(prompt=""):
        raise KeyboardInterrupt
    monkeypatch.setattr("builtins.input", stop)
    assert tokens.main([]) == 0 and "done: 0" in capfd.readouterr().out
