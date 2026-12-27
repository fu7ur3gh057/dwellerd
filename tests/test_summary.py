"""The daily summaries, /graph and the picture for the error digest: a real
database, the real drawing process, and a fake clock."""
import asyncio
import time

import pytest

from dwellerd import summary as mod
from dwellerd.bot import Bot
from dwellerd.checks import build_checks
from dwellerd.checks.base import Result, by_threshold
from dwellerd.config import parse
from dwellerd.storage import Storage
from dwellerd.summary import DOWNTIME, History, Picture, episodes, last_slot, metric_value
from test_bot import CHAT, FakeApi, say
from test_daemon import make

PNG = b"\x89PNG"


@pytest.fixture
def store(tmp_path):
    s = Storage(tmp_path / "s.sqlite")
    s.connect()
    yield s
    s.close()


@pytest.fixture
def specs(monkeypatch):
    """Records what would be drawn instead of drawing it."""
    seen = []

    async def draw(spec):
        seen.append(spec)
        return PNG
    monkeypatch.setattr(mod, "draw", draw)
    return seen


def history(store, lang="en", **raw):
    cfg = parse({"hostname": "box<1>", "telegram": {"lang": lang}, **raw})
    return History(cfg, store, build_checks(cfg, store))


def at(hour, minute=0, day=27):
    return time.mktime((2026, 12, day, hour, minute, 0, 0, 0, -1))


def balanced(text, limit=1024):
    assert len(text) <= limit
    for tag in ("b", "i", "code"):
        assert text.count(f"<{tag}>") == text.count(f"</{tag}>")
    return text


# ── when ─────────────────────────────────────────────────────────────────


def test_the_last_slot():
    times = [9 * 60, 21 * 60]
    assert last_slot(times, at(9)) == at(9)
    assert last_slot(times, at(20, 59)) == at(9)
    assert last_slot(times, at(23)) == at(21)
    assert last_slot(times, at(3)) == at(21, day=26)
    assert last_slot([0], at(0)) == at(0)


async def test_a_summary_goes_out_once_per_slot(tmp_path, specs):
    d = make(tmp_path, report={"at": ["09:00", "21:00"]})
    try:
        assert await d._summary_tick(at(8, 59)) is False        # just installed
        assert await d._summary_tick(at(9, 0)) is True
        assert await d._summary_tick(at(9, 1)) is False
        assert await d._summary_tick(at(20, 59)) is False
        assert await d._summary_tick(at(21, 0)) is True
        kinds = [(s[0], s[1].splitlines()[0]) for s in d.notifier.sent]
        assert [k for k, _ in kinds] == ["photo", "photo"]
        assert "morning" in kinds[0][1] and "evening" in kinds[1][1]
    finally:
        d.storage.close()


async def test_a_slot_missed_by_a_restart_is_caught_up_but_not_an_old_one(tmp_path, specs):
    d = make(tmp_path, report={"at": ["09:00", "21:00"]})
    try:
        await d._summary_tick(at(8))
        assert await d._summary_tick(at(9, 20)) is True
        assert await d._summary_tick(at(23)) is False           # two hours late
        assert await d._summary_tick(at(23, 1)) is False
        # The clock went back: no repeat of a slot from the past.
        assert await d._summary_tick(at(10)) is False
    finally:
        d.storage.close()


async def test_a_failing_summary_is_not_repeated_forever(tmp_path, monkeypatch):
    d = make(tmp_path, report={"at": ["09:00"]})

    async def boom(now):
        raise RuntimeError
    try:
        await d._summary_tick(at(8))
        monkeypatch.setattr(d.past, "summary", boom)
        with pytest.raises(RuntimeError):
            await d._summary_tick(at(9))
        assert await d._summary_tick(at(9, 1)) is False
    finally:
        d.storage.close()


async def test_which_loops_run(tmp_path):
    for i, (report, name) in enumerate([
        ({"at": ["09:00"]}, "summary"), ({"interval": 10800}, "summary"),
        ({"interval": 3600}, "report"), ({"enabled": False}, None),
    ]):
        (tmp_path / str(i)).mkdir()
        d = make(tmp_path / str(i), report=report)
        d._start_tasks()
        names = {t.get_name() for t in d._tasks} & {"summary", "report"}
        await d._stop_tasks()
        d.storage.close()
        assert names == ({name} if name else set())


# ── problems ─────────────────────────────────────────────────────────────


def a(ts, name, level, detail="d"):
    return {"ts": ts, "name": name, "level": level, "detail": detail}


def state(name, level="ok", last_run=1000.0):
    return {"name": name, "level": level, "confirmed": level, "last_run": last_run}


