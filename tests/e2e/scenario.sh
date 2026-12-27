#!/usr/bin/env bash
# Runs inside the container started by run.sh.
set -euo pipefail
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com
INSTALLED=/opt/dwellerd

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
fail() {
  printf '\033[31mFAIL: %s\033[0m\n' "$*"
  journalctl -u dwellerd -u dwellerd-update -n 60 --no-pager || true
  exit 1
}
trap 'fail "line $LINENO"' ERR
head_of() { git -c safe.directory='*' -C "$1" rev-parse HEAD; }
pid() { systemctl show -p MainPID --value dwellerd; }
publish() { git -C /src add -A; git -C /src commit -q -m "$1"; git -C /src push -q origin HEAD:stable; }
wait_head() {  # wait_head <commit> <seconds>
  for _ in $(seq "$2"); do
    if [ "$(head_of $INSTALLED)" = "$1" ] && [ ! -e /var/lib/dwellerd-update/pending ]; then return 0; fi
    sleep 1
  done
  return 1
}

for _ in $(seq 60); do
  case "$(systemctl is-system-running 2>/dev/null || true)" in running|degraded) break ;; esac
  sleep 1
done
systemctl start ssh

git init -q --bare /srv/dwellerd.git
git -C /src init -q -b main
git -C /src remote add origin /srv/dwellerd.git
publish "first"
SETUP=(admin@localhost -- --repo=/srv/dwellerd.git)
git config --system --add safe.directory '*'

step "remote.sh installs, configures and enables updates on a bare host"
expect /src/tests/e2e/wizard.exp "${SETUP[@]}"
systemctl is-active --quiet dwellerd

step "the service user can draw charts, and the summary has something to say"
grep -q 'at: \["09:00", "21:00"\]' /etc/dwellerd/config.yaml
cat > /tmp/draw.py <<'PY'
import asyncio
from dwellerd.summary import draw
png = asyncio.run(draw({"kind": "errors", "title": "t", "subtitle": "s",
                        "counts": [[0, 1], [60, 5]], "step": 60}))
assert png and png.startswith(b"\x89PNG"), png
PY
(cd $INSTALLED && runuser -u dwellerd -- env PYTHONPATH=$INSTALLED .venv/bin/python /tmp/draw.py)
dwellerd report --print > /tmp/report
grep -q "GB free" /tmp/report || { cat /tmp/report; fail "no summary"; }
systemctl is-active --quiet dwellerd-update.timer
systemctl is-enabled --quiet dwellerd-update.timer
[ "$(stat -c '%U:%G %a' /etc/dwellerd/config.yaml)" = "root:dwellerd 640" ]
[ "$(ps -o user= -p "$(pid)")" = dwellerd ]
if compgen -G '/tmp/tmp.*' >/dev/null; then fail "bootstrap.sh was left in /tmp"; fi

step "the dwellerd command works from anywhere"
(cd / && dwellerd --version && dwellerd mute 1h cpu && dwellerd mutes | grep cpu)
(cd / && dwellerd unmute && dwellerd config --validate)
[ "$(stat -c %U /var/lib/dwellerd/dwellerd.sqlite)" = dwellerd ]

step "running it again keeps the config"
config="$(sha256sum /etc/dwellerd/config.yaml)"
expect /src/tests/e2e/wizard.exp "${SETUP[@]}" | tee /tmp/again
grep -q "dwellerd is installed in $INSTALLED" /tmp/again
[ "$(sha256sum /etc/dwellerd/config.yaml)" = "$config" ]

step "the timer picks up a new commit by itself"
old="$(pid)"
echo '# v2' >> /src/dwellerd/daemon.py
publish "second"
good="$(head_of /src)"
wait_head "$good" 180
[ "$(pid)" != "$old" ]
systemctl is-active --quiet dwellerd
grep -q "updated to ${good:0:7}" <<<"$(journalctl -u dwellerd-update --no-pager)"

# The commit is in place before the run ends: it still has to report.
for _ in $(seq 30); do
  if [ "$(systemctl show -p ActiveState --value dwellerd-update)" = inactive ]; then break; fi
  sleep 1
done
[ ! -e /run/dwellerd-updating ]

step "a version that crashes on start is rolled back"
sed -i 's/^    async def run(self) -> None:$/&\n        raise RuntimeError("e2e crash")/' /src/dwellerd/daemon.py
grep -q 'e2e crash' /src/dwellerd/daemon.py
publish "broken"
bad="$(head_of /src)"
if make -C $INSTALLED update; then fail "a broken update reported success"; fi
[ "$(head_of $INSTALLED)" = "$good" ]
[ "$(cat /var/lib/dwellerd-update/failed)" = "$bad" ]
sleep 12
systemctl is-active --quiet dwellerd
systemctl start dwellerd-update        # the next tick leaves it alone
[ "$(head_of $INSTALLED)" = "$good" ]

step "the fix goes out, with changed units and dependencies"
sed -i '/e2e crash/d' /src/dwellerd/daemon.py
echo 'iniconfig' >> /src/requirements.txt
sed -i 's/^OnUnitInactiveSec=.*/OnUnitInactiveSec=7min/' /src/deploy/dwellerd-update.timer
publish "fixed"
systemctl start dwellerd-update
[ "$(head_of $INSTALLED)" = "$(head_of /src)" ]
$INSTALLED/.venv/bin/python -c 'import iniconfig'
grep -q 7min /etc/systemd/system/dwellerd-update.timer
grep -q -- '--branch=stable' /etc/systemd/system/dwellerd-update.service
systemctl is-active --quiet dwellerd

step "a checkout owned by a normal user stays theirs"
chown -R admin:admin $INSTALLED
echo '# v5' >> /src/dwellerd/daemon.py
publish "fifth"
systemctl start dwellerd-update
[ "$(head_of $INSTALLED)" = "$(head_of /src)" ]
[ "$(stat -c %U $INSTALLED/dwellerd/daemon.py)" = admin ]

step "auto-update can be turned off, and uninstall leaves nothing running"
bash $INSTALLED/deploy/install.sh --no-auto-update
[ ! -e /etc/systemd/system/dwellerd-update.timer ]
systemctl is-active --quiet dwellerd
bash $INSTALLED/deploy/install.sh --auto-update --branch=stable
bash $INSTALLED/deploy/uninstall.sh --purge
[ ! -e /etc/systemd/system/dwellerd-update.timer ] && [ ! -e /var/lib/dwellerd-update ]
[ ! -e /usr/local/bin/dwellerd ]
if systemctl is-active --quiet dwellerd; then fail "still running"; fi

printf '\n\033[32mall end-to-end scenarios passed\033[0m\n'
