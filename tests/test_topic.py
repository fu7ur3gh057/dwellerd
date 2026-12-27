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


async def test_by_name_a_bot_can_be_asked_from_anywhere(bot):
    await bot.handle_update(in_topic("/help@dweller_bot", 13))
    await bot.handle_update(in_topic("/help@other_bot", 12))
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


# ── the panel ────────────────────────────────────────────────────────────


class PanelApi(FakeApi):
    """Keeps the messages of the group like Telegram does."""

    def __init__(self, script=None):
        super().__init__(script)
        self.messages, self.pinned, self.next = {}, [], 100
        self.may_pin, self.down, self.markups = True, False, []

    async def api_call(self, method, payload, *, timeout=15, client=None):
        if method in ("getUpdates", "getMe", "answerCallbackQuery", "sendChatAction"):
            return await super().api_call(method, payload, client=client)
        self.calls.append((method, payload))
        if self.down:
            return 0, {}
        if method == "sendMessage":
            self.next += 1
            self.messages[self.next] = payload
            return 200, {"ok": True, "result": {"message_id": self.next}}
        if method == "editMessageText":
            if payload["message_id"] not in self.messages:
                return 400, {"description": "Bad Request: message to edit not found"}
            return 400, {"description": "Bad Request: message is not modified: ..."}
        if method == "deleteMessage":
            self.messages.pop(payload["message_id"], None)
        if method == "pinChatMessage":
            if not self.may_pin:
                return 400, {"description": "not enough rights"}
            self.pinned.append(payload["message_id"])
        return 200, {"ok": True}

    async def send_text(self, text, silent=False, reply_markup=None, keep=True):
        self.texts.append(text)
        self.markups.append(reply_markup)


@pytest.fixture
def panel(tmp_path):
    from dwellerd.info import HostInfo
    s = Storage(tmp_path / "p.sqlite")
    s.connect()

    def make(topic=12, api=None, **raw):
        cfg = parse({"hostname": "box<1>", "telegram": {"lang": "ru"}, **raw})
        return Bot(api or PanelApi(), s, chat_id=CHAT, topic=topic, lang="ru",
                   info=HostInfo(cfg, s, []))
    yield make
    s.close()


async def test_the_panel_is_made_once_and_survives_restarts(panel):
    bot = panel()
    api = bot.notifier
    await bot._ensure_panel()
    ((number, message),) = api.messages.items()
    assert message["message_thread_id"] == 12 and message["disable_notification"]
    assert "box&lt;1&gt;" in message["text"] and api.pinned == [number]
    rows = message["reply_markup"]["inline_keyboard"]
    assert [[b["callback_data"] for b in row] for row in rows] == [
        ["p:status", "p:graph", "p:top"], ["p:logs", "p:history", "p:check"]]
    for _ in range(3):
        await panel(api=api)._ensure_panel()
    assert list(api.messages) == [number] and api.pinned == [number]


async def test_a_deleted_panel_comes_back_but_an_outage_makes_no_second_one(panel):
    api = PanelApi()
    await panel(api=api)._ensure_panel()
    api.down = True
    await panel(api=api)._ensure_panel()
    api.down = False
    assert len(api.messages) == 1
    api.messages.clear()
    await panel(api=api)._ensure_panel()
    assert len(api.messages) == 1


async def test_the_panel_moves_with_the_host(panel):
    api = PanelApi()
    await panel(api=api)._ensure_panel()
    await panel(topic=15, api=api)._ensure_panel()
    ((_, message),) = api.messages.items()
    assert message["message_thread_id"] == 15


async def test_pinning_is_tried_again_once_it_is_allowed(panel):
    api = PanelApi()
    api.may_pin = False
    await panel(api=api)._ensure_panel()
    api.may_pin = True
    await panel(api=api)._ensure_panel()
    assert len(api.messages) == 1 and api.pinned == list(api.messages)


async def test_outside_topics_there_is_a_menu_and_no_panel(panel):
    bot = panel(topic=0)
    await bot._ensure_panel()
    await bot._register_commands(None)
    assert bot.notifier.messages == {} and bot.notifier.methods("setMyCommands")
    await bot.handle_update(say("/panel"))              # unless asked for
    assert len(bot.notifier.messages) == 1


async def test_in_a_topic_the_menu_goes_and_panel_makes_a_new_one(panel):
    bot = panel()
    await bot._register_commands(None)
    assert bot.notifier.methods("deleteMyCommands") and not bot.notifier.methods("setMyCommands")
    await bot._ensure_panel()
    (old,) = bot.notifier.messages
    await bot.handle_update(in_topic("/panel", 12))
    (new,) = bot.notifier.messages
    assert new != old


async def test_a_broken_record_or_api_never_stops_the_bot(panel, monkeypatch):
    for broken in ("not json", "{}", '{"chat": "100", "topic": 12}'):
        bot = panel()
        bot.storage.set_meta(panel=broken)
        await bot._ensure_panel()

    async def boom(*a, **k):
        raise RuntimeError
    bot = panel()
    monkeypatch.setattr(bot.notifier, "api_call", boom)
    await bot._ensure_panel()


async def test_polling_starts_with_the_panel(panel):
    import asyncio
    bot = panel(api=PanelApi([(200, {"ok": True, "result": []})]))
    task = asyncio.create_task(bot.run())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if bot.notifier.pinned:
            break
    task.cancel()
    assert len(bot.notifier.messages) == 1 and bot.notifier.pinned


async def test_panel_buttons_answer(panel):
    bot = panel()
    for name in ("status", "history", "check"):
        await bot.handle_update(press(f"p:{name}"))
    assert len(bot.notifier.texts) == 3 and all("box&lt;1&gt;" in t for t in bot.notifier.texts)


@pytest.mark.parametrize("data", ["p:", "p:recheck", "p:mute", "p:__init__", "p:status:x"])
async def test_forged_panel_buttons_do_nothing(panel, data):
    bot = panel()
    await bot.handle_update(press(data))
    assert bot.notifier.texts == []


async def test_strangers_cannot_use_the_panel(panel):
    bot = panel()
    bot.admins = {"1"}
    await bot.handle_update(press("p:status", user=2))
    assert bot.notifier.texts == []


async def test_logs_are_picked_with_buttons(panel, tmp_path):
    path = tmp_path / "app.log"
    path.write_text("ERROR boom password=hunter2\n")
    sources = [{"type": "file", "name": n, "path": str(path)} for n in ("web", "api", "n" * 90)]
    bot = panel(logs={"sources": sources})
    api = bot.notifier
    await bot.handle_update(press("p:logs"))
    await bot.handle_update(in_topic("/logs", 12))
    rows = api.markups[0]["inline_keyboard"]
    assert rows == api.markups[1]["inline_keyboard"] and [len(r) for r in rows] == [2, 1]
    assert rows[0][0]["text"] == "api"
    assert all(len(b["callback_data"]) <= 64 for r in rows for b in r)
    await bot.handle_update(press(rows[0][0]["callback_data"]))
    assert "boom" in api.texts[-1] and "hunter2" not in api.texts[-1]


async def test_no_logs_to_pick_from(panel):
    bot = panel()
    await bot.handle_update(press("p:logs"))
    assert "Нет ни источников логов" in bot.notifier.texts[0]
