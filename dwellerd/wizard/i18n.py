"""Wizard translations. `set_lang` once, `t(key)` everywhere after."""
from __future__ import annotations

_LANG = "en"

_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "subtitle": "server monitoring for one host, straight to Telegram",
        "ask_lang": "Language / Язык [1] English  [2] Русский",

        "sec_tg": "Telegram",
        "tg_hint": "Create a bot with @BotFather, then send it any message and "
                   "get your chat id from @userinfobot.",
        "ask_token": "Bot token",
        "ask_chat": "Chat id, or a link to a topic of a group",
        "chat_bad": "That is neither a chat id nor a link like https://t.me/c/1234567890/12",
        "ask_proxy": "Proxy URL for Telegram (blank = none)",
        "tg_testing": "sending a test message",
        "tg_ok": "test message delivered",
        "tg_fail": "could not deliver the test message",
        "tg_retry": "Re-enter the token and chat id?",
        "tg_skip": "Telegram left unconfigured — alerts will only go to the journal",

        "sec_host": "Host",
        "ask_hostname": "Name for this server (shown in every message)",
        "ask_interval": "How often to run the checks, seconds",
        "ask_warn": "Warning threshold, %",
        "ask_crit": "Critical threshold, %",

        "sec_disks": "Disks",
        "disks_found": "Mount points found:",
        "ask_disks": "Select mount points to watch",
        "disk_item": "{path} — {used:.1f}/{total:.1f} GB used ({percent:.0f}%), {free:.1f} GB free",
        "multi_hint": "↑/↓ move · Space select · A all · Enter confirm",

        "sec_services": "Services",
        "ask_systemd_yn": "Watch systemd units?",
        "ask_systemd": "Select systemd units",
        "ask_http_yn": "Watch HTTP endpoints?",
        "ask_http_url": "URL (blank to stop adding)",
        "ask_http_status": "Expected status code",

        "sec_docker": "Docker",
        "docker_missing": "docker not found — skipping this section",
        "ask_docker_yn": "Watch docker containers?",
        "containers_found": "Containers found:",
        "ask_containers": "Select containers (none = watch everything)",

        "sec_logs": "Logs",
        "ask_logs_yn": "Collect logs and report new errors?",
        "ask_log_level": "Which lines count as errors [1] error  [2] warn  "
                         "[3] info  [4] everything",
        "ask_log_containers": "Select containers whose logs to read",
        "ask_log_files": "Log file path (blank to stop adding)",
        "ask_log_pattern": "Regex to match (blank = the level filter only)",
        "ask_digest": "Digest interval, seconds",
        "ask_retention": "Keep log history for, days",

        "sec_report": "Daily summary",
        "ask_report_yn": "Send a daily summary with charts?",
        "ask_report_at": "At what times (server time)",
        "report_at_bad": "Write times like 09:00, 21:00",
        "sec_heartbeat": "If the host dies",
        "heartbeat_hint": "A dead host cannot report itself. Create a check at "
                          "healthchecks.io (free) and paste its ping address: it "
                          "will tell you when this host goes silent.",
        "ask_heartbeat": "Ping address (empty = skip)",
        "heartbeat_bad": "The address must start with https:// or http://",

        "sec_write": "Writing the config",
        "written": "config written to",
        "backed_up": "previous config backed up to",
        "ask_overwrite": "A config already exists at {path}. Overwrite?",
        "aborted": "Aborted — nothing was written.",

        "next_steps": "Next steps",
        "next_dev": "Run it in the foreground:  make run",
        "next_install": "Install as a systemd service:  sudo make install",
        "done": "Setup complete.",
    },
    "ru": {
        "subtitle": "мониторинг одного сервера — сразу в Telegram",
        "ask_lang": "Language / Язык [1] English  [2] Русский",

        "sec_tg": "Telegram",
        "tg_hint": "Создай бота через @BotFather, напиши ему любое сообщение "
                   "и возьми свой chat id у @userinfobot.",
        "ask_token": "Токен бота",
        "ask_chat": "Chat id или ссылка на тему в группе",
        "chat_bad": "Это не chat id и не ссылка вида https://t.me/c/1234567890/12",
        "ask_proxy": "Proxy для Telegram (пусто = без прокси)",
        "tg_testing": "отправляю тестовое сообщение",
        "tg_ok": "тестовое сообщение доставлено",
        "tg_fail": "не удалось доставить тестовое сообщение",
        "tg_retry": "Ввести токен и chat id заново?",
        "tg_skip": "Telegram не настроен — алерты будут только в журнале",

        "sec_host": "Хост",
        "ask_hostname": "Имя сервера (будет в каждом сообщении)",
        "ask_interval": "Как часто запускать проверки, секунд",
        "ask_warn": "Порог warning, %",
        "ask_crit": "Порог critical, %",

        "sec_disks": "Диски",
        "disks_found": "Найденные точки монтирования:",
        "ask_disks": "Выберите точки монтирования",
        "disk_item": "{path} — занято {used:.1f}/{total:.1f} ГБ ({percent:.0f}%), свободно {free:.1f} ГБ",
        "multi_hint": "↑/↓ перемещение · Space выбор · A выбрать все · Enter подтвердить",

        "sec_services": "Сервисы",
        "ask_systemd_yn": "Следить за systemd-юнитами?",
        "ask_systemd": "Выберите systemd-юниты",
        "ask_http_yn": "Следить за HTTP-эндпоинтами?",
        "ask_http_url": "URL (пусто — закончить)",
        "ask_http_status": "Ожидаемый статус",

        "sec_docker": "Docker",
        "docker_missing": "docker не найден — пропускаю раздел",
        "ask_docker_yn": "Следить за docker-контейнерами?",
        "containers_found": "Найденные контейнеры:",
        "ask_containers": "Выберите контейнеры (ничего = следить за всеми)",

        "sec_logs": "Логи",
        "ask_logs_yn": "Собирать логи и сообщать о новых ошибках?",
        "ask_log_level": "Что считать ошибкой [1] error  [2] warn  "
                         "[3] info  [4] всё подряд",
        "ask_log_containers": "Выберите контейнеры, чьи логи читать",
        "ask_log_files": "Путь к лог-файлу (пусто — закончить)",
        "ask_log_pattern": "Regex для фильтра (пусто = только фильтр уровня)",
        "ask_digest": "Интервал дайджеста, секунд",
        "ask_retention": "Хранить историю логов, дней",

        "sec_report": "Ежедневная сводка",
        "ask_report_yn": "Присылать ежедневную сводку с графиками?",
        "ask_report_at": "Во сколько (время сервера)",
        "report_at_bad": "Напишите время так: 09:00, 21:00",
        "sec_heartbeat": "Если хост умрёт",
        "heartbeat_hint": "Мёртвый хост сам о себе не сообщит. Создайте проверку на "
                          "healthchecks.io (бесплатно) и вставьте её адрес: сервис "
                          "напишет вам, когда этот хост замолчит.",
        "ask_heartbeat": "Адрес для пинга (пусто = пропустить)",
        "heartbeat_bad": "Адрес должен начинаться с https:// или http://",

        "sec_write": "Запись конфига",
        "written": "конфиг записан в",
        "backed_up": "предыдущий конфиг сохранён как",
        "ask_overwrite": "Конфиг уже есть: {path}. Перезаписать?",
        "aborted": "Отменено — ничего не записано.",

        "next_steps": "Дальше",
        "next_dev": "Запустить в терминале:  make run",
        "next_install": "Поставить как systemd-сервис:  sudo make install",
        "done": "Настройка завершена.",
    },
}


def set_lang(lang: str) -> None:
    global _LANG
    _LANG = "ru" if str(lang).lower().startswith("ru") else "en"


def lang() -> str:
    return _LANG


def t(key: str, **kwargs) -> str:
    text = _STRINGS.get(_LANG, _STRINGS["en"]).get(key) or _STRINGS["en"].get(key, key)
    return text.format(**kwargs) if kwargs else text
