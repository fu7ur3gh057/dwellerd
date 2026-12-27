"""One group with a topic per company: the right topic, only that topic, and
never a lost alert because a topic is gone."""
import json

import pytest
import yaml

from dwellerd import cli
from dwellerd.bot import Bot
from dwellerd.config import parse
from dwellerd.daemon import Daemon
from dwellerd.notify import TelegramNotifier
from dwellerd.storage import Storage
from dwellerd.topic import parse_target, set_target
from dwellerd.validate import errors, validate
from test_bot import CHAT, FakeApi, press, say

LINK = "https://t.me/c/1234567890/12"
GROUP = "-1001234567890"


# ── links ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text, expected", [
    (LINK, (GROUP, 12)), ("t.me/c/1234567890/12/345", (GROUP, 12)), (f" {LINK}/ ", (GROUP, 12)),
    (LINK + "?thread=1", (GROUP, 12)), ("https://t.me/my_group/7", ("@my_group", 7)),
    ("https://t.me/c/1234567890/1", (GROUP, 0)), (GROUP, (GROUP, 0)), ("123456789", ("123456789", 0)),
])
def test_links_and_ids(text, expected):
    assert parse_target(text) == expected


@pytest.mark.parametrize("text", [
    "", "https://t.me/+AbCdEf123", "https://t.me/c/1234567890", "https://evil.com/c/1234567890/12",
    "https://t.me/c/x/12", "@group", "12\n34", LINK + '"\nadmins: []', "https://t.me/c/1234567890/12x"])
def test_what_is_not_a_link(text):
    with pytest.raises(ValueError):
        parse_target(text)


# ── the config file ──────────────────────────────────────────────────────

CONFIG = '''# mine
telegram:   # where to
  bot_token: "1:a"     # secret
  chat_id: "42"
  # a note
  lang: ru
  admins: [7]

hostname: "box"
checks:
  http:
    - { name: x, url: "https://a.com" }   # chat_id: no
'''


def test_only_the_chat_changes():
    out = set_target(CONFIG, GROUP, 12)
    assert yaml.safe_load(out)["telegram"] == {
        "bot_token": "1:a", "chat_id": GROUP, "topic": 12, "lang": "ru", "admins": [7]}
    kept = [line for line in CONFIG.splitlines() if 'chat_id: "42"' not in line]
    assert [line for line in out.splitlines() if line in kept] == kept
    again = set_target(out, "-1009", 3)
    assert again.count("topic:") == 1 and "topic" not in set_target(again, "5", 0)
    assert set_target(set_target(out, "42", 0), GROUP, 12) == out


@pytest.mark.parametrize("text", [
    "telegram:\n  bot_token: '1:a'", "telegram:\n    lang: ru\n    chat_id: 5\n"])
def test_other_layouts(text):
    telegram = yaml.safe_load(set_target(text, GROUP, 12))["telegram"]
    assert telegram["chat_id"] == GROUP and telegram["topic"] == 12


@pytest.mark.parametrize("text", [
    "telegram: {bot_token: x, chat_id: '1'}\n", "hostname: x\n", "", "- 1\n",
    "telegram:\n  bot_token: x\n  chat_id: >-\n    55\nb: 2\n"])
def test_a_layout_it_does_not_understand_is_left_alone(text):
    with pytest.raises(ValueError):
        set_target(text, GROUP, 12)


def test_the_topic_in_the_config():
    assert parse({"telegram": {"topic": 12}}).telegram.topic == 12
    for odd in (None, "x", -3, [], {}):
        assert parse({"telegram": {"topic": odd}}).telegram.topic == 0
    base = {"bot_token": "t", "chat_id": GROUP}
    assert not errors(validate({"telegram": {**base, "topic": 12}}))
    for bad in ("12", True, -1, 1.5):
        assert errors(validate({"telegram": {**base, "topic": bad}}))


# ── sending ──────────────────────────────────────────────────────────────


class Api:
    """httpx.AsyncClient that answers like Telegram with topics."""

    def __init__(self, topics=(12,), member="administrator", in_group=True):
        self.topics, self.member, self.in_group = topics, member, in_group
        self.calls = []

    def __call__(self, **kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, data=None, files=None):
        method, payload = url.rsplit("/", 1)[1], json or data
        self.calls.append((method, payload))
        thread = payload.get("message_thread_id")
        if not self.in_group:
            return Answer(400, {"description": "Bad Request: chat not found"})
        if thread and int(thread) not in self.topics:
            return Answer(400, {"description": "Bad Request: message thread not found"})
        return Answer(200, {"ok": True, "result": {
            "getChat": {"id": int(GROUP)}, "getMe": {"id": 5},
            "getChatMember": {"status": self.member}}.get(method, {})})

    def sent(self):
        return [(m, int(p.get("message_thread_id") or 0)) for m, p in self.calls
                if m in ("sendMessage", "sendPhoto")]


