"""What the charts and the daily summaries are made of: readings, problems and
error counts from the database, turned into pictures and captions.

The drawing itself (`charts.py`) runs in a process of its own. It needs tens of
megabytes for a second or two, and the daemon should neither keep them nor
stand still meanwhile. Without a picture everything still goes out as text.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .duration import parse_duration
from .i18n import fmt_duration, normalize_lang
from .notify.telegram import esc, trunc

log = logging.getLogger(__name__)

DAY = 86400.0
DOWNTIME = "dwellerd"           # the alert name a gap in monitoring is kept under
_GB = 1024 ** 3
_DRAW_TIMEOUT = 60.0
_CAPTION = 1000                 # Telegram allows 1024 characters under a picture
_MAX_PANELS = 6
_MIN_PERIOD, _MAX_PERIOD = 3600.0, 31 * DAY
_CERT_SOON = 30                 # days
# A problem nobody has looked at for this long belongs to a check that is gone.
_STALE = 3 * 3600.0
_KINDS = ("cpu", "memory", "swap", "load", "disk")
_SUMMARY_KINDS = ("cpu", "memory", "disk")
_STEPS = (300, 600, 1800, 3600, 10800, 21600, 43200, 86400)
_ICON = {"warn": "🟡", "crit": "🔴"}

_WORDS = {
    "cpu": "cpu", "цпу": "cpu", "процессор": "cpu",
    "memory": "memory", "mem": "memory", "ram": "memory", "память": "memory",
    "disk": "disk", "disks": "disk", "диск": "disk", "диски": "disk",
    "load": "load", "swap": "swap",
    "errors": "errors", "logs": "errors", "ошибки": "errors", "логи": "errors",
}

_TEXT = {
    "en": {
        "cpu": "CPU", "memory": "Memory", "swap": "Swap", "load": "Load per core",
        "disk": "Disk {path}", "hours": "{n} h", "days": "{n} d",
        "until": "last {period} · until {at}",
        "morning": "morning summary", "evening": "evening summary", "day": "summary",
        "problems": "Problems: {n}", "calm": "✅ No problems in the last 24 hours",
        "downtime": "Dwellerd was not running", "ongoing": "still going",
        "ongoing_for": "still going, {dur}", "more": "…and {n} more: /history",
        "growth": "{delta:+.0f}% a day", "free": "{gb:.0f} GB free",
        "cert": "{host}: certificate expires in {days} d",
        "errors": "error lines in the logs: {n}", "loudest": "mostly {source}",
        "muted": "🔕 Active mutes: {n} (/mute)",
        "log_errors": "errors in the logs", "per": "lines per {step}",
        "no_errors": "No errors in the logs for the last {period}.",
        "failed": "Could not draw the chart, see the service log.",
        "usage": "Usage: <code>/graph</code>, <code>/graph cpu 7d</code>, "
                 "<code>/graph errors</code>\nThere is: {names}",
    },
    "ru": {
        "cpu": "CPU", "memory": "Память", "swap": "Swap", "load": "Load на ядро",
        "disk": "Диск {path}", "hours": "{n} ч", "days": "{n} д",
        "until": "последние {period} · до {at}",
        "morning": "утренняя сводка", "evening": "вечерняя сводка", "day": "сводка",
        "problems": "Проблемы: {n}", "calm": "✅ За сутки проблем не было",
        "downtime": "Dwellerd не работал", "ongoing": "ещё идёт",
        "ongoing_for": "ещё идёт, {dur}", "more": "…и ещё {n}: /history",
        "growth": "{delta:+.0f}% за сутки", "free": "свободно {gb:.0f} ГБ",
        "cert": "{host}: сертификат истекает через {days} д",
        "errors": "ошибок в логах: {n}", "loudest": "больше всего от {source}",
        "muted": "🔕 Активных заглушек: {n} (/mute)",
        "log_errors": "ошибки в логах", "per": "строк за {step}",
        "no_errors": "За последние {period} ошибок в логах не было.",
        "failed": "Не удалось нарисовать график, подробности в логе сервиса.",
        "usage": "Использование: <code>/graph</code>, <code>/graph cpu 7d</code>, "
                 "<code>/graph errors</code>\nЕсть: {names}",
    },
}


@dataclass
class Picture:
    """A picture with its caption, and the text to send if there is none."""
    png: bytes | None
    caption: str
    text: str = ""

    def __post_init__(self) -> None:
        self.text = self.text or self.caption


@dataclass
class Episode:
    """One problem from its alert to its recovery."""
    name: str
    level: str
    detail: str
    start: float
    end: float
    ongoing: bool = False


# ── drawing ──────────────────────────────────────────────────────────────


async def draw(spec: dict) -> bytes | None:
    """The PNG for a chart description, or None if it could not be drawn."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "dwellerd.charts",
            cwd=Path(__file__).resolve().parent.parent,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(
            proc.communicate(json.dumps(spec).encode()), timeout=_DRAW_TIMEOUT,
        )
    except Exception as e:
        log.error("drawing a chart failed: %s", type(e).__name__)
        return None
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0 or not out.startswith(b"\x89PNG"):
        log.error("drawing a chart failed: %s", trunc(err.decode("utf-8", "replace")[-500:], 500))
        return None
    return out


