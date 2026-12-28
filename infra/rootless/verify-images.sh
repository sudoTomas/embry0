#!/usr/bin/env bash
# Load the runner images root keeps that are gone from the verify daemon: a run
# can remove any of them, and every later run of the repositories that use it
# would fail until the next reset. Run as root each minute by
# embry0-verify-images.timer. It stands back while the daemon is being reset or
# set up.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROG=verify-images
# shellcheck source=infra/rootless/lib.sh
. "$HERE/lib.sh"
# shellcheck source=infra/rootless/verify-lib.sh
. "$HERE/verify-lib.sh"
# shellcheck source=infra/rootless/verify-reset.sh
. "$HERE/verify-reset.sh"

restore_images() {
  exec 9>"$LOCK"
  flock -n 9 || return 0
  [ -e "$BACK_DIR/docker.sock" ] || return 0
  DOCKER_CONFIG="$(mktemp -d)" # empty, as at a reset
  export DOCKER_CONFIG DOCKER_HOST="unix://$BACK_DIR/docker.sock"
  trap 'rm -rf -- "${DOCKER_CONFIG:?}"' EXIT
  load_images
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  [ "$(id -u)" = 0 ] || die "run as root"
  restore_images
fi
