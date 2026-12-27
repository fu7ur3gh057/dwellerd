"""The interactive half of the Telegram integration: the buttons under an
alert and a few slash commands.

Everything else in this daemon only pushes. This module is the one place
that listens, by long-polling `getUpdates`: no webhook, no open port, the
same outbound HTTPS the notifier already uses. It can be switched off with
`telegram.interactive: false`.

What it can do — and, deliberately, nothing more:

    buttons      🔕 Mute 1h / 8h   on any warn or crit alert and on new-error
                 👍 Got it         alerts; Got it only on crit
                 📜 Logs           on containers, services and new errors
                 🔄 Check now      on alerts from a check
    /status /top /logs /history /check /graph    look at the host (see info.py)
    a pinned panel with the same as buttons, in a topic of a group
    /mute 2h [pattern]    silence alerts for a while; alone, list the mutes
    /unmute [pattern]     lift one mute, or all
    /help
    /mutes, /ack <check>  still work, but the menu leaves them out

Safety rules, because this is a way to change the daemon's behaviour from
the network:

  - Only updates from the configured chat are acted on. Anything else is
    ignored (commands) or refused (buttons) and logged.
  - `telegram.admins` narrows that to specific user ids, for group chats.
  - Backlog is skipped at startup. A button pressed while the daemon was
    down is not replayed minutes or hours later.
  - It changes only the daemon's own state (mutes, acknowledgements). On the
    host it can look at what the config watches, and touch nothing.
"""
from __future__ import annotations

import asyncio
import glob
import json
import logging
import time

from .duration import parse_duration
from .i18n import fmt_duration, normalize_lang
from .notify.telegram import esc

log = logging.getLogger(__name__)

_POLL_TIMEOUT = 25          # seconds Telegram holds a getUpdates open
_MAX_BACKOFF = 60.0
_CONFLICT_DELAY = 60.0
_LOOK = ("status", "top", "logs", "history", "graph", "check")      # answered by HostInfo

# The panel, row by row.
_PANEL = (("status", "graph", "top"), ("logs", "history", "check"))
_MAX_LOG_BUTTONS = 40

