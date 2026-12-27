"""What the read-only Telegram commands answer: /status, /top, /logs,
/history, /check and /graph, and the Logs and Check buttons.

Everything here only looks. `/logs` reads nothing but what the config
already watches: a name from the chat is matched against that list and never
reaches a command line as it was typed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time

import psutil

from . import __version__
from .checks.docker import _parse_json_lines, _run
from .duration import parse_duration
from .i18n import fmt_duration, normalize_lang, uptime
from .logs.processor import _LEVEL_PATTERNS
from .logs.redact import redact_secrets
from .notify.telegram import esc, trunc
from .report.sections import DockerSection
from .summary import History, Picture
from .top import top_processes

log = logging.getLogger(__name__)

_ICON = {"ok": "✅", "warn": "🟡", "crit": "🔴"}
_GB = 1024 ** 3
_BUDGET = 3500              # escaped characters; Telegram's limit is 4096
_CHECK_TIMEOUT = 30.0
_READ_TIMEOUT = 15.0
_READ_LINES = 500           # how far back /logs looks
_READ_BYTES = 512 * 1024
_SHOW_ERRORS, _SHOW_PLAIN = 15, 10
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_TEXT = {
    "en": {
        "ram": "RAM", "disk": "Disk", "free": "({gb:.0f} GB free)", "load": "Load", "uptime": "Uptime",
        "all_ok": "✅ All {n} checks are fine", "bad": "{n} of {total} checks are not fine:",
        "no_checks": "No check has run yet", "muted": "🔕 Active mutes: {n} (/mute)",
        "cpu": "CPU", "memory": "Memory", "containers": "Containers", "idle": "nothing notable",
        "logs_pick": "Whose logs? <code>/logs name</code>",
        "logs_none": "There are no log sources, containers or units to show logs of.",
        "logs_unknown": "I do not watch <code>{name}</code>.",
        "logs_many": "<code>{name}</code> matches several:",
        "logs_errors": "last errors", "logs_plain": "no errors in the last {n} lines, here is the end",
        "logs_empty": "The log is empty.", "logs_failed": "Cannot read the log",
        "history": "The last {period}", "history_none": "Nothing happened in the last {period}.",
        "earlier": "…and {n} earlier",
        "history_usage": "Usage: <code>/history 24h</code> (30m, 12h, 7d)",
        "check_ok": "✅ Checked just now: all {n} fine",
        "check_bad": "Checked just now: {bad} of {n} not fine", "check_none": "No checks configured",
        "check_gone": "There is nothing to check under <code>{name}</code> any more.",
        "check_failed": "the check itself failed", "more": "…and {n} more",
    },
    "ru": {
        "ram": "RAM", "disk": "Диск", "free": "(свободно {gb:.0f} ГБ)", "load": "Load", "uptime": "Аптайм",
        "all_ok": "✅ Все проверки в норме ({n})", "bad": "Не в порядке {n} из {total}:",
        "no_checks": "Проверки ещё не запускались", "muted": "🔕 Активных заглушек: {n} (/mute)",
        "cpu": "CPU", "memory": "Память", "containers": "Контейнеры", "idle": "ничего заметного",
        "logs_pick": "Чьи логи? <code>/logs имя</code>",
        "logs_none": "Нет ни источников логов, ни контейнеров, ни юнитов, чьи логи можно показать.",
        "logs_unknown": "Я не слежу за <code>{name}</code>.",
        "logs_many": "Под <code>{name}</code> подходят несколько:",
        "logs_errors": "последние ошибки",
        "logs_plain": "в последних {n} строках ошибок нет, вот конец лога",
        "logs_empty": "Лог пуст.", "logs_failed": "Не удалось прочитать лог",
        "history": "За последние {period}", "history_none": "За последние {period} ничего не случилось.",
        "earlier": "…и ещё {n} раньше",
        "history_usage": "Использование: <code>/history 24h</code> (30m, 12h, 7d)",
        "check_ok": "✅ Проверено сейчас: всё в норме ({n})",
        "check_bad": "Проверено сейчас: не в порядке {bad} из {n}",
        "check_none": "Проверки не настроены",
        "check_gone": "Под именем <code>{name}</code> проверять больше нечего.",
        "check_failed": "сама проверка не сработала", "more": "…и ещё {n}",
    },
}


def fit(lines: list[str], budget: int = _BUDGET) -> int:
    """How many of these finished lines fit into one message."""
    used = 0
    for i, line in enumerate(lines):
        used += len(line) + 1
        if used > budget:
            return i
    return len(lines)


async def _output(*argv: str) -> tuple[int, str]:
    """Run a log reader; stdout and stderr together, in order."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as e:
        return 127, str(e)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=_READ_TIMEOUT)
    except asyncio.TimeoutError:
        return 124, f"{argv[0]}: no answer in {_READ_TIMEOUT:.0f}s"
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode or 0, out.decode("utf-8", "replace")


