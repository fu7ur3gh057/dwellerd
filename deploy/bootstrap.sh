#!/usr/bin/env bash
# Get this host to a running, configured, self-updating dwellerd, whatever
# state it is in now. Runs on the host as root; deploy/remote.sh sends it
# there over SSH. Safe to re-run.
#
#   --branch=stable     branch to install and follow
#   --as-root           run the daemon as root (hosts with panel ACLs)
#   --reconfigure       run the setup wizard even if a config exists
#   --no-auto-update    install only, do not follow the branch
#   --repo=URL --dir=/opt/dwellerd    for a fresh install
set -euo pipefail
umask 022

SERVICE=dwellerd
REPO=https://github.com/fu7ur3gh057/dwellerd.git
DIR=/opt/dwellerd
BRANCH=stable
CONFIG=/etc/dwellerd/config.yaml
UPDATE_STATE=/var/lib/dwellerd-update
RECONFIGURE=ask
AUTO=1
AS_ROOT=0

red()   { printf '\033[31m%s\033[0m\n' "$*"; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
info()  { printf '  %s\n' "$*"; }
die()   { red "$*" >&2; exit 1; }

find_python() {
  local p
  for p in python3 python3.14 python3.13 python3.12 python3.11; do
    if "$p" -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      command -v "$p"; return 0
    fi
  done
  return 1
}

install_packages() {
  if command -v apt-get >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q git sudo ca-certificates python3 python3-venv
    # Ubuntu 22.04 ships 3.10 by default and 3.11 next to it.
    find_python >/dev/null || apt-get install -y -q python3.11 python3.11-venv || true
  elif command -v dnf >/dev/null; then
    dnf install -y -q git sudo python3
    find_python >/dev/null || dnf install -y -q python3.11 || true
  fi
}

repo_git() {
  local owner
  owner="$(stat -c %u "$DIR")"
  if [ "$owner" = 0 ]; then
    env GIT_TERMINAL_PROMPT=0 git -C "$DIR" "$@"
  else
    sudo -H -u "#$owner" env GIT_TERMINAL_PROMPT=0 git -C "$DIR" "$@"
  fi
}

main() {
  local arg installed=0 dir answer head
  for arg in "$@"; do
    case "$arg" in
      --branch=*) BRANCH="${arg#*=}" ;;
      --repo=*) REPO="${arg#*=}" ;;
      --dir=*) DIR="${arg#*=}" ;;
      --as-root) AS_ROOT=1 ;;
      --reconfigure) RECONFIGURE=yes ;;
      --no-auto-update) AUTO=0 ;;
      *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
  done
  case "$BRANCH" in
    ""|-*|*[!A-Za-z0-9._/-]*) echo "bad branch name: $BRANCH" >&2; exit 2 ;;
  esac
  [ "$(id -u)" -eq 0 ] || die "run me as root"
  [ -d /run/systemd/system ] || die "this host does not run systemd"

  # ── what is here already ───────────────────────────────────────────────
  if systemctl cat "$SERVICE.service" >/dev/null 2>&1; then
    installed=1
    dir="$(systemctl show -p WorkingDirectory --value "$SERVICE")"
    green "dwellerd is installed in $dir ($(systemctl is-active "$SERVICE" || true))"
    [ "$(systemctl show -p User --value "$SERVICE")" = root ] && AS_ROOT=1
    if [ -e "$dir/.git" ]; then
      DIR="$dir"
    else
      info "$dir is not a git checkout; installing to $DIR instead"
    fi
  else
    info "dwellerd is not installed, installing it to $DIR"
  fi

  if ! command -v git >/dev/null || ! command -v sudo >/dev/null || ! find_python >/dev/null; then
    info "installing git, sudo and python"
    install_packages
  fi
  command -v git >/dev/null && command -v sudo >/dev/null || die "git and sudo are required"
  find_python >/dev/null || die "python 3.11 or newer (with venv) is required"

  # Keep the update timer out while we work on the same checkout.
  mkdir -p "$UPDATE_STATE"
  chmod 700 "$UPDATE_STATE"
  exec 9>"$UPDATE_STATE/lock"
  flock -w 900 9 || die "an update is still running, try again later"

  # ── the code ───────────────────────────────────────────────────────────
  if [ -e "$DIR/.git" ]; then
    repo_git fetch -q origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH" \
      || die "cannot fetch branch $BRANCH"
    [ -z "$(repo_git status --porcelain --untracked-files=no)" ] \
      || die "there are local changes in $DIR — commit or drop them first"
    head="$(repo_git rev-parse HEAD)"
    if [ "$head" != "$(cat "$UPDATE_STATE/deployed" 2>/dev/null || true)" ] \
       && [ -z "$(repo_git branch -r --contains "$head")" ]; then
      die "there are unpushed commits in $DIR — push or drop them first"
    fi
    repo_git cat-file -e "origin/$BRANCH:deploy/update.sh" 2>/dev/null \
      || die "branch $BRANCH is too old: it has no auto-update support"
    repo_git checkout -q -B "$BRANCH" "origin/$BRANCH"
  else
    [ ! -e "$DIR" ] || [ -z "$(ls -A "$DIR")" ] || die "$DIR exists and is not a git checkout"
    GIT_TERMINAL_PROMPT=0 git clone -q --branch "$BRANCH" "$REPO" "$DIR" \
      || die "cannot clone branch $BRANCH of $REPO"
  fi
  green "code: $BRANCH at $(repo_git log -1 --format='%h %s')"

  # ── the config ─────────────────────────────────────────────────────────
  if [ ! -f "$CONFIG" ]; then
    RECONFIGURE=yes
    if [ "$installed" -eq 1 ]; then info "$CONFIG is missing"; fi
  elif [ "$RECONFIGURE" = ask ]; then
    RECONFIGURE=no
    if [ -t 0 ]; then
      read -r -p "  $CONFIG exists. Run the setup wizard again? [y/N] " answer || answer=""
      case "$answer" in [yYдД]*) RECONFIGURE=yes ;; esac
    fi
  fi
  if [ "$RECONFIGURE" = yes ]; then
    # The wizard needs the dependencies, and install.sh needs the config.
    if [ ! -x "$DIR/.venv/bin/python" ]; then "$(find_python)" -m venv "$DIR/.venv"; fi
    "$DIR/.venv/bin/python" -m pip install -q -r "$DIR/requirements.txt"
    install -d -m 750 "$(dirname "$CONFIG")"
    (cd "$DIR" && PYTHONUTF8=1 .venv/bin/python -m dwellerd -c "$CONFIG" setup) \
      || die "setup was not finished; run this again to continue"
  fi
  (cd "$DIR" && [ -x .venv/bin/python ] \
     && .venv/bin/python -m dwellerd -c "$CONFIG" config --validate) \
    || info "the config could not be validated yet"

  # ── the service ────────────────────────────────────────────────────────
  local args=()
  if [ "$AS_ROOT" -eq 1 ]; then args+=(--as-root); fi
  if [ "$AUTO" -eq 1 ]; then args+=(--auto-update "--branch=$BRANCH")
  else args+=(--no-auto-update); fi
  # A crash loop from before must not count against this start.
  systemctl reset-failed "$SERVICE" 2>/dev/null || true
  bash "$DIR/deploy/install.sh" "${args[@]}"
  repo_git rev-parse HEAD > "$UPDATE_STATE/deployed"
  rm -f "$UPDATE_STATE/pending" "$UPDATE_STATE/failed" "$UPDATE_STATE/blocked"
  green "done"
}

main "$@"; exit
