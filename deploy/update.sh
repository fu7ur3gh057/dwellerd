#!/usr/bin/env bash
# Follow a git branch: fetch it, and if it moved, install the new version.
# Started by dwellerd-update.timer; by hand: sudo make update
#
#   update.sh --branch=stable            # do nothing if already up to date
#   update.sh --branch=stable --retry    # also retry a commit that failed before
#
# What can be checked is checked on a copy, before the running install is
# touched. If the new version then fails to start, the old one is put back
# and the bad commit is not tried again.
set -uo pipefail

SERVICE=dwellerd
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="${DWELLERD_CONFIG:-/etc/dwellerd/config.yaml}"
# Not /var/lib/dwellerd: that one is writable by the service user, and this
# script runs as root.
STATE="${DWELLERD_UPDATE_STATE:-/var/lib/dwellerd-update}"
# While it exists the daemon does not announce its own stop and start: this
# script reports the update. In /run, so a reboot clears it.
FLAG="${DWELLERD_UPDATE_FLAG:-/run/dwellerd-updating}"
HEALTH_SECONDS="${DWELLERD_HEALTH_SECONDS:-20}"
PY="$DIR/.venv/bin/python"
export PYTHONDONTWRITEBYTECODE=1

BRANCH=stable
RETRY=0
INSTALL_ARGS=()
STAGE=""

say() { printf '%s\n' "$*"; }
short() { printf '%.7s' "$1"; }

# Git refuses to work in a checkout owned by someone else, and that person's
# files should not turn into root's: run it as the owner.
repo_git() {
  if [ "$OWNER" = "$(id -u)" ]; then
    env GIT_TERMINAL_PROMPT=0 git -C "$DIR" "$@"
  else
    sudo -H -u "#$OWNER" env GIT_TERMINAL_PROMPT=0 git -C "$DIR" "$@"
  fi
}

# notify <kind> <old> <new> [detail] — never fails the update.
notify() {
  (cd "$DIR" && "$PY" -m dwellerd -c "$CONFIG" update-notice "$1" \
      --old "$(short "$2")" --new "$(short "$3")" --detail="${4:-}") || true
}

# Nothing was changed, and a human has to act. Say it once per commit and
# reason, not every five minutes.
blocked() {
  local key="$2 $3"
  say "not updating to $(short "$2"): $3"
  if [ "$(cat "$STATE/blocked" 2>/dev/null)" != "$key" ]; then
    notify blocked "$1" "$2" "$3${4:+
$4}"
    printf '%s\n' "$key" > "$STATE/blocked"
  fi
  exit 1
}

config_ok() {  # config_ok <python> <source dir>
  (cd "$2" && "$1" -m dwellerd -c "$CONFIG" config --validate)
}

# Try the new version on a copy: dependencies install, the code imports, the
# host's config is still accepted.
preflight() {
  local old="$1" new="$2" py="$PY" out
  STAGE="$(mktemp -d "$STATE/stage.XXXXXX")" || exit 1
  mkdir "$STAGE/src"
  repo_git archive "$new" | tar -x -C "$STAGE/src" \
    || blocked "$old" "$new" "cannot unpack the new version"

  if ! cmp -s "$DIR/requirements.txt" "$STAGE/src/requirements.txt"; then
    say "requirements changed, trying them in a temporary virtualenv"
    py="$STAGE/venv/bin/python"
    out="$({ "$PY" -m venv "$STAGE/venv" \
             && "$py" -m pip install -q -r "$STAGE/src/requirements.txt"; } 2>&1)" \
      || blocked "$old" "$new" "dependencies do not install" "$(tail -n 8 <<<"$out")"
  fi
  out="$(cd "$STAGE/src" && "$py" -c 'import dwellerd.cli, dwellerd.daemon' 2>&1)" \
    || blocked "$old" "$new" "the new version does not import" "$(tail -n 8 <<<"$out")"
  if ! out="$(config_ok "$py" "$STAGE/src" 2>&1)"; then
    # The daemon tolerates some config mistakes, so one that was already
    # there must not block updates for good; only a new refusal does.
    if config_ok "$PY" "$DIR" >/dev/null 2>&1; then
      blocked "$old" "$new" "the new version rejects this host's config" \
              "$(tail -n 8 <<<"$out")"
    fi
    say "warning: the config has errors, but it had them before too"
  fi
}

# Running, and still the same process a little later: a crash loop looks
# alive for a moment after every restart.
healthy() {
  local pid
  pid="$(systemctl show -p MainPID --value "$SERVICE")"
  [ -n "$pid" ] && [ "$pid" != 0 ] || { say "$SERVICE has no running process"; return 1; }
  sleep "$HEALTH_SECONDS"
  if ! systemctl is-active --quiet "$SERVICE" \
     || [ "$(systemctl show -p MainPID --value "$SERVICE")" != "$pid" ]; then
    say "$SERVICE did not stay up for ${HEALTH_SECONDS}s"
    journalctl -u "$SERVICE" -n 15 --no-pager 2>/dev/null
    return 1
  fi
}

