#!/usr/bin/env python3
"""Give your hosts new bot tokens (and topics) over SSH, from your machine:

    make tokens                       # asks, one host after another
    make tokens ARGS=tokens.txt       # or from a file, a line per host:
                                      #   where   token   [link to the topic]

On every host the new token is tried with a real message first; the config is
changed and the service reloaded only if it arrived.

The token travels inside the SSH connection, never in a command line, and is
not printed. Passwords are asked for by ssh and sudo themselves.
"""
from __future__ import annotations

import argparse
import getpass
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dwellerd.topic import parse_target     # noqa: E402

COMMAND = "/usr/local/bin/dwellerd"
TOKEN = re.compile(r"\d{5,}:[A-Za-z0-9_-]{20,}")

# Runs on the host as root, with the host's own dwellerd. DATA comes first.
REMOTE = r'''
import asyncio, os, re, subprocess, sys
from pathlib import Path
import yaml
try:
    from dwellerd.config import load
    from dwellerd.notify import TelegramNotifier
    from dwellerd.notify.telegram import esc
    from dwellerd.topic import connect, is_admin, parse_target, set_target
    from dwellerd.wizard import writer
except ImportError:
    sys.exit("needs dwellerd 1.4.0: sudo systemctl start dwellerd-update")

cfg = load(Path(os.environ["DWELLERD_CONFIG"]))
tg, path = cfg.telegram, Path(cfg.source_path).resolve()
text = path.read_text(encoding="utf-8")
chat, topic = parse_target(DATA["link"]) if DATA["link"] else (tg.chat_id, tg.topic)
if not chat:
    sys.exit("no chat is configured here, add the link to a topic")

lines, inside, found = text.splitlines(keepends=True), False, 0
for i, line in enumerate(lines):
    if re.match(r"[^\s#]", line):
        inside = line.startswith("telegram:")
    elif inside and re.match(r"\s+bot_token:", line):
        lines[i] = re.match(r"\s+", line).group() + 'bot_token: "%s"\n' % DATA["token"]
        found += 1
new = "".join(lines)
before = yaml.safe_load(text)
if found != 1 or yaml.safe_load(new) != {
        **before, "telegram": {**before["telegram"], "bot_token": DATA["token"]}}:
    sys.exit("cannot find the bot_token line in %s, change it by hand" % path)

notifier = TelegramNotifier(DATA["token"], chat, lang=tg.lang, proxy=tg.proxy, topic=topic)

async def main():
    status, me = await notifier.api_call("getMe", {})
    if status != 200:
        return "", "Telegram does not know this token" if status else "no connection to Telegram", False
    name = "@" + str(me["result"].get("username", "?"))
    if tg.bot_token == DATA["token"] and (chat, topic) == (tg.chat_id, tg.topic):
        return name, None, True
    hello = "Новый токен работает." if tg.lang.startswith("ru") else "The new token works."
    ok, why = await connect(notifier, "🟢 <b>%s</b>\n%s" % (esc(cfg.hostname or "Dwellerd"), hello))
    return name, "" if ok else "%s cannot write there: %s" % (name, why), ok and await is_admin(notifier)

name, problem, admin = asyncio.run(main())
if problem:
    sys.exit(problem + ". Nothing was changed")
if problem is None:
    print("%s: already set" % name)
else:
    if DATA["link"]:
        new = set_target(new, notifier.chat_id, topic)
    writer.write(path, new)
    print("%s: saved%s" % (name, ", topic %d" % topic if topic else ""))
if not admin:
    print("note: %s is not an admin of the group, a bare /status will not reach it" % name)
if subprocess.run(["systemctl", "is-active", "--quiet", "dwellerd"]).returncode:
    sys.exit("the service is not running: sudo systemctl start dwellerd")
if subprocess.run(["systemctl", "reload", "dwellerd"]).returncode:
    sys.exit("saved, but the reload failed: sudo systemctl restart dwellerd")
'''


def read(path: Path) -> list[dict]:
    """The hosts from the file. Every mistake is found before anything is
    touched; the messages never repeat a token."""
    hosts, problems, seen = [], [], {}
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if len(fields) not in (2, 3):
            problems.append(f"line {n}: expected: where token [link]")
            continue
        where, token, link = (*fields, "")[:3]
        if where.startswith("-"):
            problems.append(f"line {n}: bad host")
        if not TOKEN.fullmatch(token):
            problems.append(f"line {n}: the second column is not a bot token")
        if link:
            try:
                parse_target(link)
            except ValueError as e:
                problems.append(f"line {n}: {e}")
        for value, what in ((where, "host"), (token.split(":")[0], "bot")):
            if (what, value) in seen:
                problems.append(f"line {n}: the same {what} as in line {seen[what, value]}"
                                + (", every host needs its own" if what == "bot" else ""))
            seen.setdefault((what, value), n)
        hosts.append({"where": where, "token": token, "link": link})
    if problems:
        raise ValueError("\n".join(problems))
    return hosts


