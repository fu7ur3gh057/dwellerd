"""/status, /top, /logs, /history and /check: what they show, and what they
must never show or run."""
import asyncio
import os
import re
import threading
import time

import pytest

from dwellerd.bot import Bot
from dwellerd.checks.base import Result
from dwellerd.config import parse
from dwellerd.info import HostInfo
from dwellerd.storage import Storage
from test_bot import CHAT, FakeApi, say


@pytest.fixture
def store(tmp_path):
    s = Storage(tmp_path / "i.sqlite")
    s.connect()
    yield s
    s.close()


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """A `docker` on PATH that logs its arguments and prints what it is told."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    exe = bin_ / "docker"
    calls = tmp_path / "calls"

    def script(body):
        exe.write_text(f'#!/bin/sh\nprintf "%s|" "$@" >> {calls}; echo >> {calls}\n{body}\n')
        exe.chmod(0o755)
    script.calls = lambda: calls.read_text().splitlines() if calls.exists() else []
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    return script


PS = '''case "$1" in
  ps) echo '{"Names":"app"}'; echo '{"Names":"app-db"}'; echo '{"Names":"web"}' ;;
  stats) echo '{"Name":"app","CPUPerc":"3.5%","MemUsage":"10MiB / 1GiB"}'
         echo '{"Name":"web","CPUPerc":"41.0%","MemUsage":"20MiB / 1GiB"}'
         echo '{"Name":"app-db","CPUPerc":"--","MemUsage":"-- / --"}' ;;
  logs) echo "started"; echo "ERROR db down password=hunter2" >&2; echo "done" ;;
esac'''


def info(store, checks=(), lang="en", **raw):
    cfg = parse({"hostname": "box<1>", "telegram": {"lang": lang}, **raw})
    return HostInfo(cfg, store, list(checks))


def bad(store, name, level="crit", detail="x"):
    store.save_gate(name, level, detail, confirmed=level, pending=None,
                    pending_count=0, silenced=False, last_alert=1.0)


def balanced(text):
    assert len(text) <= 4000
    for tag in ("b", "i", "code", "pre"):
        assert text.count(f"<{tag}>") == text.count(f"</{tag}>")
    return text


# ── /status ──────────────────────────────────────────────────────────────


async def test_status_of_a_healthy_host(store):
    bad(store, "cpu", "ok")
    text = balanced(await info(store).status([]))
    assert "box&lt;1&gt;" in text and "All 1 checks are fine" in text
    assert re.search(r"CPU \d+%", text) and "Disk / " in text and "dwellerd 1." in text


async def test_status_lists_problems_and_mutes(store):
    bad(store, "cpu", "ok")
    bad(store, "docker:app", "crit", "container <app> exited")
    store.add_mute("disk-*", time.time() + 60)
    text = await info(store).status([])
    assert "1 of 2" in text and "🔴 <code>docker:app</code> — container &lt;app&gt; exited" in text
    assert "Active mutes: 1" in text


async def test_status_before_the_first_check_and_with_a_missing_disk(store):
    cfg = parse({"telegram": {"lang": "ru"}, "checks": {"disks": ["/not/here"]}})
    text = await HostInfo(cfg, store, []).status([])
    assert "ещё не запускались" in text and "Диск" not in text


async def test_status_with_hundreds_of_problems_fits(store):
    for i in range(300):
        bad(store, f"docker:c{i}", "crit", "<&>" * 50)
    assert "more" in balanced(await info(store).status([]))


async def test_status_does_not_disturb_the_cpu_check(store):
    import psutil
    psutil.cpu_percent(None)
    me = threading.get_ident()
    before = psutil._last_cpu_times[me]
    await info(store).status([])
    assert psutil._last_cpu_times[me] == before


# ── /top ─────────────────────────────────────────────────────────────────


async def test_top_without_docker(store):
    text = balanced(await info(store).top([]))
    assert "Memory" in text and " — " in text and "Containers" not in text


async def test_top_sorts_containers_by_cpu(store, docker):
    docker(PS)
    cfg = parse({"checks": {"docker": {"enabled": True}}})
    text = await HostInfo(cfg, store, []).top([])
    assert text.index("web — cpu 41.0%") < text.index("app — cpu 3.5%")


async def test_top_survives_a_dead_docker(store, docker):
    docker("exit 1")
    cfg = parse({"checks": {"docker": {"enabled": True}}})
    assert "Containers" not in await HostInfo(cfg, store, []).top([])


# ── /logs ────────────────────────────────────────────────────────────────


def watching(store, docker_on=True, **logs):
    return HostInfo(parse({"checks": {"docker": {"enabled": docker_on}}, "logs": logs}), store, [])


async def test_logs_shows_errors_with_secrets_hidden(store, docker):
    docker(PS)
    text = balanced(await watching(store).logs(["web"]))
    assert "last errors" in text and "ERROR db down" in text        # stderr is read too
    assert "hunter2" not in text and "started" not in text
    assert "logs|--tail|500|--|web|" in docker.calls()


@pytest.mark.parametrize("name", ["app", "APP", "docker:app"])
async def test_an_exact_name_beats_a_partial_one(store, docker, name):
    docker(PS)
    await watching(store).logs([name])
    assert docker.calls()[-1] == "logs|--tail|500|--|app|"


async def test_logs_without_or_with_an_unclear_name_lists_the_choices(store, docker):
    docker(PS)
    assert "<code>app-db</code>" in await watching(store).logs([])
    text = await watching(store).logs(["ap"])
    assert "several" in text and "app-db" in text and "web" not in text
    assert not [c for c in docker.calls() if c.startswith("logs")]


@pytest.mark.parametrize("name", ["/etc/passwd", "--help", "web; id", "$(id)", "<b>", "../x"])
async def test_only_watched_names_are_ever_read(store, docker, name):
    docker(PS)
    text = balanced(await watching(store).logs(name.split()))
    assert "do not watch" in text and "<b></code>" not in text
    assert not [c for c in docker.calls() if c.startswith("logs")]


async def test_containers_outside_the_config_are_not_offered(store, docker):
    docker(PS)
    cfg = parse({"checks": {"docker": {"enabled": True, "containers": ["web"]}}})
    text = await HostInfo(cfg, store, []).logs(["app"])
    assert "do not watch" in text and "web" in text


async def test_logs_of_a_file(store, tmp_path):
    path = tmp_path / "x.log"
    src = {"sources": [{"type": "file", "name": "nginx", "path": str(path)}]}
    host = watching(store, False, **src)
    assert "Cannot read" in await host.logs(["nginx"])
    path.write_text("")
    assert "empty" in await host.logs(["log:nginx"])
    path.write_text("a\n\x1b[31mb\x1b[0m\nc\n")
    text = await host.logs(["nginx"])
    assert "no errors in the last 3 lines" in text and "<pre>a\nb\nc</pre>" in text


async def test_a_huge_log_keeps_the_newest_errors_and_fits(store, tmp_path):
    path = tmp_path / "x.log"
    path.write_text("".join(f"ERROR {i} {'<&>' * 200}\n" for i in range(3000)))
    text = balanced(await watching(
        store, False, sources=[{"type": "file", "name": "n", "path": str(path)}]).logs(["n"]))
    assert "ERROR 2999" in text and "ERROR 100 " not in text


async def test_a_hanging_reader_is_given_up_on_and_killed(store, docker, monkeypatch):
    monkeypatch.setattr("dwellerd.info._READ_TIMEOUT", 0.3)
    docker('case "$1" in ps) echo \'{"Names":"web"}\' ;; logs) exec sleep 30 ;; esac')
    started = time.monotonic()
    assert "no answer" in await watching(store).logs(["web"])
    assert time.monotonic() - started < 5


async def test_a_failing_reader_says_why(store, docker):
    docker('case "$1" in ps) echo \'{"Names":"web"}\' ;; logs) echo "no such container"; exit 1 ;; esac')
    assert "Cannot read the log: no such container" in await watching(store).logs(["web"])


async def test_logs_with_nothing_watched(store):
    assert "no log sources" in await watching(store, False).logs([])


async def test_units_and_journal_sources_use_the_journal(store):
    cfg = parse({"checks": {"systemd": ["nginx.service"]},
                 "logs": {"sources": [{"type": "journal", "name": "ssh", "unit": "sshd.service"}]}})
    targets = await HostInfo(cfg, store, [])._log_targets()
    assert targets["nginx"][:3] == ("journalctl", "-u", "nginx.service")
    assert targets["ssh"][:3] == ("journalctl", "-u", "sshd.service")


# ── /history ─────────────────────────────────────────────────────────────


def happened(store, ago, name, level, detail="d"):
    store.record_alert(name, level, "", detail)
    store._c.execute("UPDATE alerts SET ts = ? WHERE id = (SELECT MAX(id) FROM alerts)",
                     (time.time() - ago,))


async def test_history_is_in_order_and_within_the_period(store):
    happened(store, 90000, "old", "crit")
    happened(store, 7200, "docker:app", "crit", "exited <1>")
    happened(store, 3600, "docker:app", "ok", "running")
    text = await info(store).history([])
    assert "1d 0h" in text and "old" not in text
    assert text.index("exited &lt;1&gt;") < text.index("running")
    assert "exited" not in await info(store).history(["90m"])
    assert "old" in await info(store).history(["2d"])


async def test_history_when_nothing_happened_or_the_period_is_wrong(store):
    assert "Nothing happened" in await info(store).history([])
    assert "Usage" in await info(store).history(["yesterday"])


async def test_a_long_history_keeps_the_newest(store):
    for i in range(200):
        store.record_alert(f"n{i}", "crit", "", "<&>" * 60)
    text = balanced(await info(store).history([]))
    assert "earlier" in text and "n199<" in text and "n1<" not in text


# ── /check ───────────────────────────────────────────────────────────────


class Fake:
    def __init__(self, name, level="ok", error=None):
        self.name, self.level, self.error = name, level, error

    async def run(self):
        if self.error:
            raise self.error
        return Result(level=self.level, detail=f"{self.name} <is> {self.level}")


class Multi:
    name = "docker"

    async def run_multi(self):
        return [("docker:a", Result(level="ok")), ("docker:b", Result(level="crit", detail="gone"))]


async def test_check_reports_the_worst_first_and_changes_nothing(store):
    checks = [Fake("cpu"), Fake("disk", "warn"), Multi(), Fake("http", error=OSError("x"))]
    text = balanced(await info(store, checks).check([]))
    assert "3 of 5" in text and "disk &lt;is&gt; warn" in text and "itself failed (OSError)" in text
    assert text.index("docker:b") < text.index("<code>disk</code>")
    assert store.all_states() == [] and store.alerts_since(0) == []


async def test_check_when_all_is_fine_or_nothing_is_configured(store):
    assert "all 1 fine" in await info(store, [Fake("cpu")]).check([])
    assert "No checks" in await info(store).check([])


async def test_a_hanging_check_does_not_hold_the_answer(store, monkeypatch):
    monkeypatch.setattr("dwellerd.info._CHECK_TIMEOUT", 0.05)

    class Hang(Fake):
        async def run(self):
            await asyncio.sleep(60)
    assert "TimeoutError" in await info(store, [Hang("x")]).check([])


# ── through the bot ──────────────────────────────────────────────────────


async def test_the_bot_answers_and_shows_it_is_working(store):
    api = FakeApi()
    bot = Bot(api, store, chat_id=CHAT, info=info(store, [Fake("cpu")]))
    await bot.handle_update(say("/check"))
    assert "all 1 fine" in api.texts[-1] and api.methods("sendChatAction")
    await bot.handle_update(say("/history\n12h"))
    assert "12h" in api.texts[-1]


async def test_strangers_get_nothing(store):
    api = FakeApi()
    bot = Bot(api, store, chat_id=CHAT, admins=["7"], info=info(store))
    for command in ("/status", "/top", "/logs", "/history", "/check"):
        await bot.handle_update(say(command, chat=666))
        await bot.handle_update(say(command, user=8))
    assert api.texts == [] and api.calls == []


async def test_a_bug_in_a_command_is_answered_not_raised(store, monkeypatch):
    api = FakeApi()
    host = info(store)

    async def boom(args):
        raise RuntimeError("secret detail")
    monkeypatch.setattr(host, "status", boom)
    await Bot(api, store, chat_id=CHAT, info=host).handle_update(say("/status"))
    assert "did not work" in api.texts[-1] and "secret" not in api.texts[-1]


@pytest.mark.parametrize("lang", ["en", "ru"])
async def test_the_menu(store, lang):
    api = FakeApi()
    bot = Bot(api, store, chat_id=CHAT, lang=lang, info=info(store))
    await bot._register_commands(None)
    (menu,) = api.methods("setMyCommands")
    assert [c["command"] for c in menu["commands"]] == [
        "status", "top", "logs", "history", "graph", "check", "mute", "unmute", "help"]
    assert all(c["description"] for c in menu["commands"])


def test_both_languages_have_the_same_texts():
    from dwellerd import bot, charts, info as info_module, summary
    from dwellerd.notify import telegram
    for table in (bot._TEXT, info_module._TEXT, summary._TEXT, charts._TEXT, telegram._LABELS):
        assert table["en"].keys() == table["ru"].keys()


# ── the Logs and Check buttons ───────────────────────────────────────────


class One:
    kind = "cpu"

    def __init__(self, name, level="ok", detail="fine"):
        self.name, self.level, self.detail = name, level, detail

    async def run(self):
        if self.level == "boom":
            raise OSError("no")
        return Result(self.level, self.detail)


class Many:
    kind, name = "docker", "docker"

    def __init__(self, *rows):
        self.rows = rows

    async def run_multi(self):
        return [(n, Result(level, detail)) for n, level, detail in self.rows]


async def test_recheck_answers_about_that_alert_only(store):
    checks = [One("cpu", "warn", "CPU <85%>"), One("memory"),
              Many(("docker:app", "ok", "up"), ("docker:app-db", "crit", "exited"))]
    i = info(store, checks)
    text = balanced(await i.recheck("cpu"))
    assert "🟡" in text and "CPU &lt;85%&gt;" in text and "memory" not in text
    text = await i.recheck("docker:app")
    assert "✅" in text and "app-db" not in text
    assert store.all_states() == [] and store.alerts_since(0) == []


async def test_recheck_when_there_is_nothing_left_to_check(store):
    i = info(store, [One("cpu"), Many(("docker:web", "ok", "up"))])
    for name in ("docker:gone", "disk-old", "docker:", "log:nginx"):
        assert "nothing to check" in await i.recheck(name)


async def test_recheck_when_docker_itself_or_the_check_is_broken(store):
    i = info(store, [Many(("docker", "crit", "daemon unavailable")), One("cpu", "boom")])
    assert "daemon unavailable" in await i.recheck("docker:app")
    assert "the check itself failed" in await i.recheck("cpu")


def press(data, user=7, markup=None):
    message = {"message_id": 5, "chat": {"id": int(CHAT)}}
    if markup:
        message["reply_markup"] = {"inline_keyboard": markup}
    return {"update_id": 1, "callback_query": {
        "id": "cb", "from": {"id": user}, "data": data, "message": message}}


async def test_the_buttons_answer_with_a_new_message_and_stay(store, docker):
    docker(PS)
    api = FakeApi()
    cfg = parse({"checks": {"docker": {"enabled": True}}})
    bot = Bot(api, store, chat_id=CHAT, info=HostInfo(
        cfg, store, [Many(("docker:app", "ok", "up again"))]))
    tid = store.target_id("docker:app")
    await bot.handle_update(press(f"l:{tid}"))
    await bot.handle_update(press(f"c:{tid}"))
    logs, check = api.texts
    assert "db down" in logs and "hunter2" not in logs
    assert "up again" in check
    assert [a["text"] for a in api.methods("answerCallbackQuery")] == ["Looking…"] * 2
    assert api.methods("editMessageReplyMarkup") == []


@pytest.mark.parametrize("data", ["l:", "l:x", "c:-1", "c:9999", "l:1:2", "c:٣", "l:" + "9" * 60])
async def test_forged_look_buttons_show_nothing(store, data):
    store.target_id("docker:app")
    api = FakeApi()
    await Bot(api, store, chat_id=CHAT, info=info(store)).handle_update(press(data))
    assert api.texts == [] and "expired" in api.methods("answerCallbackQuery")[0]["text"]


async def test_strangers_cannot_read_logs_with_a_button(store, docker):
    docker(PS)
    api = FakeApi()
    bot = Bot(api, store, chat_id=CHAT, admins=["1"], info=info(store))
    await bot.handle_update(press(f"l:{store.target_id('docker:app')}", user=2))
    assert api.texts == [] and docker.calls() == []
    assert api.methods("answerCallbackQuery")[0]["text"] == "Not allowed"


async def test_muting_keeps_the_look_buttons(store):
    api = FakeApi()
    tid = store.target_id("docker:app")
    look = [{"text": "L", "callback_data": f"l:{tid}"}, {"text": "C", "callback_data": f"c:{tid}"}]
    mute = [{"text": "M", "callback_data": f"m:{tid}:60"}]
    await Bot(api, store, chat_id=CHAT).handle_update(press(f"m:{tid}:60", markup=[look, mute]))
    (edit,) = api.methods("editMessageReplyMarkup")
    rows = edit["reply_markup"]["inline_keyboard"]
    assert rows[1:] == [look] and "Muted until" in rows[0][0]["text"]
