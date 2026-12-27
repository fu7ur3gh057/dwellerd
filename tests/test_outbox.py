"""No alert may be lost because Telegram was down. The notifier talks to a
real local HTTP server that can be told to fail, and to a real database."""
import asyncio
import json
import time

import pytest

from dwellerd.config import parse
from dwellerd.daemon import Daemon
from dwellerd.notify import Alert, TelegramNotifier
from dwellerd.storage import Storage

_real_sleep = asyncio.sleep


class Telegram:
    """Answers sendMessage with `status`; records what it accepted."""

    def __init__(self):
        self.status, self.body = 200, {"ok": True}
        self.accepted, self.requests = [], 0

    async def _serve(self, reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
        size = int(head.split("content-length:")[1].split("\r\n")[0])
        payload = json.loads(await reader.readexactly(size))
        self.requests += 1
        if self.status == 200:
            self.accepted.append(payload)
        body = json.dumps(self.body).encode()
        writer.write(f"HTTP/1.1 {self.status} X\r\nContent-Length: {len(body)}\r\n"
                     f"Connection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()

    async def start(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/"

    @property
    def texts(self):
        return [p["text"] for p in self.accepted]


@pytest.fixture
async def tg(monkeypatch):
    async def fast(delay):
        await _real_sleep(0)
    monkeypatch.setattr("dwellerd.notify.telegram.asyncio.sleep", fast)
    t = Telegram()
    await t.start()
    yield t
    t.server.close()


@pytest.fixture
def store(tmp_path):
    s = Storage(tmp_path / "o.sqlite")
    s.connect()
    yield s
    s.close()


def notifier(tg, store, lang="en"):
    n = TelegramNotifier("t", "chat", lang=lang, outbox=store)
    n.url = tg.url
    return n


async def test_a_delivered_message_is_not_kept(tg, store):
    assert await notifier(tg, store).send_text("hi") is True
    assert tg.texts == ["hi"] and store.outbox_next() is None


@pytest.mark.parametrize("status", [500, 502, 429, 401, 403, 404])
async def test_what_telegram_does_not_take_is_kept(tg, store, status):
    tg.status = status
    assert await notifier(tg, store).send_text("alert") is False
    assert store.outbox_next()["text"] == "alert"


async def test_a_dead_network_keeps_the_message(tg, store):
    n = notifier(tg, store)
    tg.server.close()
    await tg.server.wait_closed()
    assert await n.send_text("alert") is False
    assert store.outbox_next()["text"] == "alert"


async def test_a_malformed_message_is_not_kept(tg, store):
    tg.status = 400
    assert await notifier(tg, store).send_text("<bad") is False
    assert store.outbox_next() is None and tg.requests == 1


async def test_messages_arrive_later_in_order_with_their_details(tg, store):
    n = notifier(tg, store)
    tg.status = 500
    markup = {"inline_keyboard": [[{"text": "x", "callback_data": "n"}]]}
    await n.send_text("first", silent=True, reply_markup=markup)
    before = tg.requests
    await n.send_text("second")
    assert tg.requests == before        # queued behind, without another try
    await n.flush_outbox()
    assert tg.accepted == []            # still down: nothing lost

    tg.status = 200
    await n.send_text("third")          # must not overtake the older two
    assert tg.accepted == []
    await n.flush_outbox()
    assert [t.split("\n")[0] for t in tg.texts] == ["first", "second", "third"]
    assert all("Delivered late" in t and time.strftime("%Y-%m-%d") in t for t in tg.texts)
    assert tg.accepted[0]["disable_notification"] is True
    assert tg.accepted[0]["reply_markup"] == markup
    assert "reply_markup" not in tg.accepted[1]
    assert store.outbox_next() is None
    assert await n.send_text("fourth") is True and tg.texts[-1] == "fourth"


async def test_a_kept_message_that_can_never_be_sent_does_not_block_the_rest(tg, store):
    store.outbox_add("bad", False)
    tg.status = 400
    await notifier(tg, store).flush_outbox()
    assert store.outbox_next() is None


async def test_flush_reports_how_long_telegram_wants_us_to_wait(tg, store):
    store.outbox_add("x", False)
    tg.status, tg.body = 429, {"parameters": {"retry_after": 42}}
    assert await notifier(tg, store).flush_outbox() == 42
    assert store.outbox_next() is not None


async def test_messages_survive_a_restart(tg, store, tmp_path):
    tg.status = 500
    await notifier(tg, store).send_text("important")
    store.close()
    again = Storage(tmp_path / "o.sqlite")
    again.connect()
    try:
        tg.status = 200
        await notifier(tg, again).flush_outbox()
    finally:
        again.close()
    assert tg.texts[0].startswith("important")


async def test_a_longest_message_still_fits_with_the_late_note(tg, store):
    store.outbox_add("я" * 4000, False)
    await notifier(tg, store, "ru").flush_outbox()
    assert len(tg.texts[0]) <= 4096


async def test_without_a_database_or_with_keep_off_nothing_is_kept(tg, store):
    tg.status = 500
    assert await notifier(tg, None).send_text("x") is False
    assert await notifier(tg, store).send_text("report", keep=False) is False
    assert store.outbox_next() is None


def test_the_outbox_is_bounded_and_forgets_old_news(store, monkeypatch):
    for i in range(230):
        store.outbox_add(f"m{i}", False)
    assert store.outbox_next()["text"] == "m30"
    real = time.time()
    monkeypatch.setattr("dwellerd.storage.time.time", lambda: real + 4 * 86400)
    assert store.outbox_next() is None


async def test_the_daemon_delivers_an_alert_after_an_outage(tg, tmp_path, monkeypatch):
    monkeypatch.setattr("dwellerd.daemon._OUTBOX_INTERVAL", 0.02)
    d = Daemon(parse({"telegram": {"bot_token": "t", "chat_id": "1"},
                      "alerts": {"group_window": 0}, "db_path": str(tmp_path / "d.sqlite")}))
    d.storage.connect()
    d.notifier.url = tg.url
    tg.status = 500
    await d._deliver([(Alert(check="http-site", level="crit", detail="down"), False)])
    loop = asyncio.create_task(d._outbox_loop())
    try:
        await _real_sleep(0.1)
        assert tg.accepted == []
        tg.status = 200
        for _ in range(100):
            if tg.accepted:
                break
            await _real_sleep(0.02)
        assert "http-site" in tg.texts[0]
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        d.storage.close()


# ── pictures ─────────────────────────────────────────────────────────────


class PhotoTelegram(Telegram):
    """Also takes multipart uploads, as sendPhoto does."""

    def __init__(self):
        super().__init__()
        self.photo_status, self.photos = 200, []

    async def _serve(self, reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
        body = await reader.readexactly(int(head.split("content-length:")[1].split("\r\n")[0]))
        if "multipart/form-data" in head:
            self.photos.append(body)
            status = self.photo_status
        else:
            status = self.status
            if status == 200:
                self.accepted.append(json.loads(body))
        writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}".encode())
        await writer.drain()
        writer.close()


@pytest.fixture
async def photo_tg(tg):
    t = PhotoTelegram()
    await t.start()
    yield t
    t.server.close()


async def test_a_picture_goes_out_with_its_caption(photo_tg, store):
    n = notifier(photo_tg, store)
    assert await n.send_photo(b"\x89PNG-data", "<b>Привет</b>", silent=True) is True
    (body,) = photo_tg.photos
    for part in (b"\x89PNG-data", "<b>Привет</b>".encode(), b'name="photo"', b'name="chat_id"',
                 b'name="caption"', b'name="disable_notification"\r\n\r\ntrue', b"HTML"):
        assert part in body
    assert b'name="text"' not in body and photo_tg.accepted == []


@pytest.mark.parametrize("status, tries", [(400, 1), (413, 1), (500, 2), (429, 2)])
async def test_a_refused_picture_becomes_text(photo_tg, store, status, tries):
    photo_tg.photo_status = status
    assert await notifier(photo_tg, store).send_photo(b"x", "short", text="the long text") is True
    assert photo_tg.texts == ["the long text"] and len(photo_tg.photos) == tries


async def test_with_telegram_down_the_text_of_a_picture_is_kept(photo_tg, store):
    photo_tg.photo_status = photo_tg.status = 502
    n = notifier(photo_tg, store)
    assert await n.send_photo(b"x", "summary") is False
    assert store.outbox_next()["text"] == "summary"
    store.outbox_done(store.outbox_next()["id"])
    await n.send_photo(b"x", "an answer", keep=False)
    assert store.outbox_next() is None


def test_pictures_go_to_the_photo_method():
    n = TelegramNotifier("t", "chat")
    assert n.url.replace("/sendMessage", "/sendPhoto") == "https://api.telegram.org/bott/sendPhoto"


async def test_a_long_digest_fits_under_a_picture(photo_tg, store):
    items = [{"source": "app<&>" * 9, "count": 900 - i, "sample": "<b>&" * 90} for i in range(25)]
    n = notifier(photo_tg, store)
    n.hostname = "box"
    caption = n.render_digest_caption(items)
    assert len(caption) <= 1024 and caption.endswith("<i>box</i>")
    assert caption.count("<b>") == caption.count("</b>") and "900×" in caption
    shown = caption.count("×</b>")
    assert 0 < shown < 25 and f"{25 - shown} more" in caption
    await n.send_log_digest(items, png=b"img")
    assert len(photo_tg.photos) == 1 and photo_tg.accepted == []
    await n.send_log_digest(items)
    assert len(photo_tg.accepted) == 1