def script(token: str, link: str) -> str:
    """What the host runs. It deletes its own file before anything else."""
    data = json.dumps({"token": token, "link": link})
    return f"""rm -f "$0"
c={COMMAND}
[ -f "$c" ] || {{ echo "dwellerd is not installed here (or older than 1.2)" >&2; exit 3; }}
export DWELLERD_CONFIG="${{DWELLERD_CONFIG:-/etc/dwellerd/config.yaml}}" PYTHONDONTWRITEBYTECODE=1
PYTHONPATH="$(sed -n 's/^export PYTHONPATH="\\([^"]*\\)".*/\\1/p' "$c")"; export PYTHONPATH
"$(sed -n 's/^exec "\\([^"]*\\)".*/\\1/p' "$c")" - <<'DWELLERD_END'
DATA = {data}
{REMOTE}
DWELLERD_END
"""


def apply(host: dict, sockets: str) -> bool:
    where = host["where"]
    ssh = ["ssh", "-o", "ControlMaster=auto", "-o", f"ControlPath={sockets}/%C",
           "-o", "ControlPersist=60", "-o", "ConnectTimeout=15"]
    try:
        sent = subprocess.run(
            [*ssh, where, 'umask 077; f=$(mktemp) && cat > "$f" && printf "%s\\n" "$f"'],
            input=script(host["token"], host["link"]), stdout=subprocess.PIPE, text=True)
        name = (sent.stdout.splitlines() or [""])[-1]
        if sent.returncode or not re.fullmatch(r"/[\w./-]+", name):
            print("cannot connect" if sent.returncode == 255 else "unexpected answer from the host")
            return False
        # -t gives sudo a terminal to ask for a password in.
        tty = ["-t"] if sys.stdin.isatty() else []
        return subprocess.run([
            *ssh, *tty, where,
            f"if [ $(id -u) -eq 0 ]; then sh {name}; else sudo sh {name}; fi; "
            f"rc=$?; rm -f {name}; exit $rc"]).returncode == 0
    finally:
        subprocess.run([*ssh, "-O", "exit", where], stderr=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL)


def ask(prompt: str, default: str = "") -> str:
    return input(f"  {prompt}{f' [{default}]' if default else ''}: ").strip() or default


def ask_where() -> str:
    """What to give to ssh, or "" when there are no more hosts."""
    while True:
        host = ask("Host (address or name from ~/.ssh/config, empty = finish)")
        if not host or host.startswith("ssh://"):
            return host
        if host.startswith("-") or len(host.split()) > 1:
            print("  that is not a host")
            continue
        # ~/.ssh/config may already know the user and the port.
        known = dict(
            line.split(" ", 1) for line in subprocess.run(
                ["ssh", "-G", host], capture_output=True, text=True).stdout.splitlines()
            if " " in line)
        if "@" not in host:
            user = known.get("user", "")
            host = f"{ask('User', 'root' if user in ('', getpass.getuser()) else user)}@{host}"
        default = known.get("port", "22")
        port = ask("Port", default)
        if not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
            print("  that is not a port")
            continue
        return host if port == default else f"ssh://{host}:{port}"


def ask_token(used: dict[str, str]) -> str:
    while True:
        token = getpass.getpass("  New bot token (not shown while you paste): ").strip()
        bot = token.split(":")[0]
        if not TOKEN.fullmatch(token):
            print("  that is not a bot token, it looks like 123456:ABC-DEF...")
        elif bot in used:
            print(f"  {used[bot]} has this bot already, every host needs its own")
        else:
            print(f"  got it: bot {bot}")
            return token


def ask_link() -> str:
    while True:
        link = ask("Link to the topic (empty = keep the current chat)")
        try:
            if link:
                parse_target(link)
            return link
        except ValueError as e:
            print(f"  {e}")


def interactive() -> int:
    """One host after another, each finished before the next is asked about."""
    done, failed = [], []
    used: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="dw-", dir="/tmp") as sockets:
        try:
            while True:
                print(f"\n== host {len(done) + len(failed) + 1}")
                where = ask_where()
                if not where:
                    break
                token, link = ask_token(used), ask_link()
                print(f"  connecting to {where}", flush=True)
                if apply({"where": where, "token": token, "link": link}, sockets):
                    used[token.split(":")[0]] = where
                    done.append(where)
                    failed = [w for w in failed if w != where]
                    print("  ✓ done")
                else:
                    if where not in failed:
                        failed.append(where)
                    print("  ✗ failed. Enter the same host again to retry, or go on")
        except (EOFError, KeyboardInterrupt):
            print()
    print(f"\ndone: {len(done)}" + (f"\nfailed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="New bot tokens for your hosts over SSH.")
    parser.add_argument("file", nargs="?", type=Path, help="a list instead of questions")
    path = parser.parse_args(argv).file
    if path is None:
        return interactive()
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 2
    path.chmod(0o600)
    try:
        hosts = read(path)
    except ValueError as e:
        print(f"{path}:\n{e}\nNothing was changed.", file=sys.stderr)
        return 2
    if not hosts:
        print(f"no hosts in {path} yet", file=sys.stderr)
        return 2

    failed = []
    # A short path: that of a socket is limited to about 100 characters.
    with tempfile.TemporaryDirectory(prefix="dw-", dir="/tmp") as sockets:
        for host in hosts:
            print(f"\n== {host['where']}", flush=True)
            if not apply(host, sockets):
                failed.append(host["where"])
    print(f"\ndone: {len(hosts) - len(failed)} of {len(hosts)}")
    if failed:
        print("failed: " + ", ".join(failed) + "\nFix it and run this again, "
              "the finished ones are skipped.")
        return 1
    print(f"The tokens are still in {path.name}. Delete it when you no longer need it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
