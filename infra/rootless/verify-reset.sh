#!/usr/bin/env bash
# Start the verify daemon again from nothing: whatever a verification run left
# in it, or changed in it, is gone (docs/ops/provisioning.md, "A verification
# runner daemon"). Run as root, by embry0-verify-reset.timer, by
# provision-verify-daemon.sh, or by hand:
#
#   sudo systemctl start embry0-verify-reset.service
#
# It waits for the runs going on, stops the account's user manager, kills
# every process of the account and of its subordinate ids, makes its
# filesystem anew, starts the daemon and loads the runner images from the
# archives root keeps. While it does, the file `resetting` beside the socket
# tells embry0 that runs wait; at its end `reset` is written anew. If it fails
# there is no socket, or `resetting` stays where the socket could not be closed,
# so no run starts, and a file of root's keeps it so across a reboot until a
# reset ends well.
set -euo pipefail

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  HERE="$(cd "$(dirname "$0")" && pwd)"
  # shellcheck source=infra/rootless/lib.sh
  . "$HERE/lib.sh"
  # shellcheck source=infra/rootless/verify-lib.sh
  . "$HERE/verify-lib.sh"
fi

LOCK=/run/embry0-verify.lock

# Of the file that is there now: a removal takes the file with it, and one who
# waited for it would hold a lock nobody else sees.
take_lock() {
  while :; do
    exec 9>"$LOCK"
    flock -w 7200 9 || die "another provisioning or reset has held $LOCK for two hours"
    ! [ "$LOCK" -ef /dev/fd/9 ] || return 0
  done
}

# The runs going on end first, up to a limit: one that is cut off is run
# again. A run whose command has ended still has its container: embry0 reads its
# output, then sweeps, and between that and the container the sweep cleans with
# there is none for a moment, so none must be seen twice. Only what the daemon says counts them, and a run can make it say
# anything; the limit is what bounds that.
drain() {
  local until=$((SECONDS + VERIFY_RESET_DRAIN_MINUTES * 60)) there none=0
  while [ "$SECONDS" -lt "$until" ]; do
    # A daemon that gives no answer, or one past its limits, is not waited for.
    there="$(DOCKER_SECONDS=20 DOCKER_HOST="unix://$SOCKET" docker ps -aq 2>/dev/null)" || return 0
    if [ -n "$there" ]; then none=0; else none=$((none + 1)); fi
    [ "$none" -lt 2 ] || return 0
    sleep 5
  done
  say "note: going on after $VERIFY_RESET_DRAIN_MINUTES minutes with containers still there"
}

# Making a filesystem in a file something still has mounted, here or in another
# mount namespace, would leave two writers. An unmount lets go of the loop
# device a moment later.
require_detached() { # <file>
  local loops _
  for _ in $(seq 1 20); do
    loops="$(losetup -j "$1")" || die "could not see whether $1 is in use"
    [ -n "$loops" ] || return 0
    sleep 0.5
  done
  die "$1 is still in use: $loops"
}

# The filesystem the daemon's data and the runs' work directories share, of a
# fixed size: a run can fill that and nothing else. Its top is root's, so the
# account can write to the two directories below it alone.
# shellcheck disable=SC2154 # check_settings sets data_bytes
make_filesystem() {
  local new="$VERIFY_DATA_IMAGE.new" free
  if mountpoint -q "$VERIFY_HOME"; then umount "$VERIFY_HOME"; fi
  [ ! -e "$VERIFY_DATA_IMAGE" ] || require_detached "$VERIFY_DATA_IMAGE"
  if [ -e "$VERIFY_DATA_IMAGE" ] && [ "$(stat -c %s "$VERIFY_DATA_IMAGE")" != "$data_bytes" ]; then
    say "$VERIFY_DATA_IMAGE is of another size than VERIFY_DATA_SIZE: making it again"
    rm -f -- "${VERIFY_DATA_IMAGE:?}"
  fi
  if [ ! -e "$VERIFY_DATA_IMAGE" ]; then
    rm -f -- "${new:?}"
    free="$(df --output=avail -B1 "$(dirname "$VERIFY_DATA_IMAGE")" | tail -n 1)"
    [ "$free" -ge $((data_bytes + data_bytes / 10)) ] ||
      die "$(dirname "$VERIFY_DATA_IMAGE") has $((free >> 30))G free: VERIFY_DATA_SIZE ($VERIFY_DATA_SIZE) and a tenth of it more are needed"
    if ! (umask 077 && fallocate -l "$data_bytes" "$new"); then
      rm -f -- "${new:?}"
      die "could not allocate $new"
    fi
    mv "$new" "$VERIFY_DATA_IMAGE"
  fi
  mkfs.ext4 -q -F -E nodiscard "$VERIFY_DATA_IMAGE"
  install -d -m 0755 "$VERIFY_HOME"
  mount "$VERIFY_HOME"
  chown "root:$VERIFY_USER" "$VERIFY_HOME"
  chmod 0750 "$VERIFY_HOME"
  install -d -m 0700 -o "$VERIFY_USER" -g "$VERIFY_USER" "$VERIFY_HOME/docker"
  install -d -m 0755 -o "$VERIFY_USER" -g "$VERIFY_USER" "$VERIFY_HOME/work"
}

