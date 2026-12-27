#!/usr/bin/env bash
# Install dwellerd as a systemd service.
#
#   sudo ./deploy/install.sh              # run as a dedicated `dwellerd` user
#   sudo ./deploy/install.sh --as-root    # run as root (for hosts where
#                                         # panel ACLs block any other user)
#   ... --auto-update [--branch=stable]   # follow a git branch from now on
#   ... --no-auto-update                  # stop following it
#
# Without either flag, auto-update stays as it is.
# Idempotent: safe to re-run after a `git pull` to pick up new code.
set -euo pipefail

SERVICE=dwellerd
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR=/etc/dwellerd
STATE_DIR=/var/lib/dwellerd
UNIT_PATH="/etc/systemd/system/${SERVICE}.service"
COMMAND=/usr/local/bin/dwellerd
UPDATE_SERVICE="/etc/systemd/system/${SERVICE}-update.service"
UPDATE_TIMER="/etc/systemd/system/${SERVICE}-update.timer"
AS_ROOT=0
AUTO_UPDATE=keep
BRANCH=""

for arg in "$@"; do
  case "$arg" in
    --as-root) AS_ROOT=1 ;;
    --auto-update) AUTO_UPDATE=on ;;
    --no-auto-update) AUTO_UPDATE=off ;;
    --branch=*) BRANCH="${arg#*=}" ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