def test_an_episode_runs_from_the_alert_to_the_recovery():
    found = episodes([a(100, "x", "warn"), a(150, "y", "crit"), a(200, "x", "crit", "worse"),
                      a(300, "x", "ok"), a(400, "x", "crit"), a(500, "x", "ok")],
                     [state("x"), state("y", "crit")], 0, 1000)
    assert [(e.name, e.level, e.start, e.end, e.ongoing) for e in found] == [
        ("x", "crit", 100, 300, False), ("y", "crit", 150, 1000, True), ("x", "crit", 400, 500, False)]
    assert found[0].detail == "worse"


def test_what_ended_before_the_window_is_left_out_and_what_began_before_is_not():
    alerts = [a(1, "old", "crit"), a(5, "old", "ok"), a(2, "long", "crit"), a(60, "long", "ok")]
    assert [e.name for e in episodes(alerts, [], 50, 100)] == ["long"]
    assert episodes([a(1, "x", "ok")], [], 0, 9) == [] == episodes([], [], 0, 9)


def test_a_check_that_is_gone_is_not_a_problem_forever():
    now = 100_000.0
    alerts = [a(10, "removed", "crit"), a(20, "forgotten", "crit")]
    states = [state("removed", "crit", last_run=50.0)]
    (e,) = episodes(alerts, states, 0, now)
    assert e.name == "removed" and e.end == 50 and not e.ongoing
    assert episodes(alerts, states, now - 86400, now) == []


@pytest.mark.parametrize("run_state_after", ["running", "stopped"])
def test_downtime_is_recorded_once_it_is_long_enough(tmp_path, run_state_after):
    d = make(tmp_path)
    try:
        now = time.time()
        for ago, run_state, expected in ((60, "running", 0), (9000, run_state_after, 1)):
            d.storage.set_meta(run_state=run_state, last_seen=now - ago)
            d._note_start()
            found = episodes(d.storage.alerts_since(0)[::-1], [], 0, now + 5)
            assert [e.name for e in found] == [DOWNTIME] * expected
        assert found[0].end - found[0].start == pytest.approx(9000, abs=5) and not found[0].ongoing
    finally:
        d.storage.close()


def test_a_first_start_is_not_downtime(tmp_path):
    d = make(tmp_path)
    d._note_start()
    assert d.storage.alerts_since(0) == []
    d.storage.close()


# ── readings ─────────────────────────────────────────────────────────────


def test_which_results_leave_a_reading():
    ok = by_threshold(pct=41.5, warn=80, crit=90, kind="cpu", label="CPU")
    assert metric_value(ok) == 41.5
    assert metric_value(Result("ok", kind="swap", metrics={"value": 0.0})) is None      # no swap
    assert metric_value(Result("crit", kind="disk", metrics={"value": 0.0})) is None    # unreadable
    assert metric_value(Result("ok", kind="docker")) is None
    assert metric_value(Result("ok", kind="cert", metrics={"days": 12.4})) == 12.4


class Cpu:
    name, kind, interval = "cpu", "cpu", 60

    async def run(self):
        return by_threshold(pct=95, warn=80, crit=90, kind="cpu", label="CPU")


async def test_every_check_run_leaves_a_reading_and_alerts_even_if_it_cannot(tmp_path, monkeypatch):
    d = make(tmp_path)
    try:
        await d._tick(Cpu())
        assert d.storage.metric_last("cpu", 0)[1] == 95

        def broken(*args):
            raise OSError("disk full")
        monkeypatch.setattr(d.storage, "record_metric", broken)
        d.storage.save_gate("cpu", "ok", "", confirmed="ok", pending=None, pending_count=0,
                            silenced=False, last_alert=None)
        await d._tick(Cpu())
        assert [x.level for x in d.notifier.alerts] == ["crit", "crit"]
    finally:
        d.storage.close()


# ── the summary ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("lang, words", [
    ("en", ["evening summary", "Problems: 2", "Dwellerd was not running", "still going", "GB free",
            "error lines in the logs: 3, mostly app", "expires in 12 d", "Active mutes: 1"]),
    ("ru", ["вечерняя сводка", "Проблемы: 2", "Dwellerd не работал", "ещё идёт", "свободно",
            "ошибок в логах: 3, больше всего от app", "истекает через 12 д", "Активных заглушек: 1"]),
])
async def test_the_summary_says_what_happened(store, specs, lang, words):
    now = at(21)
    store.record_alert(DOWNTIME, "crit", "", "x", ts=now - 7200)
    store.record_alert(DOWNTIME, "ok", "", "x", ts=now - 3600)
    store.record_alert("docker:app", "crit", "docker", "<exited>", ts=now - 600)
    store.save_gate("docker:app", "crit", "x", confirmed="crit", pending=None, pending_count=0,
                    silenced=False, last_alert=1.0)
    store._c.execute("UPDATE check_state SET last_run = ?", (now,))
    for i in range(3):
        store.record_log("app", "boom", "s", now - i)
    store.record_metric("cert-a.com", 12.6, now - 60)
    store.record_metric("cert-b.com", 80, now - 60)
    store.record_metric("cpu", 33, now - 60)
    store.add_mute("x", time.time() + 999)
    h = history(store, lang, checks={"certs": {"hosts": ["a.com", "b.com"]}})
    got = await h.summary(now)
    text = balanced(got.caption)
    for word in words:
        assert word in text, word
    assert "&lt;exited&gt;" in text and "b.com" not in text and "box&lt;1&gt;" in text
    assert text.index("docker:app") < text.index("Dwellerd ")       # still broken comes first
    assert "CPU 33%" in got.text and "CPU 33%" not in text

    (spec,) = specs
    assert got.png == PNG and spec["end"] - spec["start"] == 86400 and spec["lang"] == lang
    assert [p["limit"] for p in spec["panels"]] == [90, 90, 90]
    assert [p["title"] for p in spec["panels"]][0] == "CPU" and "/" in spec["panels"][2]["title"]
    assert [p["end"] - p["start"] for p in spec["problems"]] == [3600, 600]