_TEXT = {
    "en": {
        "panel": "🖥 <b>{host}</b>\nThese buttons are about this host only.",
        "p_status": "📊 Status", "p_graph": "📈 Graph", "p_top": "🔝 Top",
        "p_logs": "📜 Logs", "p_history": "🕓 History", "p_check": "🩺 Check",
        "logs_pick": "📜 <b>{host}</b>\nWhose logs?",
        "denied": "Not allowed",
        "expired": "This button has expired",
        "looking": "Looking…",
        "muted": "Muted {name} for {dur}",
        "muted_btn": "🔕 Muted until {until}",
        "acked": "Got it — no more reminders for {name}",
        "acked_btn": "👍 Acknowledged",
        "ack_ok": "{name} is already back to normal",
        "ack_unknown": "No such check: {name}",
        "ack_usage": "Usage: <code>/ack &lt;check&gt;</code>",
        "ack_list": "Not ok right now:",
        "ack_none": "Nothing is wrong right now.",
        "mute_usage": "Usage: <code>/mute 2h [check or pattern]</code>\n"
                      "Durations: 30m, 2h, 1d, 1h30m. Pattern: <code>cpu</code>, "
                      "<code>docker:*</code>, <code>log:*</code>; default is everything.",
        "mute_done": "🔕 Muted <code>{pattern}</code> until <b>{until}</b>",
        "unmute_done": "🔔 Unmuted <code>{pattern}</code>",
        "unmute_all": "🔔 All mutes lifted",
        "unmute_none": "Nothing to unmute for <code>{pattern}</code>",
        "mutes_none": "No active mutes.",
        "mutes_head": "🔕 Active mutes:",
        "mutes_row": "<code>{pattern}</code> — until {until} ({left} left)",
        "help": "<b>Dwellerd</b>\n"
                "/status — how the host is doing\n"
                "/top — what is using cpu and memory\n"
                "/logs <code>[name]</code> — last errors of a container or service\n"
                "/history <code>[24h]</code> — what has happened\n"
                "/graph <code>[cpu 7d]</code> — charts; also memory, disk, load, errors\n"
                "/check — run every check now\n"
                "/mute <code>2h [pattern]</code> — silence alerts; alone, list the mutes\n"
                "/unmute <code>[pattern]</code> — lift a mute\n"
                "/help — this message",
        "bad_duration": "Cannot read <code>{text}</code> as a duration — use 30m, 2h, 1d or 1h30m.",
        "failed": "That did not work, see the service log.",
        "cmd_status": "How the host is doing",
        "cmd_top": "What is using cpu and memory",
        "cmd_logs": "Last errors of a container or service",
        "cmd_history": "What has happened",
        "cmd_graph": "Charts: cpu, memory, disks, errors",
        "cmd_check": "Run every check now",
        "cmd_mute": "Silence alerts, or list the mutes",
        "cmd_unmute": "Lift a mute",
        "cmd_help": "What I can do",
    },
    "ru": {
        "panel": "🖥 <b>{host}</b>\nЭти кнопки только про этот хост.",
        "p_status": "📊 Статус", "p_graph": "📈 График", "p_top": "🔝 Топ",
        "p_logs": "📜 Логи", "p_history": "🕓 История", "p_check": "🩺 Проверить",
        "logs_pick": "📜 <b>{host}</b>\nЧьи логи?",
        "denied": "Нет доступа",
        "expired": "Эта кнопка устарела",
        "looking": "Смотрю…",
        "muted": "Заглушено: {name} на {dur}",
        "muted_btn": "🔕 Тихо до {until}",
        "acked": "Принято — напоминаний про {name} больше не будет",
        "acked_btn": "👍 Принято",
        "ack_ok": "{name} уже в норме",
        "ack_unknown": "Нет такой проверки: {name}",
        "ack_usage": "Использование: <code>/ack &lt;проверка&gt;</code>",
        "ack_list": "Сейчас не в порядке:",
        "ack_none": "Сейчас всё в порядке.",
        "mute_usage": "Использование: <code>/mute 2h [проверка или шаблон]</code>\n"
                      "Длительность: 30m, 2h, 1d, 1h30m. Шаблон: <code>cpu</code>, "
                      "<code>docker:*</code>, <code>log:*</code>; по умолчанию всё.",
        "mute_done": "🔕 Заглушено <code>{pattern}</code> до <b>{until}</b>",
        "unmute_done": "🔔 Снова слышно <code>{pattern}</code>",
        "unmute_all": "🔔 Все заглушки сняты",
        "unmute_none": "Для <code>{pattern}</code> нечего снимать",
        "mutes_none": "Активных заглушек нет.",
        "mutes_head": "🔕 Активные заглушки:",
        "mutes_row": "<code>{pattern}</code> — до {until} (осталось {left})",
        "help": "<b>Dwellerd</b>\n"
                "/status — как дела у хоста\n"
                "/top — кто занимает CPU и память\n"
                "/logs <code>[имя]</code> — последние ошибки контейнера или сервиса\n"
                "/history <code>[24h]</code> — что случалось\n"
                "/graph <code>[cpu 7d]</code> — графики; ещё memory, disk, load, errors\n"
                "/check — запустить все проверки сейчас\n"
                "/mute <code>2h [шаблон]</code> — заглушить алерты; без параметров — список\n"
                "/unmute <code>[шаблон]</code> — снять заглушку\n"
                "/help — эта справка",
        "bad_duration": "Не понимаю <code>{text}</code> как длительность — "
                        "используйте 30m, 2h, 1d или 1h30m.",
        "failed": "Не получилось, подробности в логе сервиса.",
        "cmd_status": "Как дела у хоста",
        "cmd_top": "Кто занимает CPU и память",
        "cmd_logs": "Последние ошибки контейнера или сервиса",
        "cmd_history": "Что случалось",
        "cmd_graph": "Графики: CPU, память, диски, ошибки",
        "cmd_check": "Запустить все проверки сейчас",
        "cmd_mute": "Заглушить алерты или показать заглушки",
        "cmd_unmute": "Снять заглушку",
        "cmd_help": "Что я умею",
    },
}