run_install() {
  touch "$FLAG"
  bash "$DIR/deploy/install.sh" ${INSTALL_ARGS[@]+"${INSTALL_ARGS[@]}"} && healthy
}

rollback() {  # rollback <old> <bad>
  local old="$1" bad="$2" detail
  detail="$(tail -n 15 "$STATE/last.log" 2>/dev/null)"
  say "rolling back to $(short "$old")"
  # The failed starts count towards the unit's start limit.
  systemctl reset-failed "$SERVICE" 2>/dev/null
  if repo_git checkout -q -B "$BRANCH" "$old" && run_install; then
    printf '%s\n' "$old" > "$STATE/deployed"
    rm -f "$STATE/pending"
    notify failed "$old" "$bad" "$detail"
  else
    # `pending` stays, so the next run tries the rollback again.
    say "ROLLBACK FAILED"
    if [ "$(cat "$STATE/blocked" 2>/dev/null)" != "$bad rollback" ]; then
      notify rollback_failed "$old" "$bad" "$detail"
      printf '%s\n' "$bad rollback" > "$STATE/blocked"
    fi
  fi
  exit 1
}

main() {
  local arg old new head
  for arg in "$@"; do
    case "$arg" in
      --branch=*) BRANCH="${arg#*=}" ;;
      --retry) RETRY=1 ;;
      *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
  done
  case "$BRANCH" in
    ""|-*|*[!A-Za-z0-9._/-]*) echo "bad branch name: $BRANCH" >&2; exit 2 ;;
  esac
  [ "$(id -u)" -eq 0 ] || { echo "run me with sudo" >&2; exit 1; }

  mkdir -p "$STATE" && chmod 700 "$STATE" || exit 1
  exec 9>"$STATE/lock"
  flock -n 9 || { say "another update is running"; exit 0; }
  trap '[ -z "$STAGE" ] || rm -rf "$STAGE"; rm -f "$FLAG"' EXIT
  rm -rf "$STATE"/stage.*

  # shellcheck disable=SC2012  # `stat` flags differ between systems
  OWNER="$(ls -dn "$DIR" | awk '{print $3}')"

  # Stopped on purpose stays stopped. A crashed service is "failed" or
  # "activating" instead, and a new version may be exactly what it needs.
  if [ "$(systemctl show -p ActiveState --value "$SERVICE")" = inactive ] \
     && [ ! -f "$STATE/pending" ]; then
    say "$SERVICE is stopped, leaving it alone"
    exit 0
  fi
  [ "$(systemctl show -p User --value "$SERVICE")" = root ] && INSTALL_ARGS=(--as-root)
  [ "$RETRY" -eq 1 ] && rm -f "$STATE/failed" "$STATE/blocked"

  repo_git fetch -q origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH" \
    || { say "cannot fetch $BRANCH, will try again later"; exit 1; }
  new="$(repo_git rev-parse "refs/remotes/origin/$BRANCH^{commit}")" || exit 1
  head="$(repo_git rev-parse HEAD)" || exit 1
  old="$head"

  # `pending` means the last run was cut short after it moved the checkout
  # (a reboot, say). HEAD is no proof of what is installed then.
  if [ -f "$STATE/pending" ]; then
    old="$(cat "$STATE/pending")"
    say "the last update was interrupted"
  elif [ "$head" = "$new" ]; then
    rm -f "$STATE/blocked"
    say "up to date: $(short "$head")"
    exit 0
  fi

  # Never discard someone's work on the host.
  [ -z "$(repo_git status --porcelain --untracked-files=no)" ] \
    || blocked "$old" "$new" "there are local changes in $DIR"
  if [ "$head" != "$(cat "$STATE/deployed" 2>/dev/null)" ] \
     && [ -z "$(repo_git branch -r --contains "$head")" ]; then
    blocked "$old" "$new" "there are unpushed commits in $DIR"
  fi

  if [ "$new" = "$(cat "$STATE/failed" 2>/dev/null)" ]; then
    [ -f "$STATE/pending" ] && rollback "$old" "$new"
    say "$(short "$new") failed before, waiting for a newer commit"
    exit 0
  fi

  # A version without this script could never be updated again.
  repo_git cat-file -e "$new:deploy/update.sh" 2>/dev/null \
    || blocked "$old" "$new" "that version has no auto-update support"
  preflight "$old" "$new"

  say "updating $(short "$old") -> $(short "$new")"
  printf '%s\n' "$old" > "$STATE/pending"
  if ! repo_git checkout -q -B "$BRANCH" "$new"; then
    rm -f "$STATE/pending"
    blocked "$old" "$new" "git checkout failed"
  fi
  if run_install 2>&1 | tee "$STATE/last.log"; then
    printf '%s\n' "$new" > "$STATE/deployed"
    rm -f "$STATE/pending" "$STATE/failed" "$STATE/blocked"
    say "updated to $(short "$new")"
    notify updated "$old" "$new" "$(repo_git log -1 --format=%s "$new")"
  else
    printf '%s\n' "$new" > "$STATE/failed"
    rollback "$old" "$new"
  fi
}

# One line, so bash has read all of it before the checkout replaces this file.
main "$@"; exit