def _tail(path: str) -> str:
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - _READ_BYTES))
        data = f.read(_READ_BYTES).decode("utf-8", "replace")
    # The first line is probably cut in half.
    return data.partition("\n")[2] if size > _READ_BYTES else data


class HostInfo:
    def __init__(self, cfg, storage, checks) -> None:
        self.cfg = cfg
        self.storage = storage
        self.checks = checks
        self.lang = normalize_lang(cfg.telegram.lang)
        self.t = _TEXT[self.lang]
        self.host = cfg.hostname or "dwellerd"
        self.past = History(cfg, storage, self.checks)

    def _title(self, icon: str, name: str = "") -> str:
        # Several hosts can answer in one group, so always say which one.
        parts = [p for p in (self.cfg.hostname or "dwellerd", name) if p]
        return f"{icon} <b>{esc(' · '.join(parts))}</b>"

    def _listing(self, lines: list[str]) -> list[str]:
        n = fit(lines)
        return lines[:n] + ([self.t["more"].format(n=len(lines) - n)] if n < len(lines) else [])

    # ── /status ──────────────────────────────────────────────────────────

    async def status(self, args: list[str]) -> str:
        t = self.t
        # In a worker thread, so it does not disturb the cpu check: psutil
        # remembers the previous reading per thread.
        cpu = await asyncio.to_thread(psutil.cpu_percent, 0.5)
        mem = psutil.virtual_memory()
        facts = [f"CPU {cpu:.0f}%", f"{t['ram']} {mem.percent:.0f}%"]
        for disk in self.cfg.checks.disks:
            try:
                usage = await asyncio.to_thread(shutil.disk_usage, disk.path)
            except OSError:
                continue
            facts.append(f"{t['disk']} {disk.path} {usage.used / usage.total * 100:.0f}% "
                         + t["free"].format(gb=usage.free / _GB))
        load = os.getloadavg()[0]
        facts.append(f"{t['load']} {load:.2f} ({load / (os.cpu_count() or 1):.2f}/core)")
        up = uptime()
        if up:
            facts.append(f"{t['uptime']} {fmt_duration(up, self.lang)}")

        states = await asyncio.to_thread(self.storage.all_states)
        bad = await asyncio.to_thread(self.storage.bad_checks)
        lines = [self._title("🖥"), *(esc(f) for f in facts), ""]
        if bad:
            now = time.time()
            lines.append(t["bad"].format(n=len(bad), total=len(states)))
            lines += self._listing([
                f"{_ICON.get(s.get('confirmed') or s['level'], '⚠️')} <code>{esc(s['name'])}</code> — "
                f"{esc(trunc(s['last_detail'], 140))} ({fmt_duration(now - s['since'], self.lang)})"
                for s in bad
            ])
        else:
            lines.append(t["all_ok"].format(n=len(states)) if states else t["no_checks"])
        mutes = await asyncio.to_thread(self.storage.active_mutes)
        if mutes:
            lines.append(t["muted"].format(n=len(mutes)))
        lines.append(f"\n<i>dwellerd {__version__}</i>")
        return "\n".join(lines)

    # ── /top ─────────────────────────────────────────────────────────────

    async def top(self, args: list[str]) -> str:
        t = self.t
        cpu, memory, containers = await asyncio.gather(
            asyncio.to_thread(top_processes, "cpu", 5),
            asyncio.to_thread(top_processes, "memory", 5),
            self._top_containers(),
        )
        blocks = [self._title("📈")]
        for name, rows in ((t["cpu"], cpu), (t["memory"], memory), (t["containers"], containers)):
            if rows is None:
                continue
            body = "\n".join(f"• {esc(trunc(r, 120))}" for r in rows) or t["idle"]
            blocks.append(f"<b>{name}</b>\n{body}")
        return "\n\n".join(blocks)

    async def _top_containers(self) -> list[str] | None:
        """None when docker is not watched or does not answer."""
        if not self.cfg.checks.docker.enabled:
            return None
        names = await self._containers(running=True)
        if not names:
            return None
        stats = await DockerSection._stats(names)

        def cpu(item) -> float:
            try:
                return float(item[1]["cpu"])
            except ValueError:
                return 0.0
        rows = sorted(stats.items(), key=cpu, reverse=True)[:5]
        return [f"{name} — cpu {s['cpu']}%, mem {s['mem']}" for name, s in rows] or None

    async def _containers(self, running: bool = False) -> list[str]:
        """Watched containers that exist right now."""
        code, out, _ = await _run(
            "docker", "ps", *([] if running else ["-a"]), "--format", "{{json .}}", timeout=15,
        )
        if code != 0:
            return []
        names = [(i.get("Names") or "").split(",")[0].strip() for i in _parse_json_lines(out)]
        wanted = self.cfg.checks.docker.containers
        return [n for n in names if n and (not wanted or n in wanted)]

    # ── /logs ────────────────────────────────────────────────────────────

    async def _log_targets(self) -> dict[str, tuple[str, ...]]:
        """name -> ("file", path) or the command that prints its log."""
        n = str(_READ_LINES)

        def journal(unit):
            return ("journalctl", "-u", unit, "-n", n, "-o", "cat", "--no-pager", "-q")
        targets: dict[str, tuple[str, ...]] = {}
        for s in self.cfg.logs.sources:
            if s.type == "file" and s.path:
                targets[s.name] = ("file", s.path)
            elif s.type == "journal" and s.unit:
                targets[s.name] = journal(s.unit)
            elif s.type == "docker_container" and s.container:
                targets[s.name] = ("docker", "logs", "--tail", n, "--", s.container)
            elif s.type == "docker" and s.compose and s.service:
                targets[s.name] = ("docker", "compose", "-f", s.compose, "logs", "--no-log-prefix",
                                   "--no-color", "--tail", n, "--", s.service)
        for unit in self.cfg.checks.systemd:
            targets.setdefault(unit.removesuffix(".service"), journal(unit))
        if self.cfg.checks.docker.enabled:
            for name in await self._containers():
                targets.setdefault(name, ("docker", "logs", "--tail", n, "--", name))
        return targets

    def _names(self, names) -> list[str]:
        return self._listing([f"• <code>{esc(name)}</code>" for name in sorted(names)])

    async def log_names(self) -> list[str]:
        return sorted(await self._log_targets())

    async def logs(self, args: list[str]) -> str:
        t = self.t
        targets = await self._log_targets()
        if not targets:
            return "\n".join([self._title("📜"), t["logs_none"]])
        wanted = " ".join(args)
        if not wanted:
            return "\n".join([self._title("📜"), t["logs_pick"], *self._names(targets)])
        # Alert names work too: "docker:app", "unit-nginx", "log:nginx".
        low = re.sub(r"^(docker:|unit-|log:)", "", wanted.lower())
        found = [x for x in targets if x.lower() in (wanted.lower(), low)] or \
                [x for x in targets if low in x.lower()]
        if len(found) != 1:
            text = t["logs_many"] if found else t["logs_unknown"]
            return "\n".join([
                self._title("📜"), text.format(name=esc(trunc(wanted, 80))),
                *self._names(found or targets),
            ])
        return await self._show_log(found[0], targets[found[0]])

    async def _show_log(self, name: str, target: tuple[str, ...]) -> str:
        t = self.t
        title = self._title("📜", name)
        if target[0] == "file":
            try:
                code, text = 0, await asyncio.to_thread(_tail, target[1])
            except OSError as e:
                code, text = 1, e.strerror or type(e).__name__
        else:
            code, text = await _output(*target)
        lines = [
            redact_secrets(_ANSI.sub("", line)).rstrip()
            for line in text.splitlines()[-_READ_LINES:] if line.strip()
        ]
        if code != 0:
            reason = lines[-1] if lines else f"exit {code}"
            return f"{title}\n{t['logs_failed']}: {esc(trunc(reason, 300))}"
        if not lines:
            return f"{title}\n{t['logs_empty']}"
        errors = [x for x in lines if _LEVEL_PATTERNS["error"].search(x)]
        shown = errors[-_SHOW_ERRORS:] or lines[-_SHOW_PLAIN:]
        head = t["logs_errors"] if errors else t["logs_plain"].format(n=len(lines))
        # The newest lines matter most, so they are the ones that must fit.
        ready = [esc(trunc(x, 400)) for x in reversed(shown)]
        ready = list(reversed(ready[:max(1, fit(ready, 3000))]))
        return f"{title}\n<i>{head}</i>\n<pre>{chr(10).join(ready)}</pre>"

    # ── /history ─────────────────────────────────────────────────────────

    async def history(self, args: list[str]) -> str:
        t = self.t
        try:
            seconds = parse_duration(args[0]) if args else 86400
        except ValueError:
            return t["history_usage"]
        period = fmt_duration(seconds, self.lang)
        rows = await asyncio.to_thread(
            self.storage.alerts_since, time.time() - seconds, 1000,
        )
        if not rows:
            return "\n".join([self._title("🕓"), t["history_none"].format(period=period)])
        fmt = "%H:%M" if seconds < 20 * 3600 else "%d.%m %H:%M"
        ready = [                       # newest first
            f"{time.strftime(fmt, time.localtime(r['ts']))} {_ICON.get(r['level'], '⚠️')} "
            f"<code>{esc(trunc(r['name'], 60))}</code> {esc(trunc(r['detail'], 90))}"
            for r in rows
        ]
        n = min(40, fit(ready))
        lines = [self._title("🕓"), t["history"].format(period=period) + ":"]
        if n < len(ready):
            lines.append(t["earlier"].format(n=len(ready) - n))
        return "\n".join(lines + ready[:n][::-1])

    # ── /check ───────────────────────────────────────────────────────────

    async def _run_check(self, check) -> list[tuple[str, str, str]]:
        try:
            if hasattr(check, "run_multi"):
                results = await asyncio.wait_for(check.run_multi(), _CHECK_TIMEOUT)
            else:
                results = [(check.name, await asyncio.wait_for(check.run(), _CHECK_TIMEOUT))]
        except Exception as e:
            log.warning("/check: %s failed: %s", check.name, type(e).__name__)
            return [(check.name, "crit", f"{self.t['check_failed']} ({type(e).__name__})")]
        return [(name, r.level, r.detail) for name, r in results]

    async def check(self, args: list[str]) -> str:
        """Every check, now. Only an answer: what counts as a problem and
        when to alert stays with the schedule and its confirmation rule."""
        t = self.t
        done = await asyncio.gather(*(self._run_check(c) for c in self.checks))
        rows = [row for rows in done for row in rows]
        if not rows:
            return "\n".join([self._title("🩺"), t["check_none"]])
        bad = sorted((r for r in rows if r[1] != "ok"), key=lambda r: r[1] != "crit")
        if not bad:
            return "\n".join([self._title("🩺"), t["check_ok"].format(n=len(rows))])
        return "\n".join([
            self._title("🩺"), t["check_bad"].format(bad=len(bad), n=len(rows)),
            *self._listing([
                f"{_ICON.get(level, '⚠️')} <code>{esc(name)}</code> — {esc(trunc(detail, 200))}"
                for name, level, detail in bad
            ]),
        ])

    async def recheck(self, name: str) -> str:
        """The check behind one alert, now. Like /check, only an answer."""
        t = self.t
        check = next((
            c for c in self.checks
            if name == c.name or (hasattr(c, "run_multi") and name.startswith(f"{c.name}:"))
        ), None)
        rows = await self._run_check(check) if check is not None else []
        # A check of many things: only the one the alert was about, unless
        # the check as a whole does not work.
        mine = [r for r in rows if r[0] == name] or [r for r in rows if r[0] == check.name]
        if not mine:
            return "\n".join([self._title("🩺"), t["check_gone"].format(name=esc(name))])
        return "\n".join([self._title("🩺"), *(
            f"{_ICON.get(level, '⚠️')} <code>{esc(found)}</code> — {esc(trunc(detail, 300))}"
            for found, level, detail in mine
        )])

    # ── /graph ───────────────────────────────────────────────────────────

    async def graph(self, args: list[str]) -> Picture:
        return await self.past.graph(args)