async def test_a_quiet_day(store, specs):
    got = await history(store).summary(at(9))
    assert "No problems" in got.caption and "morning" in got.caption
    assert specs[0]["problems"] == [] and all(p["points"] == [] for p in specs[0]["panels"])


async def test_a_terrible_day_still_fits_under_the_picture(store, specs):
    now = at(21)
    for i in range(300):
        store.record_alert(f"docker:<{'n' * 80}{i}>", "crit", "docker", "&" * 200, ts=now - 80000 + i)
        store.record_alert(f"docker:<{'n' * 80}{i}>", "ok", "docker", "", ts=now - 70000 + i)
    disks = [f"/{'d' * 60}{i}" for i in range(9)]
    h = history(store, checks={"disks": disks})
    text = balanced((await h.summary(now)).caption)
    assert "Problems: 300" in text and "more: /history" in text
    assert len(specs[0]["panels"]) == 6


async def test_disk_growth_is_compared_with_yesterday(store, specs, monkeypatch):
    from collections import namedtuple
    usage = namedtuple("usage", "total used free")(1000 * 2**30, 760 * 2**30, 240 * 2**30)
    monkeypatch.setattr(mod.shutil, "disk_usage", lambda path: usage)
    now = at(21)
    h = history(store)
    assert "a day" not in (await h.summary(now)).caption            # nothing to compare with
    store.record_metric("disk-root", 71, now - 86400 + 600)
    assert "Disk / 76% · +5% a day · 240 GB free" in (await h.summary(now)).caption


async def test_charts_can_be_switched_off(store, specs):
    h = history(store, report={"charts": False})
    store.record_log("app", "boom", "s", time.time())
    assert (await h.summary()).png is None and await h.errors() is None and specs == []


async def test_without_a_picture_the_summary_is_text(tmp_path, monkeypatch):
    d = make(tmp_path, report={"at": ["09:00"]})

    async def draw(spec):
        return None
    sent = []

    async def send_text(text, silent=False):
        sent.append(text)
    monkeypatch.setattr(mod, "draw", draw)
    d.notifier.send_text = send_text
    try:
        await d._summary_tick(at(8))
        await d._summary_tick(at(9))
        assert len(sent) == 1 and "summary" in sent[0]
    finally:
        d.storage.close()


# ── drawing for real ─────────────────────────────────────────────────────


async def test_the_real_thing_comes_out_as_a_png(store):
    now = time.time()
    for i in range(200):
        store.record_metric("cpu", i % 90, now - i * 60)
    store.record_log("app", "boom", "s", now)
    h = history(store, "ru")
    for png in await asyncio.gather(h.errors(), _png(h.summary()), _png(h.graph(["cpu", "2h"]))):
        assert png.startswith(b"\x89PNG\r\n") and len(png) > 5000


async def _png(picture):
    return (await picture).png


async def test_a_drawing_that_fails_or_hangs_gives_nothing(monkeypatch, tmp_path):
    assert await mod.draw({"kind": "host"}) is None
    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setattr(mod, "_DRAW_TIMEOUT", 0.3)
    monkeypatch.setattr(mod.sys, "executable", str(slow))
    started = time.monotonic()
    assert await mod.draw({}) is None and time.monotonic() - started < 5
    monkeypatch.setattr(mod.sys, "executable", "/does/not/exist")
    assert await mod.draw({}) is None


