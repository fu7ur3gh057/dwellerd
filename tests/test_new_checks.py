"""Certificates, inodes, the disk forecast, and the top processes."""
import asyncio
import shutil
import ssl
import subprocess
import time
from types import SimpleNamespace

import psutil
import pytest

from dwellerd import top
from dwellerd.checks import build_checks
from dwellerd.checks.capacity import DiskForecastCheck, InodeCheck, growth_rate
from dwellerd.checks.cert import CertCheck, split_host
from dwellerd.config import parse
from dwellerd.storage import Storage

HOUR, GB = 3600.0, 1024 ** 3


# ── certificates, against a real TLS server ──────────────────────────────


@pytest.fixture
async def tls(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("needs openssl")
    servers = []

    async def start(days):
        cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days),
             "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
             "-keyout", key, "-out", cert], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0, ssl=ctx)
        servers.append(server)
        return server.sockets[0].getsockname()[1], ssl.create_default_context(cafile=cert)

    yield start
    for server in servers:
        server.close()


@pytest.mark.parametrize("days, level", [(90, "ok"), (10, "warn"), (2, "crit")])
async def test_certificate_levels(tls, days, level):
    port, ctx = await tls(days)
    ((name, result),) = await CertCheck("cert-x", 60, "localhost", port, context=ctx).run_multi()
    assert (name, result.level) == ("cert-x", level)
    assert f"in {days - 1} d" in result.detail or f"in {days} d" in result.detail


async def test_an_untrusted_certificate_is_crit(tls):
    port, _ = await tls(90)
    ((_, result),) = await CertCheck("c", 60, "localhost", port).run_multi()
    assert result.level == "crit" and "not valid" in result.detail


async def test_an_expired_certificate_says_so(monkeypatch):
    error = ssl.SSLCertVerificationError("x")
    error.verify_code, error.verify_message = 10, "certificate has expired"

    async def expired(self):
        raise error
    monkeypatch.setattr(CertCheck, "_not_after", expired)
    ((_, result),) = await CertCheck("c", 60, "example.com").run_multi()
    assert result.level == "crit" and "has expired" in result.detail


async def test_an_unreachable_host_says_nothing_about_its_certificate(tls):
    port, ctx = await tls(90)
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    plain = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    assert await CertCheck("c", 60, "localhost", plain, context=ctx).run_multi() == []


async def test_a_silent_host_times_out():
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert await CertCheck("c", 60, "127.0.0.1", port, timeout=0.1).run_multi() == []
    finally:
        server.close()


@pytest.mark.parametrize("text, expected", [
    ("example.com", ("example.com", 443)), ("mail.example.com:993", ("mail.example.com", 993)),
    ("[::1]:8443", ("::1", 8443)),
])
def test_split_host(text, expected):
    assert split_host(text) == expected


@pytest.mark.parametrize("bad", ["", ":443", "x:abc", "x:0", "x:70000"])
def test_split_host_rejects(bad):
    with pytest.raises(ValueError):
        split_host(bad)


# ── which checks a config produces ───────────────────────────────────────


def names(raw, storage=None):
    return [c.name for c in build_checks(parse({"checks": raw}), storage)]


def test_certificates_follow_the_https_probes_without_duplicates():
    got = names({"http": ["https://a.com/x", "https://a.com/y", "https://a.com:8443",
                          "http://plain.com", "https://[bad"],
                 "certs": {"hosts": ["mail.a.com:993", "nope:x"]}})
    assert [n for n in got if n.startswith("cert-")] == [
        "cert-a.com", "cert-a.com:8443", "cert-mail.a.com:993"]


def test_the_new_checks_can_be_switched_off():
    raw = {"http": ["https://a.com"], "certs": False, "inodes": False, "disk_forecast": False}
    assert not [n for n in names(raw, storage=object())
                if n.startswith(("cert-", "inodes-", "disk-forecast-"))]


def test_the_forecast_needs_a_database():
    assert "disk-forecast-root" not in names({})
    assert "disk-forecast-root" in names({}, storage=object())


# ── inodes ───────────────────────────────────────────────────────────────


def fake_vfs(monkeypatch, **kw):
    st = SimpleNamespace(**{"f_files": 1000, "f_ffree": 1000, "f_favail": 1000, **kw})
    monkeypatch.setattr("dwellerd.checks.capacity.os.statvfs", lambda path: st)


@pytest.mark.parametrize("free, level", [(1000, "ok"), (150, "warn"), (0, "crit")])
async def test_inode_levels(monkeypatch, free, level):
    fake_vfs(monkeypatch, f_ffree=free, f_favail=free)
    ((_, result),) = await InodeCheck("i", 60, "/", 80, 90).run_multi()
    assert result.level == level


async def test_a_filesystem_without_an_inode_limit_is_ok(monkeypatch):
    fake_vfs(monkeypatch, f_files=0, f_ffree=0, f_favail=0)
    ((_, result),) = await InodeCheck("i", 60, "/", 80, 90).run_multi()
    assert result.level == "ok"


