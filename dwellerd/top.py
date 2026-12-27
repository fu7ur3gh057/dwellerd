"""Who is using it: the processes behind a cpu, load, memory or swap alert.

Run only when an alert is about to go out, never on every tick. Processes
are grouped by name, so twenty php-fpm workers are one line. Command lines
are deliberately not read: they can contain passwords.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from pathlib import Path

import psutil

KINDS = {"cpu": "cpu", "load": "cpu", "memory": "memory", "swap": "swap"}
_SAMPLE = 1.0               # seconds over which cpu usage is measured
_VMSWAP = re.compile(r"^VmSwap:\s+(\d+) kB", re.M)


def _size(n: float) -> str:
    return f"{n / 1024 ** 3:.1f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} MB"


def _cpu(sample: float) -> list[tuple[str, float]]:
    """Share of the whole host, so the numbers add up to the alert's."""
    procs = []
    for proc in psutil.process_iter(["name"]):
        try:
            proc.cpu_percent(None)
            procs.append(proc)
        except psutil.Error:
            continue
    time.sleep(sample)
    cores = psutil.cpu_count() or 1
    out = []
    for proc in procs:
        try:
            out.append((proc.info["name"] or "?", proc.cpu_percent(None) / cores))
        except psutil.Error:            # it exited meanwhile
            continue
    return out


def _memory() -> list[tuple[str, float]]:
    return [
        (p.info["name"] or "?", p.info["memory_info"].rss)
        for p in psutil.process_iter(["name", "memory_info"])
        if p.info["memory_info"] is not None
    ]


def _swap(proc: Path = Path("/proc")) -> list[tuple[str, float]]:
    out = []
    for path in proc.glob("[0-9]*/status"):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        match = _VMSWAP.search(text)
        if match:
            name = text.split("\n", 1)[0].partition(":")[2].strip()
            out.append((name or "?", int(match.group(1)) * 1024))
    return out


def rank(usage: list[tuple[str, float]], limit: int = 3) -> list[tuple[str, int, float]]:
    """(name, processes, total), biggest first."""
    totals: dict[str, list[float]] = defaultdict(list)
    for name, value in usage:
        totals[name].append(value)
    rows = [(name, len(v), sum(v)) for name, v in totals.items()]
    return sorted((r for r in rows if r[2] > 0), key=lambda r: -r[2])[:limit]


def top_processes(kind: str, limit: int = 3, sample: float = _SAMPLE) -> list[str]:
    """Lines like "php-fpm ×20 — 41%", or [] for a kind without processes."""
    what = KINDS.get(kind)
    if what is None:
        return []
    usage = _cpu(sample) if what == "cpu" else _memory() if what == "memory" else _swap()
    lines = []
    for name, count, total in rank(usage, limit):
        if what == "cpu":
            if total < 1:
                continue
            value = f"{total:.0f}%"
        else:
            value = _size(total)
        lines.append(f"{name}{f' ×{count}' if count > 1 else ''} — {value}")
    return lines