# ── /graph ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("args, titles, hours", [
    ([], ["CPU", "Memory", "Disk /", "Disk /var"], 24),
    (["7d"], ["CPU", "Memory", "Disk /", "Disk /var"], 168),
    (["cpu", "6h"], ["CPU"], 6), (["6h", "CPU"], ["CPU"], 6), (["память"], ["Memory"], 24),
    (["load"], ["Load per core"], 24), (["disk"], ["Disk /", "Disk /var"], 24),
    (["/var"], ["Disk /var"], 24), (["disk-var"], ["Disk /var"], 24),
    (["cpu", "1m"], ["CPU"], 1), (["cpu", "999d"], ["CPU"], 31 * 24),
])
async def test_graph_picks_the_readings_and_the_period(store, specs, args, titles, hours):
    h = history(store, checks={"disks": ["/", "/var"]})
    got = await h.graph(args)
    (spec,) = specs
    assert got.png == PNG and [p["title"] for p in spec["panels"]] == titles
    assert spec["end"] - spec["start"] == hours * 3600
    balanced(got.caption)


@pytest.mark.parametrize("args", [["<b>nope"], ["cpu", "memory"], ["-5"], ["docker"]])
async def test_graph_explains_itself(store, specs, args):
    got = await history(store).graph(args)
    assert got.png is None and specs == [] and "/graph cpu 7d" in got.text
    assert "nope" not in got.text and "<code>errors</code>" in got.text


async def test_load_has_its_own_scale(store, specs):
    await history(store).graph(["load"])
    (panel,) = specs[0]["panels"]
    assert panel["unit"] == "" and panel["top"] is None and panel["limit"] == 4


@pytest.mark.parametrize("period, step", [("1h", 300), ("24h", 3600), ("7d", 21600), ("31d", 86400)])
async def test_graph_of_errors(store, specs, period, step):
    h = history(store)
    assert "No errors" in (await h.graph(["errors", period])).text and specs == []
    store.record_log("app", "boom", "s", time.time())
    store.record_log("app", "boom", "s", time.time() - 400 * 86400)
    assert (await h.graph(["errors", period])).png == PNG
    (spec,) = specs
    counts = spec["counts"]
    assert spec["step"] == step and counts[-1][1] == 1 and sum(n for _, n in counts) == 1
    assert counts[-1][0] <= time.time() < counts[-1][0] + step


async def test_the_bot_sends_a_picture_or_words(store, specs):
    from dwellerd.info import HostInfo
    api = FakeApi()
    cfg = parse({"telegram": {"lang": "en"}})
    bot = Bot(api, store, chat_id=CHAT, info=HostInfo(cfg, store, build_checks(cfg)))
    await bot.handle_update(say("/graph cpu"))
    assert api.photos == [(PNG, "📈 <b>dwellerd · CPU</b> · 24 h", False)]
    assert api.methods("sendChatAction")[0]["action"] == "upload_photo"
    await bot.handle_update(say("/graph nonsense"))
    assert len(api.photos) == 1 and "Usage" in api.texts[0]
    await bot.handle_update(say("/graph", chat=999))
    assert len(api.photos) == 1


def test_a_picture_without_words_of_its_own_falls_back_to_the_caption():
    assert Picture(None, "c").text == "c" and Picture(None, "c", "t").text == "t"


# ── the error digest ─────────────────────────────────────────────────────


async def test_the_digest_gets_a_picture_and_survives_without(tmp_path, specs, monkeypatch):
    d = make(tmp_path)
    try:
        d.storage.record_log("app", "boom", "s", time.time())
        items = [{"source": "app", "count": 1, "sample": "boom"}]
        await d._on_log_digest(items, "")
        assert d.notifier.png == PNG

        async def boom():
            raise RuntimeError
        monkeypatch.setattr(d.past, "errors", boom)
        await d._on_log_digest(items, "")
        assert d.notifier.png is None and [s[0] for s in d.notifier.sent] == ["digest", "digest"]
    finally:
        d.storage.close()


# ── dwellerd report ──────────────────────────────────────────────────────


def test_the_report_command_prints_the_summary(tmp_path, capsys, monkeypatch):
    from dwellerd import cli
    path = tmp_path / "c.yaml"
    path.write_text(f"hostname: 'a&b'\ndb_path: {tmp_path / 'r.sqlite'}\n")

    async def never(spec):
        raise AssertionError("a terminal needs no picture")
    monkeypatch.setattr(mod, "draw", never)
    with pytest.raises(SystemExit) as e:
        cli.main(["-c", str(path), "report", "--print"])
    out = capsys.readouterr().out
    assert e.value.code == 0 and "a&b · " in out and "<b>" not in out and "No problems" in out


def test_the_wizard_asks_for_times(monkeypatch):
    from dwellerd import wizard
    answers = iter(["9", "", "21:00, 7:30 21:00"])
    monkeypatch.setattr(wizard, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(wizard, "ask", lambda *a, **k: next(answers))
    assert wizard._report() == {"report_enabled": True, "report_at": ["07:30", "21:00"]}
    monkeypatch.setattr(wizard, "confirm", lambda *a, **k: False)
    assert wizard._report()["report_enabled"] is False
