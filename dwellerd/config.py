"""YAML config -> dataclasses.

One file is the whole configuration. There is no database of settings, no
runtime editing, no "the DB is the source of truth now" surprise: you edit
the YAML and restart the unit. Everything has a default, so a config with
nothing but a bot token and a chat id is a valid config.

Path priority: $DWELLERD_CONFIG, then /etc/dwellerd/config.yaml, then
./config.yaml next to the checkout (dev mode).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SYSTEM_CONFIG = Path("/etc/dwellerd/config.yaml")
DEV_CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


def config_path() -> Path:
    """Where the config lives, honouring the env override."""
    env = os.environ.get("DWELLERD_CONFIG")
    if env:
        return Path(env)
    if SYSTEM_CONFIG.exists():
        return SYSTEM_CONFIG
    return DEV_CONFIG


def default_data_dir() -> Path:
    """State dir that matches whichever config we are running from."""
    if config_path() == SYSTEM_CONFIG:
        return Path("/var/lib/dwellerd")
    return DEV_CONFIG.parent / "data"


# ── config sections ──────────────────────────────────────────────────────


@dataclass
class TelegramConfig:
    bot_token: str = ""
    chat_id: str = ""
    topic: int = 0              # a topic of that group; 0 = the chat itself
    lang: str = "en"
    proxy: str = ""
    # Buttons under alerts and the /mute /ack commands. Needs the daemon to
    # poll Telegram for replies; false keeps it push-only.
    interactive: bool = True
    # Telegram user ids allowed to press buttons and send commands. Empty =
    # anyone in the configured chat, which is right for a private chat and a
    # small team group, and wrong for a big one.
    admins: list[str] = field(default_factory=list)

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)


@dataclass
class ThresholdConfig:
    """A percentage check: on when enabled, warns at `warn`, crits at `crit`."""
    enabled: bool = True
    warn: float = 80.0
    crit: float = 90.0


@dataclass
class DiskConfig:
    path: str = "/"
    warn: float = 80.0
    crit: float = 90.0


@dataclass
class HttpConfig:
    name: str = ""
    url: str = ""
    expect_status: int = 200
    timeout: float = 10.0


@dataclass
class DockerConfig:
    """Container-state watching.

    `containers` empty means "every container docker knows about" — the
    common case on a box where everything in compose is supposed to be up.
    Naming containers explicitly also lets us alert on one that vanished
    entirely, which a bare `docker ps` cannot tell you.
    """
    enabled: bool = False
    containers: list[str] = field(default_factory=list)
    compose: list[str] = field(default_factory=list)


@dataclass
class CertsConfig:
    """TLS expiry, for every https:// probe and for `hosts`."""
    enabled: bool = True
    warn_days: float = 14.0
    crit_days: float = 3.0
    hosts: list[str] = field(default_factory=list)      # "host" or "host:port"


@dataclass
class HeartbeatConfig:
    """An address to call while alive. The service behind it notices when
    the calls stop, which a dead host cannot report itself."""
    url: str = ""
    interval: float = 60.0


@dataclass
class QuietHours:
    """A daily window (local time) in which only `crit` alerts make a sound.
    Everything else is still delivered, just without a notification."""
    start: int = 0              # minutes since midnight
    end: int = 0

    def contains(self, minute: int) -> bool:
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= minute < self.end
        return minute >= self.start or minute < self.end     # wraps midnight


@dataclass
class AlertsConfig:
    """How raw check results become messages."""
    confirm: int = 2                # consecutive observations before a change counts
    hysteresis: float = 5.0         # % below a threshold before it counts as recovered
    remind_after: float = 21600.0   # re-announce a crit that lasts this long (0 = off)
    group_window: float = 5.0       # seconds to collect simultaneous alerts (0 = off)
    quiet: QuietHours | None = None


