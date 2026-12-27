#!/usr/bin/env bash
# Set up dwellerd on another host over SSH. Run it on your own machine:
#
#   make remote                                   # asks for everything
#   ./deploy/remote.sh root@203.0.113.7 -p 2222 -i ~/.ssh/id_ed25519
#
# Asks for the SSH details, logs in, checks whether dwellerd is installed,
# installs it if not, runs the setup wizard and turns on auto-update.
# Options after `--` go to deploy/bootstrap.sh: -- --branch=main --as-root
#
# Passwords are asked for by ssh and sudo themselves; this script never sees
# or stores them.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="" PORT="" KEY=""

die() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }
ask() {  # ask <prompt> <default>
  local answer
  read -r -p "  $1${2:+ [$2]}: " answer || die "cancelled"
  printf '%s' "${answer:-$2}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    -p) PORT="${2:?-p needs a port}"; shift 2 ;;
    -i) KEY="${2:?-i needs a file}"; shift 2 ;;
    --) shift; break ;;
    -*) echo "unknown option: $1" >&2; exit 2 ;;
    *) TARGET="$1"; shift ;;
  esac
done

if [ -z "$TARGET" ]; then
  [ -t 0 ] || die "usage: remote.sh user@host [-p port] [-i key]"
  host="$(ask "Host (address or name from ~/.ssh/config)" "")"
  case "$host" in ""|-*|*[[:space:]]*) die "bad host: '$host'" ;; esac
  if [[ "$host" == *@* ]]; then
    TARGET="$host"
  else
    # ~/.ssh/config may already know the user and port.
    known="$(ssh -G "$host" 2>/dev/null || true)"
    user="$(awk '$1 == "user" {print $2; exit}' <<<"$known")"
    [ "$user" != "$(id -un)" ] || user=""
    TARGET="$(ask "User" "${user:-root}")@$host"
  fi
  if [ -z "$PORT" ]; then
    known="$(ssh -G "$TARGET" 2>/dev/null || true)"
    PORT="$(ask "Port" "$(awk '$1 == "port" {print $2; exit}' <<<"$known")")"
  fi
  [ -n "$KEY" ] || KEY="$(ask "Key file (empty = default keys or password)" "")"
fi

case "$TARGET" in -*|*[[:space:]]*) die "bad target: '$TARGET'" ;; esac
case "$PORT" in *[!0-9]*) die "bad port: '$PORT'" ;; esac
KEY="${KEY/#\~/$HOME}"
[ -z "$KEY" ] || [ -f "$KEY" ] || die "no such key file: $KEY"

# One connection for all steps, so a password is typed once. The path is
# short because a socket path is limited to about 100 characters.
SOCKET_DIR="$(mktemp -d /tmp/dwellerd-ssh.XXXXXX)"
OPTS=(-o ControlMaster=auto -o "ControlPath=$SOCKET_DIR/s" -o ControlPersist=60
      -o ConnectTimeout=15 -o ServerAliveInterval=30)
[ -z "$PORT" ] || OPTS+=(-p "$PORT")
[ -z "$KEY" ] || OPTS+=(-i "$KEY")
cleanup() {
  ssh "${OPTS[@]}" -O exit "$TARGET" 2>/dev/null || true
  rm -rf "$SOCKET_DIR"
}
trap cleanup EXIT

echo "connecting to $TARGET"
# shellcheck disable=SC2016  # expanded on the remote side
FILE="$(ssh "${OPTS[@]}" "$TARGET" \
        'f=$(mktemp) && cat > "$f" && printf "%s\n" "$f"' < "$HERE/bootstrap.sh" | tail -n 1)" \
  || die "cannot connect to $TARGET"
case "$FILE" in /*) ;; *) die "unexpected answer from the host: '$FILE'" ;; esac

ARGS=""
[ $# -eq 0 ] || ARGS="$(printf ' %q' "$@")"
FILE="$(printf '%q' "$FILE")"
TTY=()
[ ! -t 0 ] || TTY=(-t)
# `-t` gives the setup wizard and sudo's password prompt a terminal.
ssh "${OPTS[@]}" ${TTY[@]+"${TTY[@]}"} "$TARGET" \
  "if [ \$(id -u) -eq 0 ]; then bash $FILE$ARGS; else sudo bash $FILE$ARGS; fi; rc=\$?; rm -f $FILE; exit \$rc"