# ── pure parts ───────────────────────────────────────────────────────────


def metric_value(result) -> float | None:
    """The number worth keeping from a check result, if it has one."""
    if result.kind in _KINDS and result.ladder is not None:
        return float(result.ladder[0])
    if result.kind == "cert" and "days" in result.metrics:
        return float(result.metrics["days"])
    return None


def last_slot(times: list[int], now: float) -> float:
    """The latest of the daily `times` (minutes since midnight, local) that
    is not after `now`."""
    t = time.localtime(now)
    slots = [
        time.mktime((t.tm_year, t.tm_mon, t.tm_mday + day, m // 60, m % 60, 0, 0, 0, -1))
        for day in (-1, 0) for m in times
    ]
    return max(s for s in slots if s <= now)


def episodes(alerts: list[dict], states: list[dict], start: float, now: float) -> list[Episode]:
    """Problems that touch the window from `start` to `now`, oldest first.
    `alerts` are announced changes, oldest first."""
    open_: dict[str, Episode] = {}
    done: list[Episode] = []
    for a in alerts:
        current = open_.get(a["name"])
        if a["level"] == "ok":
            if current is not None:
                current.end = a["ts"]
                done.append(open_.pop(a["name"]))
        elif current is None:
            open_[a["name"]] = Episode(a["name"], a["level"], a["detail"], a["ts"], now, True)
        elif a["level"] == "crit":          # it got worse: same problem
            current.level, current.detail = "crit", a["detail"]
    for e in done:
        e.ongoing = False
    seen = {s["name"]: s for s in states}
    for e in open_.values():
        state = seen.get(e.name)
        if state is None:
            continue                        # nothing says it still exists
        fine = (state.get("confirmed") or state["level"]) == "ok"
        if fine or now - state["last_run"] > _STALE:
            e.ongoing, e.end = False, max(e.start, min(now, state["last_run"]))
        done.append(e)
    return sorted((e for e in done if e.end >= start), key=lambda e: e.start)


# ── the host's history ───────────────────────────────────────────────────


class History:
    def __init__(self, cfg, storage, checks) -> None:
        self.cfg = cfg
        self.storage = storage
        self.checks = list(checks)
        self.lang = normalize_lang(cfg.telegram.lang)
        self.t = _TEXT[self.lang]
        self.host = cfg.hostname or "dwellerd"

    # -- helpers

    def _period(self, seconds: float) -> str:
        if seconds % DAY == 0 and seconds > DAY:
            return self.t["days"].format(n=int(seconds // DAY))
        if seconds % 3600 == 0 and seconds <= 2 * DAY:
            return self.t["hours"].format(n=int(seconds // 3600))
        return fmt_duration(seconds, self.lang)

    def _subtitle(self, seconds: float, now: float) -> str:
        return self.t["until"].format(
            period=self._period(seconds), at=time.strftime("%d.%m %H:%M", time.localtime(now)))

    def _measured(self, kinds) -> list:
        """Configured checks that leave readings, in the order of `kinds`."""
        found = [c for c in self.checks if getattr(c, "kind", "") in kinds]
        return sorted(found, key=lambda c: kinds.index(c.kind))

    def _title(self, check) -> str:
        return self.t[check.kind].format(path=getattr(check, "path", ""))

    def _problem_name(self, e: Episode) -> str:
        if e.name == DOWNTIME:
            return self.t["downtime"]
        # "cpu — CPU 93.0% >= 90%" says it twice.
        return e.detail if e.name in ("cpu", "memory", "swap", "load") \
            else f"{e.name} — {e.detail}"

    async def _episodes(self, start: float, now: float) -> list[Episode]:
        # From the beginning: a problem may have started long before.
        rows = await asyncio.to_thread(self.storage.alerts_since, 0.0, 5000)
        states = await asyncio.to_thread(self.storage.all_states)
        return episodes(rows[::-1], states, start, now)

    # -- pictures

    async def _host_picture(
        self, title: str, checks: list, seconds: float, now: float, found: list[Episode],
    ) -> bytes | None:
        panels = []
        for check in checks[:_MAX_PANELS]:
            points = await asyncio.to_thread(
                self.storage.metric_points, check.name, now - seconds, now, seconds / 480)
            percent = check.kind != "load"
            panels.append({
                "title": self._title(check), "points": points, "limit": check.crit,
                "unit": "%" if percent else "", "top": 100.0 if percent else None,
            })
        return await draw({
            "kind": "host", "title": title, "subtitle": self._subtitle(seconds, now),
            "start": now - seconds, "end": now, "panels": panels, "lang": self.lang,
            "problems": [
                {"name": trunc(self._problem_name(e), 200), "start": e.start, "end": e.end,
                 "duration": self.t["ongoing"] if e.ongoing
                 else fmt_duration(e.end - e.start, self.lang)}
                for e in found
            ],
        })

    async def _errors_picture(self, seconds: float, now: float) -> tuple[bytes | None, int]:
        step = next((s for s in _STEPS if seconds / s <= 32), _STEPS[-1])
        offset = time.localtime(now).tm_gmtoff
        end = ((now + offset) // step + 1) * step - offset      # the column in progress
        n = max(2, round(seconds / step))
        start = end - n * step
        found = await asyncio.to_thread(self.storage.log_counts, start, step)
        total = sum(found.values())
        if not total:
            return None, 0
        png = await draw({
            "kind": "errors", "title": f"{self.host} · {self.t['log_errors']}",
            "subtitle": f"{self._subtitle(seconds, now)} · "
                        f"{self.t['per'].format(step=self._step(step))}",
            "counts": [(start + i * step, found.get(i, 0)) for i in range(n)], "step": step,
        })
        return png, total

    def _step(self, step: int) -> str:
        return self._period(step) if step >= 3600 else fmt_duration(step, self.lang)

    async def errors(self, seconds: float = DAY) -> bytes | None:
        """The picture for the error digest, None when there is nothing on it."""
        if not self.cfg.report.charts:
            return None
        return (await self._errors_picture(seconds, time.time()))[0]

    # -- the summary

    async def summary(self, now: float | None = None) -> Picture:
        t = self.t
        now = time.time() if now is None else now
        hour = time.localtime(now).tm_hour
        icon, part = ("🌅", "morning") if 4 <= hour < 12 else \
                     ("🌙", "evening") if hour >= 17 else ("🗓", "day")
        title = f"{self.host} · {t[part]}"
        found = await self._episodes(now - DAY, now)

        tail = await self._disk_lines(now) + await self._cert_lines(now)
        total = await asyncio.to_thread(self.storage.log_count_since, now - DAY)
        if total and self.cfg.logs.enabled:
            top = await asyncio.to_thread(self.storage.log_top_source, now - DAY)
            tail.append(f"📜 {t['errors'].format(n=total)}, {t['loudest'].format(source=esc(trunc(top, 60)))}")
        mutes = await asyncio.to_thread(self.storage.active_mutes)
        if mutes:
            tail.append(t["muted"].format(n=len(mutes)))

        head = f"{icon} <b>{esc(trunc(title, 120))}</b>\n\n"
        end = "\n\n" + "\n".join(self._fit(tail, 400)) if tail else ""
        body = self._problem_lines(found, _CAPTION - len(head) - len(end))
        caption = head + body + end

        facts = []
        for check in self._measured(("cpu", "memory")):
            last = await asyncio.to_thread(self.storage.metric_last, check.name, now - 3600, now)
            if last is not None:
                facts.append(f"{self._title(check)} {last[1]:.0f}%")
        text = f"{head}{' · '.join(facts)}\n\n{body}{end}" if facts else caption
        png = None
        if self.cfg.report.charts:
            png = await self._host_picture(
                title, self._measured(_SUMMARY_KINDS), DAY, now, found)
        return Picture(png, caption, text)

    @staticmethod
    def _fit(lines: list[str], budget: int) -> list[str]:
        """The first lines that fit, whole: a cut one could break a tag."""
        out = []
        for line in lines:
            budget -= len(line) + 1
            if budget < 0:
                break
            out.append(line)
        return out

    def _problem_lines(self, found: list[Episode], budget: int) -> str:
        t = self.t
        if not found:
            return t["calm"]
        head = f"<b>{t['problems'].format(n=len(found))}</b>"
        # What is still broken comes first, then the latest.
        order = sorted(found, key=lambda e: (not e.ongoing, -e.start))
        lines = []
        for e in order:
            dur = fmt_duration(e.end - e.start, self.lang)
            clock = time.strftime("%d.%m %H:%M", time.localtime(e.start))
            lines.append(
                f"{_ICON.get(e.level, '⚠️') if e.ongoing else '•'} {clock} "
                f"{esc(trunc(self._problem_name(e), 80))} "
                f"({t['ongoing_for'].format(dur=dur) if e.ongoing else dur})")
        shown = self._fit(lines[:8], budget - len(head) - 40)
        if len(shown) < len(lines):
            shown.append(t["more"].format(n=len(lines) - len(shown)))
        return "\n".join([head, *shown])

    async def _disk_lines(self, now: float) -> list[str]:
        lines = []
        for check in self._measured(("disk",)):
            try:
                usage = await asyncio.to_thread(shutil.disk_usage, check.path)
            except OSError:
                continue
            pct = usage.used / usage.total * 100
            parts = [f"💾 {esc(trunc(self._title(check), 60))} {pct:.0f}%"]
            before = await asyncio.to_thread(
                self.storage.metric_near, check.name, now - DAY, 2 * 3600.0)
            if before is not None and abs(pct - before) >= 0.5:
                parts.append(self.t["growth"].format(delta=pct - before))
            parts.append(self.t["free"].format(gb=usage.free / _GB))
            lines.append(" · ".join(parts))
        return lines

    async def _cert_lines(self, now: float) -> list[str]:
        lines = []
        for check in self._measured(("cert",)):
            last = await asyncio.to_thread(self.storage.metric_last, check.name, now - 2 * DAY, now)
            if last is not None and last[1] <= _CERT_SOON:
                lines.append("🔐 " + self.t["cert"].format(
                    host=esc(trunc(check.host, 80)), days=max(0, int(last[1]))))
        return lines

    # -- /graph

    async def graph(self, args: list[str]) -> Picture:
        t = self.t
        seconds, wanted = DAY, []
        for arg in args:
            try:
                seconds = min(_MAX_PERIOD, max(_MIN_PERIOD, parse_duration(arg)))
            except ValueError:
                wanted.append(arg)
        measured = self._measured(_KINDS)
        word = " ".join(wanted)
        what = _WORDS.get(word.lower(), "")
        now = time.time()

        if what == "errors":
            png, total = await self._errors_picture(seconds, now)
            title = f"📈 <b>{esc(self.host)} · {t['log_errors']}</b>"
            if not total:
                return Picture(None, f"{title}\n{t['no_errors'].format(period=self._period(seconds))}")
            return Picture(png, title, f"{title}\n{t['failed']}")

        if not word:
            checks = self._measured(_SUMMARY_KINDS)
        else:
            checks = [c for c in measured if c.kind == what
                      or word.lower() == c.name.lower() or word == getattr(c, "path", None)]
        if not checks:
            names = [*dict.fromkeys(c.kind for c in measured), "errors"]
            return Picture(None, t["usage"].format(
                names=", ".join(f"<code>{esc(n)}</code>" for n in names)))
        title = self.host
        if word:
            title += " · " + (self._title(checks[0]) if len(checks) == 1
                              else t["disk"].format(path="").strip())
        png = await self._host_picture(
            title, checks, seconds, now, await self._episodes(now - seconds, now))
        caption = f"📈 <b>{esc(trunc(title, 200))}</b> · {self._period(seconds)}"
        return Picture(png, caption, f"{caption}\n{t['failed']}")


def plain(html: str) -> str:
    """For a terminal: the same words without the markup."""
    text = re.sub(r"<[^>]+>", "", html)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
