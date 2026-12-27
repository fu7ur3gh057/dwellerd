"""Check registry — turns a parsed config into a list of live check objects."""
from __future__ import annotations

from urllib.parse import urlsplit

from ..config import Config
from .base import Check, Result, by_threshold
from .capacity import DiskForecastCheck, InodeCheck
from .cert import CertCheck, split_host
from .docker import DockerCheck
from .host import CpuCheck, DiskCheck, LoadCheck, MemoryCheck, SwapCheck
from .service import HttpCheck, SystemdCheck

__all__ = [
    "Check", "Result", "by_threshold",
    "CpuCheck", "MemoryCheck", "SwapCheck", "LoadCheck", "DiskCheck",
    "HttpCheck", "SystemdCheck", "DockerCheck",
    "InodeCheck", "DiskForecastCheck", "CertCheck",
    "build_checks",
]


def _disk_name(path: str) -> str:
    """`/` -> disk-root, `/var/lib` -> disk-var-lib. Stable across restarts
    because it is derived from the path, and the name is the key the
    transition state is stored under."""
    slug = path.strip("/").replace("/", "-") or "root"
    return f"disk-{slug}"


# These change over hours, not seconds.
_CERT_INTERVAL = 3600.0
_FORECAST_INTERVAL = 600.0


def _cert_targets(cfg: Config) -> list[tuple[str, int]]:
    """Every https endpoint being probed, plus the hosts listed by hand."""
    targets = []
    for http in cfg.checks.http:
        try:
            url = urlsplit(http.url)
            if url.scheme == "https" and url.hostname:
                targets.append((url.hostname, url.port or 443))
        except ValueError:
            continue
    for host in cfg.checks.certs.hosts:
        try:
            targets.append(split_host(host))
        except ValueError:
            continue
    return list(dict.fromkeys(targets))


def build_checks(cfg: Config, storage=None) -> list:
    """Instantiate every check the config asks for. Order is the order they
    appear in the periodic report. The disk forecast needs history, so it
    exists only when there is a `storage` to keep it in."""
    c = cfg.checks
    interval = c.interval
    checks: list = []

    if c.cpu.enabled:
        checks.append(CpuCheck("cpu", interval, c.cpu.warn, c.cpu.crit))
    if c.memory.enabled:
        checks.append(MemoryCheck("memory", interval, c.memory.warn, c.memory.crit))
    if c.swap.enabled:
        checks.append(SwapCheck("swap", interval, c.swap.warn, c.swap.crit))
    if c.load.enabled:
        checks.append(LoadCheck("load", interval, c.load.warn, c.load.crit))

    for disk in c.disks:
        checks.append(
            DiskCheck(_disk_name(disk.path), interval, disk.path, disk.warn, disk.crit)
        )

    for disk in c.disks:
        slug = _disk_name(disk.path).removeprefix("disk-")
        if c.inodes.enabled:
            checks.append(InodeCheck(
                f"inodes-{slug}", interval, disk.path, c.inodes.warn, c.inodes.crit,
            ))
        if storage is not None and c.disk_forecast > 0:
            checks.append(DiskForecastCheck(
                f"disk-forecast-{slug}", _FORECAST_INTERVAL, disk.path,
                c.disk_forecast, storage,
            ))

    for http in c.http:
        checks.append(
            HttpCheck(
                f"http-{http.name}", interval, http.url,
                expect_status=http.expect_status, timeout=http.timeout,
                proxy=cfg.telegram.proxy,
            )
        )

    if c.certs.enabled:
        for host, port in _cert_targets(cfg):
            checks.append(CertCheck(
                f"cert-{host}" + ("" if port == 443 else f":{port}"),
                _CERT_INTERVAL, host, port, c.certs.warn_days, c.certs.crit_days,
            ))

    for unit in c.systemd:
        # Strip the suffix for the display name; systemctl accepts either.
        checks.append(SystemdCheck(f"unit-{unit.removesuffix('.service')}", interval, unit))

    if c.docker.enabled:
        checks.append(
            DockerCheck("docker", interval,
                        containers=c.docker.containers, compose=c.docker.compose)
        )

    return checks
