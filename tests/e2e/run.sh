#!/usr/bin/env bash
# End-to-end: a throwaway systemd host in a container. Sends nothing to
# Telegram and never leaves the container, apart from pip and apt.
#   BASE=ubuntu:22.04 tests/e2e/run.sh    # another distribution
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NAME="dwellerd-e2e-$$"
BASE="${BASE:-debian:12}"
IMAGE="dwellerd-e2e:${BASE//[:\/]/-}"

docker build -q --build-arg "BASE=$BASE" -t "$IMAGE" "$ROOT/tests/e2e" >/dev/null
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$NAME" --privileged --cgroupns=private \
  --tmpfs /run --tmpfs /run/lock "$IMAGE" >/dev/null

# Tracked and new files only: never the local config.yaml with its token.
docker exec "$NAME" mkdir /src
(cd "$ROOT" && git ls-files -co --exclude-standard -z | tar --null -T - -cf -) \
  | docker exec -i "$NAME" tar -xf - -C /src --no-same-owner
docker exec "$NAME" bash /src/tests/e2e/scenario.sh