wait_for_daemon() {
  local _
  for _ in $(seq 1 90); do
    ! DOCKER_SECONDS=20 docker version >/dev/null 2>&1 || return 0
    sleep 1
  done
  die "the daemon did not start; see: journalctl _UID=$(id -u "$VERIFY_USER")"
}

has_image() { [ "$(DOCKER_SECONDS=20 docker image inspect -f '{{.Id}}' "$1" 2>/dev/null)" = "$1" ]; }

# The images root keeps that the daemon does not have.
load_images() {
  local archive id
  for archive in "$IMAGES_DIR"/*.tar; do
    [ -e "$archive" ] || continue
    id="$(cat "${archive%.tar}.id")"
    ! has_image "$id" || continue
    docker load -q -i "$archive" >/dev/null || die "the daemon did not load $archive"
    has_image "$id" || die "$archive did not give the image $id"
  done
}

# On the disk itself: the host may go down next.
mark_needs_reset() {
  touch "$NEEDS_RESET"
  sync "$NEEDS_RESET" "$(dirname "$NEEDS_RESET")"
}

# With the daemon ready runs go on; without, they find no socket. While the
# socket is not down, `resetting` stays and holds them.
reset_ended() {
  local up=""
  if [ -z "$reset_done" ]; then
    mark_needs_reset || true
    systemctl stop embry0-verify-docker.socket embry0-verify-docker.service || true
    up="$(socket_units_up)"
    if [ -n "$up" ]; then
      echo "$PROG: the reset did not end, and the daemon is still up: $(paste -sd' ' <<<"$up"). embry0 starts no new run while $FRONT_DIR/resetting is there; leave it. See why with systemctl status embry0-verify-docker.socket embry0-verify-docker.service, then reset again: systemctl start embry0-verify-reset.service" >&2
    else
      echo "$PROG: the reset did not end: embry0's socket to the daemon is closed, and no run starts until a reset ends well" >&2
    fi
  fi
  [ -n "$up" ] || rm -f -- "${FRONT_DIR:?}/resetting"
  rm -rf -- "${DOCKER_CONFIG:?}"
}

# From here to reset_daemon's end embry0's runs wait.
begin_reset() {
  reset_done=""
  DOCKER_CONFIG="$(mktemp -d)" # empty: no registry login of root's goes to this daemon
  export DOCKER_CONFIG
  trap reset_ended EXIT
  install -d -m 0755 "$FRONT_DIR"
  touch "$FRONT_DIR/resetting"
  drain
  mark_needs_reset
}

reset_daemon() {
  local uid
  uid="$(id -u "$VERIFY_USER")"
  stop_account "$uid"
  make_filesystem
  rm -rf -- "${BACK_DIR:?}"
  install -d -m 0750 -o "$VERIFY_USER" -g "$VERIFY_USER" "$BACK_DIR"
  systemctl start "user@$uid.service"
  # The one time root uses the daemon's own socket: the directory is new, and
  # nothing of the account's runs but what root's units start.
  export DOCKER_HOST="unix://$BACK_DIR/docker.sock"
  wait_for_daemon
  require_rootless_daemon
  load_images
  rm -f -- "${NEEDS_RESET:?}"
  systemctl start embry0-verify-docker.socket
  touch "$FRONT_DIR/reset"
  reset_done=1
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  [ "$(id -u)" = 0 ] || die "run as root"
  take_lock
  [ -e "$CONF" ] || die "no $CONF: run provision-verify-daemon.sh"
  load_settings
  check_settings
  begin_reset
  reset_daemon
  say "the verify daemon was started again from nothing"
fi