@dataclass
class ChecksConfig:
    interval: float = 60.0
    cpu: ThresholdConfig = field(default_factory=ThresholdConfig)
    memory: ThresholdConfig = field(default_factory=ThresholdConfig)
    swap: ThresholdConfig = field(
        default_factory=lambda: ThresholdConfig(enabled=True, warn=50.0, crit=80.0)
    )
    load: ThresholdConfig = field(
        # Thresholds are load-per-core, so they hold on any core count.
        default_factory=lambda: ThresholdConfig(enabled=True, warn=2.0, crit=4.0)
    )
    disks: list[DiskConfig] = field(default_factory=lambda: [DiskConfig()])
    inodes: ThresholdConfig = field(default_factory=ThresholdConfig)
    disk_forecast: float = 48.0     # warn when full within this many hours (0 = off)
    http: list[HttpConfig] = field(default_factory=list)
    certs: CertsConfig = field(default_factory=CertsConfig)
    systemd: list[str] = field(default_factory=list)
    docker: DockerConfig = field(default_factory=DockerConfig)


@dataclass
class LogSourceConfig:
    type: str = "file"          # file | journal | docker | docker_container
    name: str = ""
    pattern: str = ".+"
    path: str = ""              # file
    unit: str = ""              # journal
    container: str = ""         # docker_container
    compose: str = ""           # docker (compose service)
    service: str = ""           # docker (compose service)


@dataclass
class LogsConfig:
    enabled: bool = True
    notify: bool = True         # false = capture + digest only, no instant alert
    level: str = "error"        # all | info | warn | error
    digest_interval: float = 3600.0
    retention_days: int = 14
    max_rows: int = 200_000
    sources: list[LogSourceConfig] = field(default_factory=list)


# What the wizard used to write. Nobody chose it, so it does not count as
# asking for a report every so often.
OLD_REPORT_INTERVAL = 10800.0


@dataclass
class ReportConfig:
    enabled: bool = True
    # Times of the daily summaries, minutes since midnight. Empty = send the
    # older text report every `interval` seconds instead.
    at: list[int] = field(default_factory=lambda: [9 * 60, 21 * 60])
    interval: float = OLD_REPORT_INTERVAL
    charts: bool = True         # pictures with the summaries and the error digest
    disks: list[str] = field(default_factory=lambda: ["/"])
    interfaces: list[str] = field(default_factory=list)


