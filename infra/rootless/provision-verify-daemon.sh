#!/usr/bin/env bash
# Stand up the dedicated rootless Docker daemon that runs the local_runner
# verification runs: a repository's own command, with a Docker socket, on a
# head an agent pushed. Run as root on the deploy host, then check it:
#
#   sudo VERIFY_BLOCKED_PROBES="192.0.2.10:22" infra/rootless/provision-verify-daemon.sh
#   sudo infra/rootless/provision-verify-daemon.sh --check
#
# What it does, and why, is in docs/ops/provisioning.md ("A verification
# runner daemon"). In short: an unprivileged account, in no other group, runs
# dockerd under rootlesskit. A run that breaks out of its container is that
# account, so what holds it is set by root and out of the account's reach: the
# units and the configuration, the host's egress rules, what its processes may
# see of the host, the ceilings on its slice, a filesystem of a fixed size, and
# a reset that starts it all again from nothing.
#
#   (nothing)             set it up, or apply changed settings; resets the daemon
#   --drop NAME=value     with that: take one value off a list setting
#   --drop NAME           with that: put a single setting back to its default
#   --add-image <archive> keep a runner image (`docker save`), loaded within a minute
#   --reset               start the daemon again from nothing, now
#   --refresh-addresses   take in the host's addresses as they are now; resets nothing
#   --check               check every control; do not use a daemon that fails
#   --remove              take all of it down
#
# The settings are environment variables, each documented in that section. They
# are kept in /etc/embry0/verify.conf: one that is not given stays as it was,
# and what is given for a list is added to it.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=infra/rootless/lib.sh
. "$HERE/lib.sh"
# shellcheck source=infra/rootless/verify-lib.sh
. "$HERE/verify-lib.sh"
# shellcheck source=infra/rootless/verify-reset.sh
. "$HERE/verify-reset.sh"
# shellcheck source=infra/rootless/verify-check.sh
. "$HERE/verify-check.sh"

[ "$(id -u)" = 0 ] || die "run as root"

FSTAB_LINE_OPTIONS="ext4 loop,nodev,nosuid,nofail"

require_provisioned() { [ -e "$CONF" ] || die "no $CONF: set the daemon up first"; }

add_image() { # <archive>
  local id name
  [ -f "$1" ] || die "no archive $1"
  install -d -m 0700 "$IMAGES_DIR"
  install -m 0600 "$1" "$IMAGES_DIR/new.part"
  id="$(archive_image_id "$IMAGES_DIR/new.part")" || {
    rm -f -- "${IMAGES_DIR:?}/new.part"
    exit 1
  }
  name="${id#sha256:}"
  echo "$id" >"$IMAGES_DIR/$name.id"
  mv "$IMAGES_DIR/new.part" "$IMAGES_DIR/$name.tar"
  say "kept: runner_image: $id. It is loaded within a minute, and at each reset"
}

# The account's slice names the host's own addresses, which a new network or a
# rotated IPv6 address changes. systemd applies a slice's limits to what runs in
# it when it reads the file again.
refresh_addresses() {
  local uid path
  uid="$(id -u "$VERIFY_USER")" || die "no account $VERIFY_USER"
  path="$ETC/systemd/system/user-$uid.slice.d/50-embry0-verify.conf"
  [ -e "$path" ] || die "no $path: set the daemon up again"
  if ! (umask 077 && render_user_slice >"$path.new"); then
    rm -f -- "${path:?}.new"
    die "$path stays as it was"
  fi
  mv "$path.new" "$path"
  systemctl daemon-reload
  systemctl start embry0-verify-egress-again.service
  say "the host's addresses are taken in"
}