class Answer:
    def __init__(self, status, body):
        self.status_code, self.body, self.text = status, body, json.dumps(body)

    def json(self):
        return self.body


@pytest.fixture
def api(monkeypatch):
    a = Api()
    monkeypatch.setattr("dwellerd.notify.telegram.httpx.AsyncClient", a)
    return a


async def test_everything_goes_to_the_topic(api):
    n = TelegramNotifier("t", GROUP, topic=12)
    await n.send_text("x")
    await n.send_photo(b"x", "c")
    await n.send_startup()
    await TelegramNotifier("t", GROUP).send_text("x")
    assert api.sent() == [("sendMessage", 12), ("sendPhoto", 12), ("sendMessage", 12), ("sendMessage", 0)]


async def test_a_deleted_topic_does_not_lose_messages(api):
    n = TelegramNotifier("t", GROUP, topic=99)
    assert await n.send_text("alert") is True and await n.send_photo(b"x", "c") is True
    assert api.sent() == [("sendMessage", 99), ("sendMessage", 0), ("sendPhoto", 99), ("sendPhoto", 0)]


async def test_a_message_kept_through_an_outage_goes_to_the_topic(api, tmp_path):
    s = Storage(tmp_path / "t.sqlite")
    s.connect()
    s.outbox_add("late", False)
    await TelegramNotifier("t", GROUP, topic=12, outbox=s).flush_outbox()
    assert api.sent() == [("sendMessage", 12)] and s.outbox_next() is None
    s.close()


def test_the_daemon_passes_the_topic_on(tmp_path):
    cfg = parse({"telegram": {"bot_token": "t", "chat_id": GROUP, "topic": 12}})
    cfg.db_path = str(tmp_path / "d.sqlite")
    assert Daemon(cfg).notifier.topic == 12


# ── listening ────────────────────────────────────────────────────────────


@pytest.fixture
def bot(tmp_path):
    s = Storage(tmp_path / "b.sqlite")
    s.connect()
    yield Bot(FakeApi(), s, chat_id=CHAT, topic=12)
    s.close()


def in_topic(text, thread, real=True):
    update = say(text)
    update["message"]["message_thread_id"] = thread
    if real:
        update["message"]["is_topic_message"] = True
    return update


async def test_a_bare_command_is_for_the_hosts_of_its_topic(bot):
    sent = bot.notifier.texts
    for update in (in_topic("/help", 13), say("/help"), in_topic("/help", 12, real=False)):
        await bot.handle_update(update)
    assert sent == []
    await bot.handle_update(in_topic("/help", 12))
    assert len(sent) == 1


async def test_the_topic_decides_and_not_the_name(bot):
    # Picked from the menu, a command carries the name of the bot that keeps it.
    sent = bot.notifier.texts
    for update in (in_topic("/help@dweller_bot", 13), say("/help@dweller_bot")):
        await bot.handle_update(update)
    assert sent == []
    await bot.handle_update(in_topic("/help@other_bot", 12))
    assert len(sent) == 1


async def test_without_a_topic_the_name_still_counts(bot):
    bot.topic = 0
    await bot.handle_update(in_topic("/help@other_bot", 12))
    assert bot.notifier.texts == []
    await bot.handle_update(in_topic("/help@dweller_bot", 13))
    assert len(bot.notifier.texts) == 1


async def test_buttons_work_even_on_a_message_that_landed_outside_the_topic(bot):
    await bot.handle_update(press(f"m:{bot.storage.target_id('cpu')}:60"))
    assert bot.storage.is_muted("cpu")


async def test_without_a_topic_a_bot_listens_everywhere_as_before(bot):
    bot.topic = 0
    await bot.handle_update(in_topic("/help", 13))
    assert len(bot.notifier.texts) == 1


# ── dwellerd chat ────────────────────────────────────────────────────────