@dataclass
class Config:
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    hostname: str = ""
    checks: ChecksConfig = field(default_factory=ChecksConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    logs: LogsConfig = field(default_factory=LogsConfig)
    report: ReportConfig = field(default_factory=ReportConfig)
    heartbeat: HeartbeatConfig = field(default_factory=HeartbeatConfig)
    db_path: str = ""
    source_path: Path | None = None

    @property
    def db(self) -> Path:
        if self.db_path:
            return Path(self.db_path)
        return default_data_dir() / "dwellerd.sqlite"


# ── parsing ──────────────────────────────────────────────────────────────


def _f(d: dict, key: str, default):
    """Fetch with a default that also survives an explicit YAML `null`."""
    value = d.get(key, default)
    return default if value is None else value


def _threshold(raw, fallback: ThresholdConfig) -> ThresholdConfig:
    if raw is None:
        return fallback
    if isinstance(raw, bool):          # `cpu: false` disables it outright
        return ThresholdConfig(enabled=raw, warn=fallback.warn, crit=fallback.crit)
    if not isinstance(raw, dict):
        return fallback
    return ThresholdConfig(
        enabled=bool(_f(raw, "enabled", True)),
        warn=float(_f(raw, "warn", fallback.warn)),
        crit=float(_f(raw, "crit", fallback.crit)),
    )


def _disks(raw) -> list[DiskConfig]:
    if not raw:
        return [DiskConfig()]
    out = []
    for item in raw:
        if isinstance(item, str):      # bare path shorthand: `- /var`
            out.append(DiskConfig(path=item))
        elif isinstance(item, dict):
            out.append(DiskConfig(
                path=str(_f(item, "path", "/")),
                warn=float(_f(item, "warn", 80.0)),
                crit=float(_f(item, "crit", 90.0)),
            ))
    return out or [DiskConfig()]


def _https(raw) -> list[HttpConfig]:
    out = []
    for item in raw or []:
        if isinstance(item, str):
            out.append(HttpConfig(name=item, url=item))
        elif isinstance(item, dict):
            url = str(_f(item, "url", ""))
            if not url:
                continue
            out.append(HttpConfig(
                name=str(_f(item, "name", "")) or url,
                url=url,
                expect_status=int(_f(item, "expect_status", 200)),
                timeout=float(_f(item, "timeout", 10.0)),
            ))
    return out


def _certs(raw) -> CertsConfig:
    d = CertsConfig()
    if isinstance(raw, bool):
        return CertsConfig(enabled=raw)
    if not isinstance(raw, dict):
        return d
    return CertsConfig(
        enabled=bool(_f(raw, "enabled", True)),
        warn_days=float(_f(raw, "warn_days", d.warn_days)),
        crit_days=float(_f(raw, "crit_days", d.crit_days)),
        hosts=[str(h) for h in (_f(raw, "hosts", []) or [])],
    )


def _hours(raw, default: float) -> float:
    if raw is None or raw is True:
        return default
    return max(0.0, float(raw))         # `false` is 0, which is off


def _heartbeat(raw) -> HeartbeatConfig:
    if isinstance(raw, str):            # `heartbeat: https://...` shorthand
        return HeartbeatConfig(url=raw)
    if not isinstance(raw, dict):
        return HeartbeatConfig()
    return HeartbeatConfig(
        url=str(_f(raw, "url", "")),
        interval=max(10.0, float(_f(raw, "interval", 60.0))),
    )


def _log_sources(raw) -> list[LogSourceConfig]:
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        src = LogSourceConfig(
            type=str(_f(item, "type", "file")),
            name=str(_f(item, "name", "")),
            pattern=str(_f(item, "pattern", ".+")),
            path=str(_f(item, "path", "")),
            unit=str(_f(item, "unit", "")),
            container=str(_f(item, "container", "")),
            compose=str(_f(item, "compose", "")),
            service=str(_f(item, "service", "")),
        )
        if not src.name:
            # Name is the dedup scope and the label in Telegram — derive a
            # usable one rather than dropping the source.
            src.name = src.container or src.unit or src.service or src.path or src.type
        out.append(src)
    return out


_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_clock(value) -> int | None:
    """"23:00" -> minutes since midnight, or None if it is not a time.

    PyYAML reads an unquoted `23:00` as a base-60 integer (23*60 + 0), so
    an int in 0..1439 is already minutes-since-midnight and is accepted
    as-is. Quoting the value is still the safer thing to write.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value < 1440 else None
    m = _HHMM.match(str(value).strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _topic(raw) -> int:
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0                    # the group itself beats no messages at all


def _times(raw) -> list[int]:
    """`"09:00"` or a list of such times; what is not a time is left out."""
    if raw is None or isinstance(raw, bool):
        return []
    items = raw if isinstance(raw, list) else [raw]
    return sorted({m for m in map(parse_clock, items) if m is not None})


def _quiet(raw) -> QuietHours | None:
    if not isinstance(raw, dict):
        return None
    start, end = parse_clock(raw.get("start")), parse_clock(raw.get("end"))
    if start is None or end is None or start == end:
        return None
    return QuietHours(start=start, end=end)


def _alerts(raw) -> AlertsConfig:
    d = AlertsConfig()
    if not isinstance(raw, dict):
        return d
    return AlertsConfig(
        confirm=max(1, int(_f(raw, "confirm", d.confirm))),
        hysteresis=min(50.0, max(0.0, float(_f(raw, "hysteresis", d.hysteresis)))),
        remind_after=max(0.0, float(_f(raw, "remind_after", d.remind_after))),
        group_window=min(60.0, max(0.0, float(_f(raw, "group_window", d.group_window)))),
        quiet=_quiet(raw.get("quiet_hours")),
    )


def parse(raw: dict, source: Path | None = None) -> Config:
    raw = raw or {}
    cfg = Config(source_path=source)

    tg = _f(raw, "telegram", {}) or {}
    cfg.telegram = TelegramConfig(
        bot_token=str(_f(tg, "bot_token", "")),
        chat_id=str(_f(tg, "chat_id", "")),
        topic=_topic(tg.get("topic")),
        lang=str(_f(tg, "lang", "en")),
        proxy=str(_f(tg, "proxy", "")),
        interactive=bool(_f(tg, "interactive", True)),
        admins=[str(a) for a in (_f(tg, "admins", []) or [])],
    )

    cfg.hostname = str(_f(raw, "hostname", ""))
    cfg.db_path = str(_f(raw, "db_path", ""))

    ch = _f(raw, "checks", {}) or {}
    defaults = ChecksConfig()
    dk = _f(ch, "docker", {}) or {}
    cfg.checks = ChecksConfig(
        interval=float(_f(ch, "interval", 60.0)),
        cpu=_threshold(ch.get("cpu"), defaults.cpu),
        memory=_threshold(ch.get("memory"), defaults.memory),
        swap=_threshold(ch.get("swap"), defaults.swap),
        load=_threshold(ch.get("load"), defaults.load),
        disks=_disks(ch.get("disks")),
        inodes=_threshold(ch.get("inodes"), defaults.inodes),
        disk_forecast=_hours(ch.get("disk_forecast"), defaults.disk_forecast),
        http=_https(ch.get("http")),
        certs=_certs(ch.get("certs")),
        systemd=[str(u) for u in (_f(ch, "systemd", []) or [])],
        docker=DockerConfig(
            enabled=bool(_f(dk, "enabled", False)),
            containers=[str(c) for c in (_f(dk, "containers", []) or [])],
            compose=[str(c) for c in (_f(dk, "compose", []) or [])],
        ),
    )

    cfg.alerts = _alerts(raw.get("alerts"))
    cfg.heartbeat = _heartbeat(raw.get("heartbeat"))

    lg = _f(raw, "logs", {}) or {}
    cfg.logs = LogsConfig(
        enabled=bool(_f(lg, "enabled", True)),
        notify=bool(_f(lg, "notify", True)),
        level=str(_f(lg, "level", "error")),
        digest_interval=float(_f(lg, "digest_interval", 3600.0)),
        retention_days=int(_f(lg, "retention_days", 14)),
        max_rows=int(_f(lg, "max_rows", 200_000)),
        sources=_log_sources(lg.get("sources")),
    )

    rp = _f(raw, "report", {}) or {}
    every = float(_f(rp, "interval", OLD_REPORT_INTERVAL))
    at = _times(rp.get("at"))
    if not at and every == OLD_REPORT_INTERVAL:
        at = ReportConfig().at
    cfg.report = ReportConfig(
        enabled=bool(_f(rp, "enabled", True)),
        at=at,
        interval=every,
        charts=bool(_f(rp, "charts", True)),
        disks=[str(d) for d in (_f(rp, "disks", []) or [])]
              or [d.path for d in cfg.checks.disks],
        interfaces=[str(i) for i in (_f(rp, "interfaces", []) or [])],
    )
    return cfg


def read_raw(path: Path | None = None) -> tuple[dict, Path]:
    """The YAML as a plain dict, plus the path it came from."""
    path = path or config_path()
    if not path.exists():
        raise FileNotFoundError(
            f"config not found at {path} — run `dwellerd setup` (or `make setup`) first"
        )
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict):
        raise ValueError("the config must be a YAML mapping at the top level")
    return raw, path


def load(path: Path | None = None) -> Config:
    raw, path = read_raw(path)
    return parse(raw, source=path)
