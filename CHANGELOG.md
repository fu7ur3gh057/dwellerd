# Changelog

## 1.4.2 — 2026-12-27

- **One `/` menu for a group with topics**: send `/menu` once, and one bot keeps
  it for all. A command is answered by the hosts of the topic it is sent in, also
  when Telegram adds the name of another bot.
- The pinned panel of 1.4.1 is gone; the bots delete it themselves.

## 1.4.1 — 2026-12-27

- **A pinned panel in every topic**: status, graph, top, logs, history and
  check as buttons of that host. The `/` menu, which mixed the commands of all
  bots, is gone there.
- `/logs` without a name offers the logs as buttons.
- `make tokens`: new bot tokens and topics for many hosts at once, over SSH.

## 1.4.0 — 2026-12-27

- **Summaries with charts** at 09:00 and 21:00 (`report.at`) instead of a text
  report every 3 hours: cpu, memory and disks for 24 hours, what broke and for
  how long, disk growth, expiring certificates.
- A config with the old default `report.interval: 10800` switches by itself.
  Any other interval keeps the text report.
- **`/graph`**: `/graph cpu 7d`, `/graph errors`. The error digest has a chart.
- **Buttons under alerts**: 📜 Logs and 🔄 Check now.
- **Topics**: `dwellerd chat <link to a topic>` moves a host to a topic of a
  group. A bare command is answered by the hosts of that topic.
- Readings are kept for a month. Times when Dwellerd was not running show up
  in `/history` and on the charts.
- New dependency: Pillow. It runs in a separate process, only while drawing.

## 1.3.0 — 2026-12-27

- **Telegram commands to look at the host**: `/status`, `/top`, `/logs`,
  `/history`, `/check`. They read what the config watches and change nothing.
- `/mute` without parameters lists the mutes. `/mutes` and `/ack` keep working
  but are no longer in the menu.
- Answers to commands are not delivered late after a Telegram outage.
- Fix: the cpu check could read 0% or cover the wrong period, because psutil
  keeps the previous reading per thread.

## 1.2.0 — 2026-12-27

- **No lost alerts** — what Telegram does not take is kept in the database and
  delivered later, in order, marked with its time.
- **`heartbeat:`** — an address called every minute, so an outside service can
  tell you that the host is down. The wizard asks for it.
- **New checks**, on by default: certificate expiry (`checks.certs`), inodes
  (`checks.inodes`), and a warning when a disk will fill within 48 hours
  (`checks.disk_forecast`).
- **Top processes** in cpu, load, memory and swap alerts.
- **One message per auto-update** instead of three.
- **`dwellerd` command** — installed to `/usr/local/bin`.
- Fix: a command addressed to another bot in the same group is ignored.
- Fix: `dwellerd setup` on an installed host keeps the config readable by the
  service.
- Fix: `dwellerd test` and `report` no longer claim success when Telegram
  refused the message.

## 1.1.0 — 2026-12-27

### Quieter alerts (`alerts:` section)
- **Confirmation** — a change of level counts only after `confirm` (default 2)
  consecutive checks agree; a spike or one dropped request never alerts.
- **Hysteresis** — a value must fall `hysteresis`% (default 5) below a
  threshold before it counts as recovered; stops flapping.
- **Reminders** — a crit unresolved after `remind_after` (default 6h) is
  announced again with its age. Warnings are never repeated.
- **Grouping** — alerts within `group_window` seconds (default 5) go out as
  one message, worst first.
- **Quiet hours** — `quiet_hours: {start, end}`: only crit makes a sound;
  everything else is delivered silently. Nothing is dropped.
- **Unclean-start notice** — a heartbeat lets the next start report "the host
  was rebooted" or "the daemon was killed or crashed", with how long ago.

### Control
- **Mute** — `dwellerd mute 2h [pattern]`, `unmute`, `mutes`; globs such as
  `docker:*` and `log:*`. Stored in SQLite, expires by itself. Digest and
  report are never muted; no "recovered" message for an alert you never saw.
- **Telegram buttons** — 🔕 Mute 1h / 8h under every warn/crit and new-error
  alert, 👍 Got it under crit (stops reminders until the episode ends).
- **Telegram commands** — `/mute`, `/unmute`, `/mutes`, `/ack`, `/help`.
  Only the configured chat is obeyed; `telegram.admins` narrows it in groups.
  Long-polls `getUpdates` (outbound only). `telegram.interactive: false`
  turns it off.

### Operations
- **Reload** — `systemctl reload dwellerd` (SIGHUP) re-reads the config. A
  config that fails validation is refused, the old one keeps running, and a
  Telegram message says so. State is kept; nothing is re-announced.
- **`dwellerd config --validate`** (`make validate`) — bad regex, `warn >=
  crit`, missing fields, duplicate names; unknown keys as warnings.
- New `make reload`; unit gained `ExecReload`.

- **Auto-update** — `install.sh --auto-update --branch=stable`: a systemd timer
  follows a git branch, checks a new version on a copy, installs it, and rolls
  back if the daemon does not stay up. Reports to Telegram. `make update`,
  `make update-logs`.
- **`make remote`** — installs, configures or updates Dwellerd on another host
  over SSH.
- `install.sh` finds python 3.11+ when the default `python3` is older.
- CI: tests, shellcheck, and an end-to-end run on a real systemd.

### Fixes
- `decide_transition` no longer raises `KeyError` on an unknown level.
- A cancelled check step can no longer record "announced" without sending.

### Notes for upgrading
- Defaults changed: `confirm: 2`, `hysteresis: 5`, `remind_after: 21600`,
  `telegram.interactive: true`. Set `confirm: 1`, `hysteresis: 0`,
  `remind_after: 0`, `interactive: false` for the old behaviour.
- The database migrates in place; known problems are not re-announced.
- Re-running `dwellerd setup` rewrites the config (a `.bak` is kept) and does
  not preserve a hand-written `alerts:` section.
- One bot token can be polled by one process; a second copy gets HTTP 409.

### Internals
- New modules: `gate.py`, `validate.py`, `bot.py`, `duration.py`,
  `notify/batcher.py`. New tables: `mutes`, `meta`, `targets`; new
  `check_state` columns for the gate. 316 tests (was 89).
