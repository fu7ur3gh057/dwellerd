"""The CLI surface added with the alert controls: mute, unmute, mutes,
and `config --validate`."""
import time

import pytest

from dwellerd import cli
from dwellerd.duration import parse_duration
from dwellerd.storage import Storage


@pytest.fixture
def conf(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(f'db_path: "{tmp_path / "d.sqlite"}"\n')
    return path, tmp_path / "d.sqlite"


def run(conf_path, *argv):
    try:
        cli.main(["-c", str(conf_path), *argv])
    except SystemExit as e:
        return e.code
    return 0


def mutes(db):
    s = Storage(db)
    s.connect()
    try:
        return s.active_mutes()
    finally:
        s.close()


def test_parse_duration_units_and_compounds():
    assert parse_duration("90s") == 90
    assert parse_duration("30m") == 1800
    assert parse_duration("2h") == 7200
    assert parse_duration("1d") == 86400
    assert parse_duration("1h30m") == 5400
    assert parse_duration(" 2H ") == 7200


@pytest.mark.parametrize("bad", ["30", "", "0m", "abc", "1h x", "h1", "-5m", "1.5h"])
def test_parse_duration_rejects_ambiguity(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_mute_everything_for_a_while(conf, capsys):
    path, db = conf
    before = time.time()
    assert run(path, "mute", "2h") == 0
    (m,) = mutes(db)
    assert m["pattern"] == "*" and 7190 < m["until"] - before < 7210
    assert "digest" in capsys.readouterr().out


def test_mute_one_pattern(conf):
    path, db = conf
    assert run(path, "mute", "30m", "docker:*") == 0
    assert [m["pattern"] for m in mutes(db)] == ["docker:*"]


def test_bad_duration_changes_nothing(conf, capsys):
    path, db = conf
    assert run(path, "mute", "30") == 2
    assert "cannot read" in capsys.readouterr().err
    assert mutes(db) == []


def test_unmute_one_then_all(conf, capsys):
    path, db = conf
    run(path, "mute", "1h", "cpu")
    run(path, "mute", "1h", "memory")
    assert run(path, "unmute", "cpu") == 0
    assert [m["pattern"] for m in mutes(db)] == ["memory"]
    assert run(path, "unmute") == 0
    assert mutes(db) == []
    capsys.readouterr()
    assert run(path, "unmute", "ghost") == 0
    assert "nothing to remove" in capsys.readouterr().out


def test_mutes_lists_what_is_active(conf, capsys):
    path, _ = conf
    run(path, "mutes")
    assert "no active mutes" in capsys.readouterr().out
    run(path, "mute", "1h", "cpu")
    capsys.readouterr()
    run(path, "mutes")
    out = capsys.readouterr().out
    assert "cpu" in out and "left" in out


def test_mute_with_a_missing_config_fails_cleanly(tmp_path, capsys):
    assert run(tmp_path / "nope.yaml", "mute", "1h") == 2
    assert "config not found" in capsys.readouterr().err


def test_validate_ok_with_warnings_exits_zero(tmp_path, capsys):
    p = tmp_path / "c.yaml"
    p.write_text("typo_key: 1\n")
    assert run(p, "config", "--validate") == 0
    out = capsys.readouterr().out
    assert "typo_key" in out and "OK" in out and "warning" in out


def test_validate_with_errors_exits_two(tmp_path, capsys):
    p = tmp_path / "c.yaml"
    p.write_text("checks:\n  cpu: {warn: 95, crit: 90}\n")
    assert run(p, "config", "--validate") == 2
    assert "INVALID" in capsys.readouterr().out


def test_validate_reports_unreadable_yaml(tmp_path, capsys):
    p = tmp_path / "c.yaml"
    p.write_text("checks: [unclosed\n")
    assert run(p, "config", "--validate") == 2
    assert "cannot read the config" in capsys.readouterr().err


def test_validate_rejects_a_list_where_a_number_belongs(tmp_path, capsys):
    p = tmp_path / "c.yaml"
    p.write_text("logs:\n  retention_days: [1]\n")
    assert run(p, "config", "--validate") == 2


def test_plain_config_summary_includes_the_alert_settings(tmp_path, capsys):
    p = tmp_path / "c.yaml"
    p.write_text('alerts: {confirm: 3, quiet_hours: {start: "23:00", end: "07:00"}}\n')
    assert run(p, "config") == 0
    out = capsys.readouterr().out
    assert "confirm 3x" in out and "23:00-07:00" in out


# ── update-notice ────────────────────────────────────────────────────────


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def send_text(self, text, silent=False, reply_markup=None):
        calls.append((text, silent))

    monkeypatch.setattr("dwellerd.notify.telegram.TelegramNotifier.send_text", send_text)
    return calls


def notice_conf(tmp_path, extra=""):
    p = tmp_path / "c.yaml"
    p.write_text('hostname: box-1\ntelegram: {bot_token: t, chat_id: "1", lang: ru}\n' + extra)
    return p


@pytest.mark.parametrize("kind, title", [
    ("updated", "Dwellerd обновлён"),
    ("failed", "возвращена прежняя версия"),
    ("blocked", "нужно вмешательство"),
    ("rollback_failed", "проверьте хост вручную"),
])
def test_update_notice_names_the_host_versions_and_reason(tmp_path, sent, kind, title):
    code = run(notice_conf(tmp_path), "update-notice", kind, "--old", "aaaaaaa",
               "--new", "bbbbbbb", "--detail=-- <why>")
    assert code == 0
    ((text, _),) = sent
    assert title in text and "box-1" in text
    assert "aaaaaaa → bbbbbbb" in text and "-- &lt;why&gt;" in text


def test_update_notice_redacts_and_keeps_the_end_of_a_long_detail(tmp_path, sent, capsys):
    detail = "x" * 5000 + "\npassword=hunter2 the reason"
    run(notice_conf(tmp_path), "update-notice", "failed", "--old", "a", "--new", "b",
        "--detail", detail)
    assert "the reason" in sent[0][0] and "hunter2" not in sent[0][0]
    assert "hunter2" not in capsys.readouterr().out


def test_update_notice_in_quiet_hours_only_a_failed_rollback_is_loud(tmp_path, sent):
    quiet = 'alerts: {quiet_hours: {start: "00:00", end: "23:59"}}\n'
    if time.strftime("%H:%M") == "23:59":
        pytest.skip("the one minute outside the window")
    p = notice_conf(tmp_path, quiet)
    for kind in ("updated", "rollback_failed"):
        run(p, "update-notice", kind, "--old", "a", "--new", "b")
    assert [silent for _, silent in sent] == [True, False]


def test_update_notice_without_telegram_is_not_an_error(conf, sent, capsys):
    path, _ = conf
    assert run(path, "update-notice", "updated", "--old", "a", "--new", "b") == 0
    assert sent == [] and "updated" in capsys.readouterr().out


def test_update_notice_rejects_an_unknown_kind(conf, sent):
    path, _ = conf
    assert run(path, "update-notice", "nope", "--old", "a", "--new", "b") == 2
    assert sent == []


def test_test_command_admits_that_telegram_refused(tmp_path, monkeypatch, capsys):
    async def refused(self, text, silent=False, reply_markup=None, keep=True):
        return False
    monkeypatch.setattr("dwellerd.notify.telegram.TelegramNotifier.send_text", refused)
    assert run(notice_conf(tmp_path), "test") == 1
    assert "did not accept" in capsys.readouterr().err


def test_update_notice_leaves_an_undelivered_message_for_the_daemon(tmp_path, monkeypatch):
    async def down(self, payload, png=None):
        return 503, 0.0

    async def no_wait(delay):
        pass
    monkeypatch.setattr("dwellerd.notify.telegram.TelegramNotifier._post", down)
    monkeypatch.setattr("dwellerd.notify.telegram.asyncio.sleep", no_wait)
    db = tmp_path / "d.sqlite"
    p = notice_conf(tmp_path, f'db_path: "{db}"\n')
    assert run(p, "update-notice", "updated", "--old", "aaa", "--new", "bbb") == 0
    s = Storage(db)
    s.connect()
    try:
        assert "aaa → bbb" in s.outbox_next()["text"]
    finally:
        s.close()