# Each step can be done again: a removal that failed half way is run again. The
# settings, which say whose account this is, go last.
remove() {
  local uid tool
  uid="$(id -u "$VERIFY_USER" 2>/dev/null || true)"
  [ -z "$uid" ] || remove_account "$uid"
  sed -i "\\| $VERIFY_HOME $FSTAB_LINE_OPTIONS|d" "$ETC/fstab"
  for tool in cron at; do
    [ ! -e "$ETC/$tool.deny" ] || sed -i "/^$VERIFY_USER\$/d" "$ETC/$tool.deny"
  done
  systemctl daemon-reload
  rm -f -- "${VERIFY_DATA_IMAGE:?}"
  rm -rf -- "${IMAGES_DIR:?}"
  rm -rf -- "${FRONT_DIR:?}"
  rm -rf -- "${BACK_DIR:?}"
  rm -f -- "${NEEDS_RESET:?}"
  # systemd's record of the last reset, for Persistent=.
  rm -f -- "${TIMER_STAMPS:?}/stamp-embry0-verify-reset.timer"
  rm -f -- "${CONF:?}"
  rmdir --ignore-fail-on-non-empty "$CONF_DIR" "$VERIFY_HOME" 2>/dev/null || true
  rm -f -- "${LOCK:?}"
  say "removed. Take the overlay and VERIFY_RUNNER_GID out of infra/.env too"
}

remove_account() { # <uid>
  local uid=$1 path
  systemctl disable --now embry0-verify-reset.timer embry0-verify-images.timer embry0-verify-egress-again.timer embry0-verify-docker.socket || true
  systemctl stop embry0-verify-reset.service embry0-verify-images.service 2>/dev/null || true
  loginctl disable-linger "$VERIFY_USER" || true
  stop_account "$uid"
  if mountpoint -q "$VERIFY_HOME"; then umount "$VERIFY_HOME"; fi
  # The rules go last of what holds the account, and only once it is stopped.
  systemctl disable --now embry0-verify-egress.service || true
  "$HERE/verify-egress.sh" --remove
  while read -r _ path _; do
    [ "$path" = "$CONF" ] || rm -f -- "${path:?}"
  done < <(files "$uid")
  rm -f -- "${ETC:?}/systemd/user/default.target.wants/embry0-verify-dockerd.service"
  rmdir --ignore-fail-on-non-empty "$ETC/systemd/system/user@$uid.service.d" "$ETC/systemd/system/user-$uid.slice.d" "$LIB_DIR" 2>/dev/null || true
  systemctl daemon-reload
  userdel "$VERIFY_USER"
}

# All that refuses the host as it is: asked before the lock, whose file would
# be the first change.
require_host() {
  require_rootless_host ip6tables iptables-restore ip6tables-restore ip mkfs.ext4 setpriv ss flock findmnt losetup systemd-run
  [ -x /usr/lib/systemd/systemd-socket-proxyd ] || die "missing: /usr/lib/systemd/systemd-socket-proxyd, of systemd"
  # shellcheck disable=SC2086 # one --drop for each
  [ -z "$VERIFY_RESERVED_PORTS" ] || denies_ports ||
    die "VERIFY_RESERVED_PORTS: this host's systemd is built without BPF (systemctl --version says -BPF_FRAMEWORK) and would refuse the account none of them. Provision again without, and with this if they were kept before:$(printf ' --drop VERIFY_RESERVED_PORTS=%s' $VERIFY_RESERVED_PORTS). A port a run publishes does not listen on the host in any case"
  systemd-analyze calendar "$VERIFY_RESET_CALENDAR" >/dev/null || die "VERIFY_RESET_CALENDAR: systemd does not read '$VERIFY_RESET_CALENDAR'"
  if [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = 1 ]; then
    grep -q rootlesskit /sys/kernel/security/apparmor/profiles ||
      die "AppArmor restricts user namespaces and no profile allows rootlesskit; add one (https://docs.docker.com/engine/security/rootless/troubleshoot/)"
  fi
  require_docker_version
}

# A new daemon is not set up on a Docker that is too old. One that is there may
# still have its settings changed, which can be to close something; --check fails
# until Docker is upgraded. --reset, --remove and the rest never ask.
require_docker_version() {
  local version why
  version="$(installed_docker || true)"
  ! docker_is_enough "$version" || return 0
  why="this host's Docker is ${version:-of a version that cannot be read}, and the verify daemon needs $MIN_DOCKER or later: upgrade Docker Engine (docs/ops/provisioning.md, \"Upgrade the host's Docker\")"
  [ -e "$CONF" ] || die "$why"
  say "note: $why. Going on, since a daemon is set up here already; --check fails until then"
}