async def test_inodes_of_the_real_root_and_of_a_missing_path():
    ((_, result),) = await InodeCheck("i", 60, "/", 80, 90).run_multi()
    assert 0 <= result.metrics["value"] <= 100
    assert await InodeCheck("i", 60, "/not/here", 80, 90).run_multi() == []


# ── the disk forecast ────────────────────────────────────────────────────


def history(value_at, hours=24, step=1 / 6):
    return [(i * step * HOUR, value_at(i * step)) for i in range(int(hours / step) + 1)]


def per_hour(samples):
    rate = growth_rate(samples)
    return None if rate is None else round(rate * HOUR / GB, 3)


def test_steady_growth_is_measured():
    assert per_hour(history(lambda h: 2 * h * GB)) == 2


@pytest.mark.parametrize("shape", [
    lambda h: 100 * GB,                                 # flat
    lambda h: 50 * GB if h > 23 else 0,                 # one big copy just now
    lambda h: 50 * GB if h > 11 else 0,                 # ... or at noon
    lambda h: 30 * GB if 10 < h < 13 else 0,            # a backup that is removed
], ids=["flat", "copy-now", "copy-noon", "backup"])
def test_what_is_not_a_trend_is_not_growth(shape):
    assert per_hour(history(shape)) == 0


def test_shrinking_is_negative():
    assert per_hour(history(lambda h: (100 - h) * GB)) == -1


def test_too_little_or_broken_history_gives_no_answer():
    assert growth_rate([]) is None
    assert per_hour(history(lambda h: h * GB, hours=5)) is None
    whole = history(lambda h: h * GB)
    assert growth_rate([s for s in whole if not 9 * HOUR < s[0] < 16 * HOUR]) is None


@pytest.fixture
def store(tmp_path):
    s = Storage(tmp_path / "f.sqlite")
    s.connect()
    yield s
    s.close()


async def forecast(store, monkeypatch, *, rate_gb, free_gb):
    now = time.time()
    for i in range(1, 73):
        at = now - 12 * HOUR + i * 600 - 1
        store.add_sample("f", at, (100 + (at - now) / HOUR * rate_gb) * GB, 0)
    check = DiskForecastCheck("f", 600, "/", 48, store)
    monkeypatch.setattr(check, "_measure", lambda: (100 * GB, free_gb * GB))
    return await check.run_multi()


async def test_a_disk_that_fills_within_the_horizon_warns(store, monkeypatch):
    ((_, result),) = await forecast(store, monkeypatch, rate_gb=1, free_gb=24)
    assert result.level == "warn" and result.metrics["hours"] == pytest.approx(24, rel=0.05)
    assert result.metrics["per_day_gb"] == pytest.approx(24, rel=0.05)


async def test_a_disk_with_time_left_or_not_growing_is_ok(store, monkeypatch):
    ((_, result),) = await forecast(store, monkeypatch, rate_gb=1, free_gb=100)
    assert result.level == "ok"
    ((_, result),) = await forecast(store, monkeypatch, rate_gb=0, free_gb=1)
    assert result.level == "ok"


async def test_a_fresh_install_stays_silent(store):
    assert await DiskForecastCheck("f", 600, "/", 48, store).run_multi() == []
    assert await DiskForecastCheck("g", 600, "/not/here", 48, store).run_multi() == []


def test_samples_forget_the_old_and_the_impossible(store):
    store.add_sample("a", 100, 1, 0)
    store.add_sample("b", 100, 9, 0)
    store.add_sample("a", 500, 2, 0)
    # The clock went back to 300: the reading from 500 is in the future.
    assert store.add_sample("a", 300, 3, 200) == [(300, 3)]
    assert store.add_sample("b", 101, 9, 0) == [(100, 9), (101, 9)]


# ── top processes ────────────────────────────────────────────────────────


def test_rank_groups_by_name_and_sorts():
    usage = [("php", 10), ("db", 25), ("php", 20), ("idle", 0), ("x", 1), ("y", 2)]
    assert top.rank(usage, 3) == [("php", 2, 30), ("db", 1, 25), ("y", 1, 2)]


def test_a_busy_process_is_found():
    busy = subprocess.Popen(["sh", "-c", "while :; do :; done"])
    try:
        usage = dict(top._cpu(0.5))
    finally:
        busy.kill()
        busy.wait()
    assert max(usage.values()) > 1


def test_memory_lines_are_readable():
    lines = top.top_processes("memory")
    assert 1 <= len(lines) <= 3 and all(" — " in x and x.endswith("B") for x in lines)


def test_swap_is_read_from_proc(tmp_path):
    for pid, text in {"1": "Name:\tredis server\nVmSwap:\t 2048 kB\n", "2": "Name:\tkthread\n",
                      "self": "Name:\tx\nVmSwap:\t 9 kB\n"}.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "status").write_text(text)
    assert top._swap(tmp_path) == [("redis server", 2048 * 1024)]


def test_other_kinds_have_no_processes(monkeypatch):
    monkeypatch.setattr(psutil, "process_iter", lambda *a: pytest.fail("not needed"))
    for kind in ("disk", "http", "docker", ""):
        assert top.top_processes(kind) == []