red()   { printf '\033[31m%s\033[0m\n' "$*"; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
info()  { printf '  %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { red "run me with sudo"; exit 1; }
case "$BRANCH" in
  -*|*[!A-Za-z0-9._/-]*) red "bad branch name: $BRANCH"; exit 2 ;;
esac
command -v systemctl >/dev/null || { red "systemd not found — this host cannot run the service"; exit 1; }

# ── the service user ─────────────────────────────────────────────────────
if [ "$AS_ROOT" -eq 1 ]; then
  RUN_USER=root
  RUN_GROUP=root
  SUPP_GROUPS=""
  info "running as root (--as-root)"
else
  RUN_USER=dwellerd
  RUN_GROUP=dwellerd
  if ! id -u "$RUN_USER" >/dev/null 2>&1; then
    useradd --system --shell /usr/sbin/nologin --home-dir "$STATE_DIR" \
            --no-create-home "$RUN_USER"
    green "created system user $RUN_USER"
  fi
  # Only add groups that actually exist on this host: `docker` is absent on
  # a box without docker, and usermod fails the whole install on a missing
  # group rather than skipping it.
  SUPP=""
  for group in docker systemd-journal adm; do
    if getent group "$group" >/dev/null 2>&1; then
      usermod -aG "$group" "$RUN_USER"
      SUPP="${SUPP:+$SUPP }$group"
    fi
  done
  # systemd's SupplementaryGroups= is whitespace-separated. A comma-joined
  # value is interpreted as one literal group name and fails with 216/GROUP.
  SUPP_GROUPS="$SUPP"
  info "groups: ${SUPP_GROUPS:-none}"
fi

# ── directories ──────────────────────────────────────────────────────────
install -d -m 750 -o "$RUN_USER" -g "$RUN_GROUP" "$STATE_DIR"
install -d -m 750 -o root -g "$RUN_GROUP" "$CONFIG_DIR"

# ── the virtualenv ───────────────────────────────────────────────────────
if [ ! -x "$INSTALL_DIR/.venv/bin/python" ]; then
  info "creating the virtualenv"
  # The distribution's python3 may be too old with a newer one next to it.
  PYTHON=""
  for candidate in python3 python3.14 python3.13 python3.12 python3.11; do
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      PYTHON="$candidate"
      break
    fi
  done
  [ -n "$PYTHON" ] || { red "python 3.11 or newer is required"; exit 1; }
  "$PYTHON" -m venv "$INSTALL_DIR/.venv"
fi
"$INSTALL_DIR/.venv/bin/pip" install -q --upgrade pip
"$INSTALL_DIR/.venv/bin/pip" install -q -r "$INSTALL_DIR/requirements.txt"
green "dependencies installed"

# ── the config ───────────────────────────────────────────────────────────
if [ ! -f "$CONFIG_DIR/config.yaml" ]; then
  if [ -f "$INSTALL_DIR/config.yaml" ]; then
    install -m 640 -o root -g "$RUN_GROUP" "$INSTALL_DIR/config.yaml" "$CONFIG_DIR/config.yaml"
    green "copied config.yaml to $CONFIG_DIR/"
  else
    red "no config found — run: $INSTALL_DIR/.venv/bin/python -m dwellerd setup"
    exit 1
  fi
else
  # Re-assert ownership: it holds a bot token, and a previous run as a
  # different user may have left it readable.
  chown root:"$RUN_GROUP" "$CONFIG_DIR/config.yaml"
  chmod 640 "$CONFIG_DIR/config.yaml"
  info "keeping the existing $CONFIG_DIR/config.yaml"
fi

# Point the database at the state dir; a config written in dev mode carries
# a path inside the checkout, which the service user cannot write to.
if grep -qE '^\s*db_path:' "$CONFIG_DIR/config.yaml"; then
  sed -i -E "s|^\s*db_path:.*|db_path: \"$STATE_DIR/dwellerd.sqlite\"|" "$CONFIG_DIR/config.yaml"
else
  printf '\ndb_path: "%s/dwellerd.sqlite"\n' "$STATE_DIR" >> "$CONFIG_DIR/config.yaml"
fi

# ── preflight ────────────────────────────────────────────────────────────
info "checking that $RUN_USER can read the config"
if ! sudo -u "$RUN_USER" test -r "$CONFIG_DIR/config.yaml"; then
  red "$RUN_USER cannot read $CONFIG_DIR/config.yaml"
  exit 1
fi
if [ "$AS_ROOT" -eq 0 ] && command -v docker >/dev/null; then
  if sudo -u "$RUN_USER" docker info >/dev/null 2>&1; then
    info "docker: reachable as $RUN_USER"
  else
    red "docker is installed but $RUN_USER cannot reach it."
    red "Add it to the docker group and re-run:  usermod -aG docker $RUN_USER"
  fi
fi

# ── the `dwellerd` command ───────────────────────────────────────────────
if [ ! -e "$COMMAND" ] || grep -q 'dwellerd/deploy/install.sh' "$COMMAND"; then
  # Written aside and moved, in case someone is running it right now.
  cat > "$COMMAND.new" <<EOF
#!/bin/sh
# Written by dwellerd/deploy/install.sh
export DWELLERD_CONFIG="\${DWELLERD_CONFIG:-$CONFIG_DIR/config.yaml}"
export PYTHONPATH="$INSTALL_DIR" PYTHONDONTWRITEBYTECODE=1
exec "$INSTALL_DIR/.venv/bin/python" -m dwellerd "\$@"
EOF
  chmod 755 "$COMMAND.new"
  mv "$COMMAND.new" "$COMMAND"
  info "command: sudo dwellerd --help"
else
  info "keeping $COMMAND, it is not ours"
fi

# ── the unit ─────────────────────────────────────────────────────────────
sed -e "s|__USER__|$RUN_USER|g" \
    -e "s|__GROUP__|$RUN_GROUP|g" \
    -e "s|__SUPP_GROUPS__|$SUPP_GROUPS|g" \
    -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    "$INSTALL_DIR/deploy/dwellerd.service" > "$UNIT_PATH"
# An empty SupplementaryGroups= is a parse error, not a no-op.
[ -n "$SUPP_GROUPS" ] || sed -i '/^SupplementaryGroups=$/d' "$UNIT_PATH"
chmod 644 "$UNIT_PATH"

systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1 || true
systemctl restart "$SERVICE"
sleep 2

if systemctl is-active --quiet "$SERVICE"; then
  green "$SERVICE is running"
  echo
  info "logs:    journalctl -u $SERVICE -f"
  info "status:  systemctl status $SERVICE"
  info "config:  $CONFIG_DIR/config.yaml  (restart after editing)"
else
  red "$SERVICE failed to start:"
  journalctl -u "$SERVICE" -n 30 --no-pager
  exit 1
fi

# ── auto-update ──────────────────────────────────────────────────────────
# Last, so a failure here never leaves the daemon itself uninstalled.
if [ "$AUTO_UPDATE" = keep ] && [ -f "$UPDATE_SERVICE" ]; then
  # Render the units again: a new version may have changed them.
  AUTO_UPDATE=on
  [ -n "$BRANCH" ] || BRANCH="$(sed -n 's/^ExecStart=.*--branch=\([^ ]*\).*/\1/p' "$UPDATE_SERVICE")"
fi
case "$AUTO_UPDATE" in
  on)
    BRANCH="${BRANCH:-stable}"
    sed -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" -e "s|__BRANCH__|$BRANCH|g" \
        "$INSTALL_DIR/deploy/dwellerd-update.service" > "$UPDATE_SERVICE"
    cp "$INSTALL_DIR/deploy/dwellerd-update.timer" "$UPDATE_TIMER"
    chmod 644 "$UPDATE_SERVICE" "$UPDATE_TIMER"
    systemctl daemon-reload
    systemctl enable "$SERVICE-update.timer" >/dev/null 2>&1
    systemctl restart "$SERVICE-update.timer"
    info "updates: following branch $BRANCH  (journalctl -u $SERVICE-update)"
    ;;
  off)
    if [ -f "$UPDATE_TIMER" ]; then
      systemctl disable --now "$SERVICE-update.timer" >/dev/null 2>&1 || true
      rm -f "$UPDATE_SERVICE" "$UPDATE_TIMER"
      systemctl daemon-reload
    fi
    info "updates: off"
    ;;
esac
