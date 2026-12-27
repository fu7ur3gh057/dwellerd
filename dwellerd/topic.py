"""Where in Telegram the messages go: a chat, or one topic of a group.

A link copied in Telegram carries both numbers, so nobody has to look them up:
https://t.me/c/1234567890/12 is topic 12 of the group -1001234567890.
"""
from __future__ import annotations

import re

import yaml

GENERAL = 1                 # the topic every such group has; it needs no number

_LINK = re.compile(
    r"^(?:https?://)?(?:t|telegram)\.me/(?:c/(?P<id>[1-9]\d{4,14})|(?P<name>[A-Za-z]\w{3,31}))"
    r"/(?P<topic>\d{1,10})(?:/\d+)?/?(?:\?.*)?$", re.ASCII)
_BARE = re.compile(r"-?\d{1,20}", re.ASCII)


def parse_target(text: str) -> tuple[str, int]:
    """(chat id or @name, topic or 0) from a topic link or a plain chat id."""
    text = text.strip()
    if _BARE.fullmatch(text):
        return text, 0
    m = _LINK.match(text)
    if m is None:
        raise ValueError(f"not a link to a topic, nor a chat id: {text!r}")
    chat = f"-100{m['id']}" if m["id"] else f"@{m['name']}"
    topic = int(m["topic"])
    return chat, 0 if topic == GENERAL else topic


def set_target(text: str, chat_id: str, topic: int) -> str:
    """The config text with another chat and topic, everything else, comments
    included, as it was. Raises ValueError when that cannot be done safely."""
    before = yaml.safe_load(text)
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if re.match(r"telegram:\s*(#.*)?$", line)), None)
    if start is None or not isinstance(before, dict) or not isinstance(before.get("telegram"), dict):
        raise ValueError("the config has no `telegram:` section of the usual shape")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"[^\s#]", lines[i])), len(lines))
    block = [line for line in lines[start + 1:end] if not re.match(r"\s+(chat_id|topic):", line)]
    first = next((line for line in block if re.match(r"\s+[^\s#]", line)), "  x")
    indent = re.match(r"\s+", first).group()
    new = [f'{indent}chat_id: "{chat_id}"\n']
    if topic:
        new.append(f"{indent}topic: {topic}\n")
    # After the token, where the chat id usually is.
    at = next((i + 1 for i, line in enumerate(block) if re.match(r"\s+bot_token:", line)), 0)
    if at and not block[at - 1].endswith("\n"):
        block[at - 1] += "\n"
    result = "".join([*lines[:start + 1], *block[:at], *new, *block[at:], *lines[end:]])

    telegram = {k: v for k, v in before["telegram"].items() if k != "topic"}
    telegram["chat_id"] = str(chat_id)
    if topic:
        telegram["topic"] = topic
    try:
        same = yaml.safe_load(result) == {**before, "telegram": telegram}
    except yaml.YAMLError:
        same = False
    if not same:
        raise ValueError("the `telegram:` section is written in an unusual way")
    return result


async def connect(notifier, text: str) -> tuple[bool, str]:
    """Send a test message to where `notifier` points. Unlike an alert it must
    arrive exactly there. Returns (sent, what is wrong)."""
    status, body = await notifier.api_call("getChat", {"chat_id": notifier.chat_id})
    if status == 200 and (body.get("result") or {}).get("id"):
        # A name works for sending, but updates carry the number.
        notifier.chat_id = str(body["result"]["id"])
    payload = {"chat_id": notifier.chat_id, "text": text, "parse_mode": "HTML"}
    if notifier.topic:
        payload["message_thread_id"] = notifier.topic
    status, body = await notifier.api_call("sendMessage", payload)
    if status == 200:
        return True, ""
    return False, str(body.get("description") or ("no connection" if not status else status))


async def is_admin(notifier) -> bool:
    """Whether the bot sees every command in the group, not only `/x@bot`."""
    if not notifier.chat_id.startswith("-"):
        return True
    _, me = await notifier.api_call("getMe", {})
    _, body = await notifier.api_call("getChatMember", {
        "chat_id": notifier.chat_id, "user_id": (me.get("result") or {}).get("id", 0)})
    return (body.get("result") or {}).get("status") in ("administrator", "creator")