provision() {
  local uid tool mode path writer
  # --- the account, stopped while anything of it changes ---
  if ! id "$VERIFY_USER" >/dev/null 2>&1; then
    useradd --no-create-home --home-dir "$VERIFY_HOME" --user-group --shell /usr/sbin/nologin "$VERIFY_USER"
    say "created account $VERIFY_USER"
  fi
  uid="$(id -u "$VERIFY_USER")"
  [ "$(getent passwd "$VERIFY_USER" | cut -d: -f6)" = "$VERIFY_HOME" ] || die "$VERIFY_USER's home is not $VERIFY_HOME"
  [ "$(id -Gn "$VERIFY_USER")" = "$VERIFY_USER" ] || die "$VERIFY_USER is in other groups ($(id -Gn "$VERIFY_USER")); it may be in none but its own"
  require_subordinate_ids "$VERIFY_USER"
  begin_reset
  # cron and at would run the account's jobs outside its user manager.
  for tool in cron at; do
    takes_jobs "$tool" || continue
    [ ! -e "$ETC/$tool.allow" ] || die "$ETC/$tool.allow lets $VERIFY_USER run jobs; take it out"
    # With neither file, whoever this host lets run jobs may still, but it.
    echo "$VERIFY_USER" >>"$ETC/$tool.deny"
  done
  stop_account "$uid"

  # --- everything root keeps ---
  while read -r mode path writer; do
    install -d -m 0755 "$(dirname "$path")"
    # shellcheck disable=SC2086 # the writer is its words
    (umask 077 && $writer >"$path.new")
    chmod "$mode" "$path.new"
    mv "$path.new" "$path"
  done < <(files "$uid")
  install -d -m 0755 "$ETC/systemd/user/default.target.wants"
  ln -sfn ../embry0-verify-dockerd.service "$ETC/systemd/user/default.target.wants/embry0-verify-dockerd.service"
  load_modules embry0-verify.conf "${MODULES[@]}"
  systemd-tmpfiles --create "$ETC/tmpfiles.d/embry0-verify.conf"
  sed -i "\\| $VERIFY_HOME $FSTAB_LINE_OPTIONS|d" /etc/fstab
  echo "$VERIFY_DATA_IMAGE $VERIFY_HOME $FSTAB_LINE_OPTIONS,x-systemd.requires-mounts-for=$(dirname "$VERIFY_DATA_IMAGE") 0 2" >>/etc/fstab

  systemctl daemon-reload
  systemctl enable embry0-verify-egress.service embry0-verify-docker.socket
  systemctl restart embry0-verify-egress.service
  systemctl enable --now embry0-verify-egress-again.timer embry0-verify-images.timer embry0-verify-reset.timer
  loginctl enable-linger "$VERIFY_USER"
  reset_daemon
  say "set up: VERIFY_RUNNER_DOCKER_HOST=unix://$SOCKET, VERIFY_RUNNER_GID=$(id -g "$VERIFY_USER")"
  say "not ready until this passes: sudo $0 --check"
}

drops=()
mode="provision"
case "${1:-}" in
  --check | --remove | --reset | --refresh-addresses)
    [ $# = 1 ] || die "$1 takes nothing more"
    mode="${1#--}"
    ;;
  --add-image)
    [ $# = 2 ] || die "usage: $0 --add-image <archive>"
    add_image "$2"
    exit 0
    ;;
  *)
    while [ $# -gt 0 ]; do
      [ "$1" = --drop ] && [ $# -gt 1 ] || die "usage: $0 [--drop NAME[=value]]... | --add-image <archive> | --reset | --refresh-addresses | --check | --remove"
      drops+=("$2")
      shift 2
    done
    ;;
esac
if [ "$mode" != provision ]; then
  require_provisioned
  # These go by what is installed, whatever the caller's environment says.
  unset "${!DEFAULTS[@]}"
fi
load_settings "${drops[@]}"
check_settings
[ "$mode" != provision ] || require_host
take_lock
# What it waited for may have been a removal.
[ "$mode" = provision ] || require_provisioned
case "$mode" in
  provision) provision ;;
  reset)
    begin_reset
    reset_daemon
    say "the verify daemon was started again from nothing"
    ;;
  refresh-addresses) refresh_addresses ;;
  check) check_daemon ;;
  remove) remove ;;
esac