def _until(ts: float) -> str:
    """Local clock time, with the date once it is not today-ish."""
    fmt = "%H:%M" if ts - time.time() < 20 * 3600 else "%Y-%m-%d %H:%M"
    return time.strftime(fmt, time.localtime(ts))


class Bot:
    def __init__(
        self, notifier, storage, *, chat_id: str, admins: list[str] | None = None,
        lang: str = "en", info=None, topic: int = 0,
    ) -> None:
        self.notifier = notifier
        self.storage = storage
        self.chat_id = str(chat_id)
        self.topic = topic          # the only topic listened to, 0 = everywhere
        self.admins = {str(a) for a in (admins or [])}
        self.t = _TEXT[normalize_lang(lang)]
        self.lang = normalize_lang(lang)
        self.info = info            # HostInfo, behind /status and the like
        self.username = ""          # from getMe, once Telegram answers

    # ── authorisation ────────────────────────────────────────────────────

    def allowed(self, chat_id, user_id) -> bool:
        if str(chat_id) != self.chat_id:
            return False
        return not self.admins or str(user_id) in self.admins

    # ── polling ──────────────────────────────────────────────────────────

    async def run(self) -> None:
        """Poll until cancelled. Network trouble backs off and retries; a
        rejected token ends the loop (retrying cannot fix it) and leaves the
        rest of the daemon running."""
        n = self.notifier
        async with n.http_client(_POLL_TIMEOUT + 15) as client:
            await self._register_commands(client)
            offset: int | None = None
            synced = False
            backoff = 1.0
            while True:
                if not synced:
                    # Drop whatever piled up while we were not running.
                    status, body = await n.api_call(
                        "getUpdates", {"offset": -1, "limit": 1, "timeout": 0},
                        client=client,
                    )
                    if status == 200 and body.get("ok"):
                        last = body.get("result") or []
                        if last:
                            offset = last[-1]["update_id"] + 1
                        synced, backoff = True, 1.0
                        log.info("telegram buttons and commands are on")
                        await self._ensure_panel(client)
                        continue
                else:
                    payload = {
                        "timeout": _POLL_TIMEOUT,
                        "allowed_updates": ["message", "callback_query"],
                    }
                    if offset is not None:
                        payload["offset"] = offset
                    status, body = await n.api_call(
                        "getUpdates", payload, client=client,
                    )
                    if status == 200 and body.get("ok"):
                        for update in body.get("result") or []:
                            offset = update["update_id"] + 1
                            try:
                                await self.handle_update(update)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                log.exception("telegram update failed")
                        backoff = 1.0
                        continue

                if status in (401, 404):
                    log.error("telegram rejected the bot token (%s) — buttons "
                              "and commands are off", status)
                    return
                if status == 409:
                    log.error("telegram: another process is polling this bot "
                              "token (or a webhook is set) — buttons and commands "
                              "wait; retrying in %.0fs", _CONFLICT_DELAY)
                    delay = _CONFLICT_DELAY
                else:
                    delay = backoff
                    backoff = min(backoff * 2, _MAX_BACKOFF)
                await asyncio.sleep(delay)

    async def _register_commands(self, client) -> None:
        """Fill in Telegram's `/` menu. Cosmetic, so failures are ignored.

        Not in a topic: the menu would list the commands of every bot in the
        group, whatever the topic. The panel stands in for it there."""
        if self.topic and self.info is not None:
            await self.notifier.api_call("deleteMyCommands", {}, client=client)
            return
        t = self.t
        names = [*(_LOOK if self.info is not None else ()), "mute", "unmute", "help"]
        commands = [{"command": n, "description": t[f"cmd_{n}"]} for n in names]
        await self.notifier.api_call("setMyCommands", {"commands": commands},
                                     client=client)

    # ── the panel ────────────────────────────────────────────────────────

    async def _ensure_panel(self, client=None, fresh: bool = False) -> None:
        """One pinned message with buttons in this host's topic. It outlives
        restarts, so it is looked for before a new one is made."""
        if self.info is None or not (self.topic or fresh):
            return
        try:
            await self._make_panel(client, fresh)
        except Exception:
            log.exception("could not set up the panel")     # a nicety

    async def _make_panel(self, client, fresh: bool) -> None:
        call = self.notifier.api_call
        here = {"chat": self.chat_id, "topic": self.topic}
        try:
            old = json.loads(await asyncio.to_thread(self.storage.get_meta, "panel") or "{}")
        except ValueError:
            old = {}
        message = {
            "chat_id": self.chat_id, "parse_mode": "HTML",
            "text": self.t["panel"].format(host=esc(self.info.host)),
            "reply_markup": {"inline_keyboard": [
                [{"text": self.t[f"p_{n}"], "callback_data": f"p:{n}"} for n in row]
                for row in _PANEL
            ]},
        }
        same = {k: old.get(k) for k in here} == here
        if same and not fresh:
            status, body = await call(
                "editMessageText", {**message, "message_id": old["id"]}, client=client)
            alive = status == 200 or "not modified" in str(body.get("description"))
            if status not in (200, 400):
                return                      # no answer: it is probably still there
            if alive:
                if not old.get("pinned"):
                    await self._pin_panel({**old}, client)
                return
        if self.topic:
            message["message_thread_id"] = self.topic
        status, body = await call(
            "sendMessage", {**message, "disable_notification": True}, client=client)
        new = (body.get("result") or {}).get("message_id")
        if status != 200 or new is None:
            log.warning("the panel was not sent: %s", body.get("description") or status)
            return
        await self._pin_panel({**here, "id": new}, client)
        if old.get("id") and old.get("chat"):
            # The one before, here or in the topic this host has left.
            await call("deleteMessage", {"chat_id": old["chat"], "message_id": old["id"]},
                       client=client)

    async def _pin_panel(self, panel: dict, client) -> None:
        status, body = await self.notifier.api_call("pinChatMessage", {
            "chat_id": panel["chat"], "message_id": panel["id"], "disable_notification": True,
        }, client=client)
        if status != 200:
            log.warning("the panel is not pinned, may the bot pin messages? %s",
                        body.get("description") or status)
        await asyncio.to_thread(
            self.storage.set_meta, panel=json.dumps({**panel, "pinned": status == 200}))

    async def _cmd_panel(self, args: list[str]) -> None:
        await self._ensure_panel(fresh=True)

    async def _pick_log(self):
        """A button for every log, or words when there is none."""
        names = await self.info.log_names()
        if not names or len(names) > _MAX_LOG_BUTTONS:
            return await self._look("logs", [])
        buttons = [
            {"text": name[:60], "callback_data":
                f"l:{await asyncio.to_thread(self.storage.target_id, name)}"}
            for name in names
        ]
        await self.notifier.send_text(
            self.t["logs_pick"].format(host=esc(self.info.host)), keep=False,
            reply_markup={"inline_keyboard": [buttons[i:i + 2] for i in range(0, len(buttons), 2)]},
        )
        return None

    # ── updates ──────────────────────────────────────────────────────────

    async def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            await self._on_callback(update["callback_query"])
        elif "message" in update:
            await self._on_message(update["message"])

    # ── buttons ──────────────────────────────────────────────────────────

    async def _on_callback(self, cb: dict) -> None:
        message = cb.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        user_id = (cb.get("from") or {}).get("id")
        cb_id = cb.get("id", "")

        if not self.allowed(chat_id, user_id):
            log.warning("refused a button press from user %s in chat %s",
                        user_id, chat_id)
            await self._answer(cb_id, self.t["denied"])
            return

        data = str(cb.get("data") or "")
        if data[:2] == "p:":
            if self.info is None or data[2:] not in _LOOK:
                await self._answer(cb_id, self.t["expired"])
                return
            await self._answer(cb_id, self.t["looking"])
            await self._reply(await self._show(data[2:], []))
            return
        if data[:2] in ("l:", "c:"):
            await self._look_button(cb_id, data)
            return
        toast, label = await self._run_button(data)
        await self._answer(cb_id, toast)
        if label and message.get("message_id") is not None:
            # Swap the buttons for what happened, so the message shows it
            # and cannot be pressed twice. Looking stays possible.
            rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
            look = [b for row in rows for b in row
                    if str(b.get("callback_data", ""))[:2] in ("l:", "c:")]
            await self.notifier.api_call("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": message["message_id"],
                "reply_markup": {"inline_keyboard": [
                    [{"text": label, "callback_data": "n"}], *([look] if look else []),
                ]},
            })

    async def _look_button(self, cb_id: str, data: str) -> None:
        """Logs and Check now: a new message with the answer. The buttons
        stay, there may be a reason to look again."""
        action, _, target = data.partition(":")
        name = None
        if target.isascii() and target.isdigit() and len(target) < 18:
            name = await asyncio.to_thread(self.storage.target_name, int(target))
        if name is None or self.info is None:
            await self._answer(cb_id, self.t["expired"])
            return
        # At once: Telegram gives up on a button that takes long to answer.
        await self._answer(cb_id, self.t["looking"])
        await self._reply(
            await (self._look("logs", [name]) if action == "l" else self._look("recheck", name)))

    async def _run_button(self, data: str) -> tuple[str, str]:
        """(toast, new button label) for one callback payload."""
        t = self.t
        parts = data.split(":")
        try:
            if parts[0] == "m" and len(parts) == 3:
                target, minutes = int(parts[1]), int(parts[2])
            elif parts[0] == "a" and len(parts) == 2:
                target, minutes = int(parts[1]), 0
            else:
                return "", ""                   # "n", or something unknown
        except ValueError:
            return "", ""

        name = await asyncio.to_thread(self.storage.target_name, target)
        if name is None:
            return t["expired"], ""

        if parts[0] == "a":
            result = await asyncio.to_thread(self.storage.set_acked, name)
            if result == "acked":
                log.info("acknowledged %s", name)
                return t["acked"].format(name=name), t["acked_btn"]
            return t["ack_ok"].format(name=name), ""

        if minutes <= 0 or minutes > 7 * 24 * 60:
            return "", ""               # a forged payload, not one of ours
        until = time.time() + minutes * 60
        await asyncio.to_thread(self.storage.add_mute, glob.escape(name), until)
        log.info("muted %s for %dm from a button", name, minutes)
        return (
            t["muted"].format(name=name, dur=fmt_duration(minutes * 60, self.lang)),
            t["muted_btn"].format(until=_until(until)),
        )

    async def _answer(self, callback_id: str, text: str) -> None:
        if not callback_id:
            return
        payload: dict = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        await self.notifier.api_call("answerCallbackQuery", payload)

    # ── commands ─────────────────────────────────────────────────────────

    async def _on_message(self, msg: dict) -> None:
        text = str(msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        chat_id = (msg.get("chat") or {}).get("id")
        user_id = (msg.get("from") or {}).get("id")
        if not self.allowed(chat_id, user_id):
            log.warning("ignored a command from user %s in chat %s", user_id, chat_id)
            return
        addressee = text.split(maxsplit=1)[0].partition("@")[2].lower()
        if addressee and addressee != await self._own_username():
            # Several hosts can share a group, each with its own bot.
            log.info("ignored a command addressed to @%s", addressee)
            return
        # One group, a topic per company: a bare command is for the hosts of
        # the topic it was written in. By name a bot can be asked anywhere.
        thread = msg.get("message_thread_id") if msg.get("is_topic_message") else 0
        if self.topic and not addressee and thread != self.topic:
            return
        reply = await self.run_command(text)
        if reply:
            await self._reply(reply)

    async def _reply(self, reply) -> None:
        # An answer is worthless later, so it is not kept for retries.
        if reply is None:
            return
        if isinstance(reply, str):
            await self.notifier.send_text(reply, keep=False)
        elif reply.png is None:
            await self.notifier.send_text(reply.text, keep=False)
        else:
            await self.notifier.send_photo(
                reply.png, reply.caption, text=reply.text, keep=False)

    async def _own_username(self) -> str:
        if not self.username:
            _, body = await self.notifier.api_call("getMe", {})
            self.username = str((body.get("result") or {}).get("username") or "").lower()
        return self.username

    async def run_command(self, text: str):
        """The answer: text, a Picture, or None for what is not a command."""
        head, *tail = text.split(maxsplit=1)
        rest = tail[0] if tail else ""
        command = head[1:].split("@", 1)[0].lower()
        args = rest.split()
        if command in _LOOK and self.info is not None:
            return await self._show(command, args)
        handler = {
            "mute": self._cmd_mute, "unmute": self._cmd_unmute,
            "mutes": self._cmd_mutes, "ack": self._cmd_ack,
            "panel": self._cmd_panel, "help": self._cmd_help, "start": self._cmd_help,
        }.get(command)
        return await handler(args) if handler else None

    async def _show(self, command: str, args: list[str]):
        if command == "logs" and not args:
            try:
                return await self._pick_log()
            except Exception:
                log.exception("listing the logs failed")
                return self.t["failed"]
        return await self._look(command, args)

    async def _look(self, command: str, args):
        # Some of these take seconds; show that something is happening.
        payload = {"chat_id": self.chat_id,
                   "action": "upload_photo" if command == "graph" else "typing"}
        if self.topic:
            payload["message_thread_id"] = self.topic
        await self.notifier.api_call("sendChatAction", payload)
        try:
            return await getattr(self.info, command)(args)
        except Exception:
            log.exception("/%s failed", command)
            return self.t["failed"]

    async def _cmd_help(self, args: list[str]) -> str:
        return self.t["help"]

    async def _cmd_mute(self, args: list[str]) -> str:
        t = self.t
        if not args:
            return f"{await self._cmd_mutes(args)}\n\n{t['mute_usage']}"
        try:
            seconds = parse_duration(args[0])
        except ValueError:
            return t["bad_duration"].format(text=esc(args[0]))
        pattern = " ".join(args[1:]) or "*"
        until = time.time() + seconds
        await asyncio.to_thread(self.storage.add_mute, pattern, until)
        log.info("muted %r for %ds from a command", pattern, seconds)
        return t["mute_done"].format(pattern=esc(pattern), until=_until(until))

    async def _cmd_unmute(self, args: list[str]) -> str:
        t = self.t
        pattern = " ".join(args) or None
        n = await asyncio.to_thread(self.storage.remove_mute, pattern)
        if pattern is None:
            return t["unmute_all"] if n else t["mutes_none"]
        if not n:
            return t["unmute_none"].format(pattern=esc(pattern))
        return t["unmute_done"].format(pattern=esc(pattern))

    async def _cmd_mutes(self, args: list[str]) -> str:
        t = self.t
        mutes = await asyncio.to_thread(self.storage.active_mutes)
        if not mutes:
            return t["mutes_none"]
        now = time.time()
        lines = [t["mutes_head"]] + [
            t["mutes_row"].format(
                pattern=esc(m["pattern"]), until=_until(m["until"]),
                left=fmt_duration(m["until"] - now, self.lang),
            )
            for m in mutes
        ]
        return "\n".join(lines)

    async def _cmd_ack(self, args: list[str]) -> str:
        t = self.t
        if not args:
            bad = await asyncio.to_thread(self.storage.bad_checks)
            if not bad:
                return t["ack_none"]
            lines = [t["ack_usage"], "", t["ack_list"]]
            lines += [f"• <code>{esc(s['name'])}</code>" for s in bad[:30]]
            return "\n".join(lines)
        name = " ".join(args)
        result = await asyncio.to_thread(self.storage.set_acked, name)
        if result == "unknown":
            return t["ack_unknown"].format(name=f"<code>{esc(name)}</code>")
        if result == "ok":
            return t["ack_ok"].format(name=f"<code>{esc(name)}</code>")
        log.info("acknowledged %s", name)
        return t["acked"].format(name=f"<code>{esc(name)}</code>")