@pytest.fixture
def conf(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(CONFIG)
    p.chmod(0o640)
    return p


def run(path, *argv):
    with pytest.raises(SystemExit) as e:
        cli.main(["-c", str(path), *argv])
    return e.value.code


def test_chat_tests_saves_and_keeps_a_backup(conf, api, capsys):
    assert run(conf, "chat", LINK) == 0
    assert api.sent() == [("sendMessage", 12)]
    telegram = yaml.safe_load(conf.read_text())["telegram"]
    assert telegram["chat_id"] == GROUP and telegram["topic"] == 12
    assert conf.stat().st_mode & 0o777 == 0o640
    (backup,) = conf.parent.glob("*.bak-*")
    assert backup.read_text() == CONFIG
    out = capsys.readouterr().out
    assert "not an admin" not in out and "1:a" not in out


def test_chat_stores_the_number_behind_a_public_name(conf, api):
    assert run(conf, "chat", "https://t.me/my_group/12") == 0
    assert yaml.safe_load(conf.read_text())["telegram"]["chat_id"] == GROUP


def test_chat_says_when_the_bot_will_not_see_commands(conf, api, capsys):
    api.member = "member"
    assert run(conf, "chat", LINK) == 0 and "not an admin" in capsys.readouterr().out


@pytest.mark.parametrize("setup, why", [
    ({"topics": ()}, "thread not found"), ({"in_group": False}, "chat not found")])
def test_a_refusal_changes_nothing(conf, api, capsys, setup, why):
    vars(api).update(setup)
    assert run(conf, "chat", LINK) == 1
    assert conf.read_text() == CONFIG and why in capsys.readouterr().err


def test_a_bad_link_or_an_odd_config_sends_nothing(conf, api, capsys):
    assert run(conf, "chat", "https://t.me/+abc") == 2
    conf.write_text("telegram: {bot_token: x, chat_id: '1'}\n")
    assert run(conf, "chat", LINK) == 1
    assert "topic: 12" in capsys.readouterr().err and api.calls == []


def test_the_wizard_takes_a_link(monkeypatch, api):
    from dwellerd import wizard
    from dwellerd.wizard import writer
    from test_wizard_writer import ANSWERS
    answers = iter(["1:a", "nonsense", "", "1:a", LINK, ""])
    monkeypatch.setattr(wizard, "ask", lambda *a, **k: next(answers))
    got = wizard._telegram()
    assert got == {"bot_token": "1:a", "chat_id": GROUP, "topic": 12, "proxy": ""}
    assert api.sent() == [("sendMessage", 12)]
    cfg = parse(yaml.safe_load(writer.render({**ANSWERS, **got})))
    assert cfg.telegram.topic == 12 and cfg.telegram.chat_id == GROUP


# ── the menu ─────────────────────────────────────────────────────────────


class GroupApi(FakeApi):
    """One bot of a group: keeps its command list like Telegram does."""

    def __init__(self, name="Dweller_Bot", script=None):
        super().__init__(script)
        self.me = (200, {"ok": True, "result": {"username": name}})
        self.menu, self.answers, self.markups = ["old"], {}, []

    async def api_call(self, method, payload, *, timeout=15, client=None):
        if method in self.answers:
            self.calls.append((method, payload))
            return self.answers[method], {}
        if method == "setMyCommands":
            self.menu = [c["command"] for c in payload["commands"]]
        elif method == "deleteMyCommands":
            self.menu = []
        return await super().api_call(method, payload, client=client)

    async def send_text(self, text, silent=False, reply_markup=None, keep=True):
        self.texts.append(text)
        self.markups.append(reply_markup)


@pytest.fixture
def make(tmp_path):
    from dwellerd.info import HostInfo
    stores = {}

    def make(name="a_bot", topic=12, chat=CHAT, api=None, **raw):
        """The same name again is the same host after a restart."""
        if name not in stores:
            stores[name] = Storage(tmp_path / f"{name}.sqlite")
            stores[name].connect()
        cfg = parse({"hostname": f"{name}<1>", "telegram": {"lang": "ru"}, **raw})
        return Bot(api or GroupApi(name), stores[name], chat_id=chat, topic=topic, lang="ru",
                   info=HostInfo(cfg, stores[name], []))
    yield make
    for s in stores.values():
        s.close()


async def everyone(bots, update):
    for b in bots:
        await b.handle_update(update)


async def test_menu_leaves_one_list_and_every_topic_its_own_answers(make):
    a, b, c = bots = [make("a_bot", 12), make("b_bot", 13), make("c_bot", 14)]
    await everyone(bots, in_topic("/menu", 13))
    assert [bool(x.notifier.menu) for x in bots] == [False, True, False]
    assert "status" in b.notifier.menu and "graph" in b.notifier.menu
    assert [len(x.notifier.texts) for x in bots] == [0, 1, 0] and "@b_bot" in b.notifier.texts[0]
    # What Telegram sends when /status is picked from that menu in topic 12.
    await everyone(bots, in_topic("/status@b_bot", 12))
    assert [len(x.notifier.texts) for x in bots] == [1, 1, 0]
    assert "a_bot&lt;1&gt;" in a.notifier.texts[0]


async def test_the_menu_moves_and_is_remembered(make):
    bots = [make("a_bot", 12), make("b_bot", 13)]
    await everyone(bots, in_topic("/menu", 12))
    await everyone(bots, in_topic("/menu", 13))
    await everyone(bots, in_topic("/menu", 13))         # twice changes nothing
    again = [make("a_bot", 12), make("b_bot", 13)]
    for b in again:
        await b._register_commands()
    assert [bool(b.notifier.menu) for b in again] == [False, True]


async def test_by_name_when_a_topic_has_several_hosts(make):
    bots = [make("a_bot", 12), make("b_bot", 12), make("c_bot", 13)]
    await everyone(bots, in_topic("/menu", 12))
    assert [bool(b.notifier.menu) for b in bots] == [True, True, False]
    await everyone(bots, in_topic("/menu@B_bot", 12))
    assert [bool(b.notifier.menu) for b in bots] == [False, True, False]


async def test_who_has_a_menu_before_anybody_asked(make):
    for topic, has in ((12, False), (0, True)):
        b = make(topic=topic)
        await b._register_commands()
        assert bool(b.notifier.menu) is has


async def test_a_bot_without_a_topic_gives_way_but_only_in_that_group(make):
    b = make(topic=0)
    await b.handle_update(in_topic("/menu", 13))
    assert b.notifier.menu == []
    moved = make(topic=0, chat="555")
    await moved._register_commands()
    assert moved.notifier.menu


async def test_menu_is_not_for_strangers(make):
    b = make()
    b.admins = {"1"}
    update = in_topic("/menu", 12)
    update["message"]["from"] = {"id": 2}
    await b.handle_update(update)
    update = in_topic("/menu", 12)
    update["message"]["chat"]["id"] = 999
    await b.handle_update(update)
    assert b.notifier.calls == [] and b.storage.get_meta("menu") is None


async def test_menu_when_telegram_does_not_answer(make):
    b = make()
    b.notifier.answers = {"setMyCommands": 0}
    await b.handle_update(in_topic("/menu", 12))
    assert "Не получилось" in b.notifier.texts[0]
    after = make()                                      # the next start puts it right
    await after._register_commands()
    assert after.notifier.menu
    after.notifier.me = (0, {})
    await after.handle_update(in_topic("/menu@a_bot", 12))
    assert after.notifier.menu                          # who that is, is not known


# ── the panel of 1.4.1 goes ──────────────────────────────────────────────

PANEL = json.dumps({"chat": CHAT, "topic": 12, "id": 77, "pinned": True})


async def run_a_moment(bot):
    import asyncio
    task = asyncio.create_task(bot.run())
    await asyncio.sleep(0.2)
    assert not task.done()
    task.cancel()


@pytest.mark.parametrize("answers, unpinned, left", [
    ({}, 0, ""), ({"deleteMessage": 400}, 1, ""),
    ({"deleteMessage": 0}, 0, PANEL), ({"deleteMessage": 400, "unpinChatMessage": 429}, 1, PANEL)])
async def test_the_old_panel_is_taken_away_at_the_start(make, answers, unpinned, left):
    b = make(api=GroupApi(script=[(200, {"ok": True, "result": []})]))
    b.notifier.answers = answers
    b.storage.set_meta(panel=PANEL)
    await run_a_moment(b)
    assert b.notifier.methods("deleteMessage") == [{"chat_id": CHAT, "message_id": 77}]
    assert len(b.notifier.methods("unpinChatMessage")) == unpinned
    assert b.storage.get_meta("panel") == left


@pytest.mark.parametrize("record", [None, "", "not json", "[]", "{}"])
async def test_without_a_panel_nothing_is_deleted(make, record):
    b = make(api=GroupApi(script=[(200, {"ok": True, "result": []})]))
    if record is not None:
        b.storage.set_meta(panel=record)
    await run_a_moment(b)
    assert b.notifier.methods("deleteMessage") == []


async def test_a_button_of_the_old_panel_does_nothing(make):
    b = make()
    await b.handle_update(press("p:status"))
    assert b.notifier.texts == []


# ── /logs without a name ─────────────────────────────────────────────────


async def test_logs_are_picked_with_buttons(make, tmp_path):
    path = tmp_path / "app.log"
    path.write_text("ERROR boom password=hunter2\n")
    sources = [{"type": "file", "name": n, "path": str(path)} for n in ("web", "api", "n" * 90)]
    b = make(logs={"sources": sources})
    await b.handle_update(in_topic("/logs", 12))
    rows = b.notifier.markups[0]["inline_keyboard"]
    assert [len(r) for r in rows] == [2, 1] and rows[0][0]["text"] == "api"
    assert all(len(x["callback_data"]) <= 64 for r in rows for x in r)
    await b.handle_update(press(rows[0][0]["callback_data"]))
    assert "boom" in b.notifier.texts[-1] and "hunter2" not in b.notifier.texts[-1]


async def test_no_logs_to_pick_from(make):
    b = make()
    await b.handle_update(in_topic("/logs", 12))
    assert "Нет ни источников логов" in b.notifier.texts[0]
