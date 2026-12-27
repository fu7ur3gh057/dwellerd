"""Two ways a disk runs out that its fill percentage does not show: no free
inodes, and a steady growth that will fill it in a day or two."""
from __future__ import annotations

import asyncio
import os
import time

from .base import Result, by_threshold

WINDOW = 24 * 3600.0        # history the forecast looks at
MIN_WINDOW = 6 * 3600.0     # and the least it needs before saying anything


class InodeCheck:
    kind = "inode"

    def __init__(
        self, name: str, interval: float, path: str, warn: float, crit: float,
    ) -> None:
        self.name, self.interval, self.path = name, interval, path
        self.warn, self.crit = float(warn), float(crit)

    async def run_multi(self) -> list[tuple[str, Result]]:
        try:
            st = os.statvfs(self.path)
        except OSError:
            return []                   # the disk check reports that
        if not st.f_files:              # btrfs and friends have no fixed number
            return [(self.name, Result(
                level="ok", kind="inode", detail=f"inodes {self.path}: no limit",
                metrics={"path": self.path, "value": 0.0},
            ))]
        used = st.f_files - st.f_ffree
        pct = used / max(1, used + st.f_favail) * 100
        return [(self.name, by_threshold(
            pct=pct, warn=self.warn, crit=self.crit, kind="inode",
            label=f"inodes {self.path}",
            extra={"path": self.path, "free": st.f_favail},
        ))]


def growth_rate(samples: list[tuple[float, float]]) -> float | None:
    """Bytes per second the disk is steadily growing by, or None if there is
    not enough history.

    The window is cut into quarters and the second-lowest quarter counts. A
    single big copy or a nightly backup raises one or two quarters and is
    ignored; growth has to go on through most of the window.
    """
    if len(samples) < 5:
        return None
    start, end = samples[0][0], samples[-1][0]
    if end - start < MIN_WINDOW:
        return None
    quarter = (end - start) / 4
    points = []
    for i in range(5):
        at = start + i * quarter
        nearest = min(samples, key=lambda s: abs(s[0] - at))
        if abs(nearest[0] - at) > quarter / 3:
            return None                 # a hole in the history
        points.append(nearest)
    rates = sorted(
        (b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(points, points[1:])
    )
    return rates[1]


class DiskForecastCheck:
    """Warns when a disk will be full within `horizon` hours."""
    kind = "forecast"

    def __init__(
        self, name: str, interval: float, path: str, horizon: float, storage,
    ) -> None:
        self.name, self.interval, self.path = name, interval, path
        self.horizon = float(horizon)
        self.storage = storage

    def _measure(self) -> tuple[float, float]:
        st = os.statvfs(self.path)
        return (st.f_blocks - st.f_bfree) * st.f_frsize, st.f_bavail * st.f_frsize

    async def run_multi(self) -> list[tuple[str, Result]]:
        try:
            used, free = self._measure()
        except OSError:
            return []
        now = time.time()
        samples = await asyncio.to_thread(
            self.storage.add_sample, self.name, now, used, now - WINDOW,
        )
        rate = growth_rate(samples)
        if rate is None:
            return []
        hours = free / rate / 3600 if rate > 0 else float("inf")
        metrics = {"path": self.path, "free_gb": free / 1024 ** 3,
                   "per_day_gb": max(0.0, rate) * 86400 / 1024 ** 3, "hours": hours}
        # Expressed as "higher is worse", so the alert gate's hysteresis
        # works on it like on any other threshold.
        urgency = self.horizon / max(hours, 0.01)
        ladder = (urgency, 1.0, float("inf"))
        if urgency < 1:
            return [(self.name, Result(
                level="ok", kind="forecast", metrics=metrics, ladder=ladder,
                detail=f"disk {self.path} is not about to fill up",
            ))]
        return [(self.name, Result(
            level="warn", kind="forecast", metrics=metrics, ladder=ladder,
            detail=f"disk {self.path} will be full in about {hours:.0f}h "
                   f"(+{metrics['per_day_gb']:.1f} GB/day)",
        ))]
