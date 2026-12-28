#!/usr/bin/env bash
# Stand up the dedicated rootless Docker daemon that runs the local_runner
# verification runs: a repository's own command, with a Docker socket, on a
# head an agent pushed. Run as root on the deploy host, once, and again after
# changing a setting; every step is idempotent. Then check it, with the
# targets it must not reach:
#
#   sudo infra/rootless/provision-verify-daemon.sh
#   sudo VERIFY_BLOCKED_PROBES="192.0.2.10:22" infra/rootless/provision-verify-daemon.sh --check
#
# What it does, and why, is in docs/ops/provisioning.md ("A verification
# runner daemon"). In short: an unprivileged account, in no other group, runs
# dockerd under rootlesskit. A run that breaks out of its container is that
# account, so what holds it is set by root and out of the account's reach:
# the host's egress rules, the mounts and devices its user manager may not
# see, the ceilings on its slice, and a filesystem of a fixed size.
#
# A second run restarts the daemon: no verification run may be going on.
#
# Settings (environment):
#   VERIFY_USER               the account that owns the daemon       (embry0-verify)
#   VERIFY_DATA_IMAGE         the file that holds its filesystem     (/var/lib/embry0-verify.img)
#   VERIFY_DATA_SIZE          the size of that file, kept once made  (200G)
#   VERIFY_MEMORY_MAX         memory ceiling for all its containers  (24G)
#   VERIFY_CPU_QUOTA          CPU ceiling, 100% per core             (800%)
#   VERIFY_TASKS_MAX          process/thread ceiling                 (8192)
#   VERIFY_MEMORY_EXTRA       the daemon's room above the ceiling    (4G)
#   VERIFY_ADDRESS_POOL       its containers' networks, a /16        (10.214.0.0/16)
#   VERIFY_DNS                its containers' resolvers              ("1.1.1.1 9.9.9.9")
#   VERIFY_HOST_RESOLVERS     where the daemon itself may ask DNS    (the host's own IPv4 resolvers)
#   VERIFY_BLOCKED_ADDRESSES  more addresses or networks to reject, such as
#                             the public address the host is reached at behind
#                             a router                               (none)
#   VERIFY_MASKED_PATHS       more host directories its processes may not see:
#                             name every mount the host keeps data on (none)
# Of --check:
#   VERIFY_BLOCKED_PROBES     address:port targets it must not reach and the
#                             host does: the same as local_egress_blocked_probes
#   VERIFY_OPEN_PROBE         one it must reach                      (registry-1.docker.io:443)
#   VERIFY_PROBE_IMAGE        an image with bash and perl            (debian:bookworm-slim)
set -euo pipefail

VERIFY_USER="${VERIFY_USER:-embry0-verify}"
VERIFY_DATA_IMAGE="${VERIFY_DATA_IMAGE:-/var/lib/embry0-verify.img}"
VERIFY_DATA_SIZE="${VERIFY_DATA_SIZE:-200G}"
VERIFY_MEMORY_MAX="${VERIFY_MEMORY_MAX:-24G}"
VERIFY_CPU_QUOTA="${VERIFY_CPU_QUOTA:-800%}"
VERIFY_TASKS_MAX="${VERIFY_TASKS_MAX:-8192}"
VERIFY_MEMORY_EXTRA="${VERIFY_MEMORY_EXTRA:-4G}"
VERIFY_ADDRESS_POOL="${VERIFY_ADDRESS_POOL:-10.214.0.0/16}"
VERIFY_DNS="${VERIFY_DNS:-1.1.1.1 9.9.9.9}"
VERIFY_BLOCKED_ADDRESSES="${VERIFY_BLOCKED_ADDRESSES:-}"
VERIFY_MASKED_PATHS="${VERIFY_MASKED_PATHS:-}"
VERIFY_BLOCKED_PROBES="${VERIFY_BLOCKED_PROBES:-}"
VERIFY_OPEN_PROBE="${VERIFY_OPEN_PROBE:-registry-1.docker.io:443}"
VERIFY_PROBE_IMAGE="${VERIFY_PROBE_IMAGE:-debian:bookworm-slim}"
# The orchestrator's VERIFY_RUNNER_WORK_PATH is $VERIFY_HOME/work.
VERIFY_HOME=/var/lib/embry0-verify
SOCKET_DIR=/run/embry0-verify
SOCKET="$SOCKET_DIR/docker.sock"
SLICE=embry0-verify.slice
MASKED=(/home /root /srv /mnt /media /opt /var/backups /var/log)
HERE="$(cd "$(dirname "$0")" && pwd)"
PROG=provision-verify-daemon
# shellcheck source=infra/rootless/lib.sh
. "$HERE/lib.sh"

[ "$(id -u)" = 0 ] || die "run as root"
require_account_name VERIFY_USER "$VERIFY_USER"
read -ra extra_masks <<<"$VERIFY_MASKED_PATHS"
for path in "$VERIFY_DATA_IMAGE" "${extra_masks[@]}"; do
  [[ "$path" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "not a plain absolute path: '$path'"
  case "$VERIFY_HOME/" in "$path"/*) die "$path holds the daemon's own directory, $VERIFY_HOME" ;; esac
done

# --- --check -----------------------------------------------------------------
connects() { # <address:port>, from the host as root
  timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "${1%:*}" "${1##*:}" 2>/dev/null
}

takes_jobs() { # <cron or at>: whether it takes the account's jobs
  local said
  case "$1" in
    cron)
      command -v crontab >/dev/null || return 1
      said="$(as_account "$VERIFY_USER" crontab -l 2>&1 || true)"
      [[ "$said" != *"not allowed"* ]]
      ;;
    at)
      command -v at >/dev/null || return 1
      said="$(as_account "$VERIFY_USER" at -l 2>&1 || true)"
      [[ "$said" != *"permission"* ]]
      ;;
  esac
}

check() {
  local fails=0 uid subuid target host port path device out image="$VERIFY_PROBE_IMAGE" work="$VERIFY_HOME/work"
  ok() { say "ok: $*"; }
  bad() {
    say "FAILED: $*"
    fails=$((fails + 1))
  }
  run() { docker run --rm "$@"; }

  uid="$(id -u "$VERIFY_USER")" || die "no account $VERIFY_USER: run this without --check first"
  subuid="$(awk -F: -v n="$VERIFY_USER" '$1 == n {print $2; exit}' /etc/subuid)"
  export DOCKER_HOST="unix://$SOCKET"
  require_rootless_daemon
  ok "the daemon is rootless, on cgroup v2, and enforces memory, CPU and process limits"
  out="$(docker info --format '{{json .Labels}} {{json .DriverStatus}}')"
  if [[ "$out" == *embry0.daemon=verify* && "$out" != *containerd* ]]; then
    ok "it says it is the verify daemon, with Docker's own image store"
  else
    bad "its label or its image store: $out"
  fi
  [ -z "$(docker ps -aq)" ] || die "the daemon has containers: check it while no verification run is going on"
  docker pull -q "$image" >/dev/null || die "the daemon cannot pull $image"
  require_containers_under "$SLICE" "$image"
  ok "containers run under $SLICE"

  # Egress. Each target must answer the host: one that answers nobody would
  # read as blocked whatever the rules are.
  [ -n "$VERIFY_BLOCKED_PROBES" ] || bad "VERIFY_BLOCKED_PROBES is empty: the egress rules were not tested"
  for target in $VERIFY_BLOCKED_PROBES; do
    host="${target%:*}" port="${target##*:}"
    if ! connects "$target"; then
      bad "the host itself cannot reach $target, so it proves nothing: name another"
      continue
    fi
    for network in bridge host; do
      # shellcheck disable=SC2016 # expanded by the container's shell
      out="$(run --network "$network" "$image" bash -c 'timeout 5 bash -c "exec 3<>/dev/tcp/$0/$1" "$0" "$1" 2>/dev/null && echo open || echo closed' "$host" "$port" || true)"
      if [ "$out" = closed ]; then ok "a container on the $network network cannot reach $target"; else bad "a container on the $network network and $target: ${out:-did not run}"; fi
    done
    # The account, and one of the subordinate ids it can take, on the host.
    for id in "$uid" "$subuid"; do
      # shellcheck disable=SC2016
      out="$(setpriv --reuid="$id" --regid="$id" --clear-groups bash -c 'timeout 5 bash -c "exec 3<>/dev/tcp/$0/$1" "$0" "$1" 2>/dev/null && echo open || echo closed' "$host" "$port" || true)"
      if [ "$out" = closed ]; then ok "a process of uid $id cannot reach $target"; else bad "a process of uid $id and $target: ${out:-did not run}"; fi
    done
  done
  for network in bridge host; do
    # shellcheck disable=SC2016
    if run --network "$network" "$image" timeout 10 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "${VERIFY_OPEN_PROBE%:*}" "${VERIFY_OPEN_PROBE##*:}" 2>/dev/null; then
      ok "a container on the $network network reaches $VERIFY_OPEN_PROBE"
    else
      bad "a container on the $network network cannot reach $VERIFY_OPEN_PROBE"
    fi
  done

  # Mounts: a container that mounts / reads the host's /usr/bin, and nothing
  # of a masked directory the host has something in.
  if run -v /:/host:ro "$image" ls /host/usr/bin/env >/dev/null 2>&1; then ok "control: a container can mount /"; else bad "control: a container cannot read the host's /usr/bin, so the masks were not tested"; fi
  for path in "${MASKED[@]}" "${extra_masks[@]}"; do
    [ -n "$(ls -A "$path" 2>/dev/null)" ] || continue
    # shellcheck disable=SC2016
    out="$(run -v /:/host:ro "$image" bash -c '[ -n "$(ls -A "/host$0" 2>/dev/null)" ] && echo seen || echo masked' "$path" || true)"
    if [ "$out" = masked ]; then ok "$path is masked"; else bad "$path: ${out:-did not run}"; fi
  done

  # Devices: a node any user of the host may open is closed to the account.
  while read -r device; do
    # shellcheck disable=SC2016
    setpriv --reuid=65534 --regid=65534 --clear-groups bash -c ': <"$0"' "$device" 2>/dev/null || {
      say "note: $device opens for nobody, so it was not tested"
      continue
    }
    # shellcheck disable=SC2016
    out="$(run --privileged -v /dev:/hostdev "$image" bash -c 'if [ ! -e "$0" ]; then echo absent; elif (: <"$0") 2>/dev/null; then echo open; else echo closed; fi' "/hostdev/${device#/dev/}" || true)"
    case "$out" in
      closed) ok "$device is closed to a privileged container" ;;
      *) bad "$device: ${out:-did not run}" ;;
    esac
  done < <(find /dev -maxdepth 2 -type c -perm -0666 ! -path '/dev/net/*' ! -name fuse ! -name ptmx ! -name tty ! -name null ! -name zero ! -name full ! -name random ! -name urandom ! -path '/dev/pts/*' -print)
  for tool in cron at; do
    if takes_jobs "$tool"; then bad "$tool takes jobs from $VERIFY_USER"; else ok "$tool takes no job from $VERIFY_USER"; fi
  done

  # What a run needs: a work directory the daemon can make, the socket as an
  # image's ordinary user, and the ports its tests' containers publish.
  if run -v "$work/check:$work/check" "$image" touch "$work/check/file" && [ -e "$work/check/file" ]; then ok "a container writes to $work"; else bad "a container cannot write to $work"; fi
  run --user 0:0 -v "$work:$work" "$image" rm -rf "$work/check" || bad "$work/check could not be removed"
  if run --user 1000:1000 --group-add 0 --cap-drop ALL --security-opt no-new-privileges -v "$SOCKET:$SOCKET" "$image" test -w "$SOCKET"; then ok "an ordinary user in group 0 opens the socket"; else bad "an ordinary user in group 0 cannot open the socket"; fi
  # A whole exchange, not a connection: docker's own proxy accepts one for a
  # container that answers nobody.
  # shellcheck disable=SC2016 # perl's variables
  docker run -d --name embry0-check-port -p 127.0.0.1::8000 "$image" perl -MIO::Socket::INET -e \
    '$s = IO::Socket::INET->new(Listen => 5, LocalPort => 8000, ReuseAddr => 1) or die; while ($c = $s->accept) { print $c "embry0\n"; close $c }' >/dev/null
  port="$(docker port embry0-check-port 8000/tcp | head -n 1)"
  port="${port##*:}"
  sleep 1
  # shellcheck disable=SC2016 # expanded by the container's shell
  out="$(run --network host "$image" timeout 5 bash -c 'exec 3<>"/dev/tcp/localhost/$0"; head -n 1 <&3' "$port" 2>/dev/null || true)"
  if [ "$out" = embry0 ]; then ok "a runner reaches a published container at localhost"; else bad "a runner cannot reach a published container at localhost"; fi
  docker rm -f embry0-check-port >/dev/null
  docker run -d --name embry0-check-port -p 0.0.0.0::8000 "$image" sleep 60 >/dev/null
  port="$(docker port embry0-check-port 8000/tcp | head -n 1)"
  port="${port##*:}"
  sleep 1
  say "report: a port a run publishes on 0.0.0.0 listens on the host at: $(ss -ltnH "sport = :$port" | awk '{print $4}' | paste -sd' ')"
  docker rm -f embry0-check-port >/dev/null

  if [ "$fails" -gt 0 ]; then die "$fails checks failed: do not use this daemon"; fi
  say "ready: every check passed. Set local_egress_blocked_probes to: $VERIFY_BLOCKED_PROBES"
}

case "${1:-}" in
  --check)
    check
    exit 0
    ;;
  '') ;;
  *) die "usage: $0 [--check]" ;;
esac

# --- settings ----------------------------------------------------------------
require_cpu_quota VERIFY_CPU_QUOTA "$VERIFY_CPU_QUOTA"
require_number VERIFY_TASKS_MAX "$VERIFY_TASKS_MAX"
user_memory_max=$(($(to_bytes "$VERIFY_MEMORY_MAX") + $(to_bytes "$VERIFY_MEMORY_EXTRA")))
data_bytes="$(to_bytes "$VERIFY_DATA_SIZE")"
[[ "$VERIFY_ADDRESS_POOL" =~ ^([0-9]{1,3}\.[0-9]{1,3})\.0\.0/16$ ]] || die "VERIFY_ADDRESS_POOL must be a /16 such as 10.214.0.0/16"
bip="${BASH_REMATCH[1]}.255.1/24"
resolvers="${VERIFY_HOST_RESOLVERS:-$(cat /etc/resolv.conf /run/systemd/resolve/resolv.conf 2>/dev/null | awk '$1 == "nameserver" && $2 !~ /:/ && !seen[$2]++ {print $2}' | paste -sd' ')}"
for address in $resolvers $VERIFY_DNS; do
  [[ "$address" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "not an IPv4 resolver: '$address'"
done
for address in $VERIFY_BLOCKED_ADDRESSES; do
  [[ "$address" =~ ^[0-9A-Fa-f.:]+(/[0-9]{1,3})?$ ]] || die "not an address or network: '$address'"
done
require_rootless_host docker ip6tables iptables-restore ip6tables-restore ip mkfs.ext4 setpriv ss
if [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = 1 ]; then
  grep -q rootlesskit /sys/kernel/security/apparmor/profiles ||
    die "AppArmor restricts user namespaces and no profile allows rootlesskit; add one (https://docs.docker.com/engine/security/rootless/troubleshoot/)"
fi

# --- kernel ------------------------------------------------------------------
load_modules embry0-verify.conf ip_tables iptable_filter iptable_nat ip6_tables ip6table_filter nf_conntrack xt_conntrack xt_owner xt_MASQUERADE xt_addrtype

# --- the account, on a filesystem of its own -----------------------------------
# Its home, the daemon's data and the runs' work directories share one
# filesystem of a fixed size, so a run can fill that and nothing else.
if ! id "$VERIFY_USER" >/dev/null 2>&1; then
  useradd --no-create-home --home-dir "$VERIFY_HOME" --user-group --shell /usr/sbin/nologin "$VERIFY_USER"
  say "created account $VERIFY_USER"
fi
uid="$(id -u "$VERIFY_USER")"
[ "$(getent passwd "$VERIFY_USER" | cut -d: -f6)" = "$VERIFY_HOME" ] || die "$VERIFY_USER's home is not $VERIFY_HOME"
[ "$(id -Gn "$VERIFY_USER")" = "$VERIFY_USER" ] || die "$VERIFY_USER is in other groups ($(id -Gn "$VERIFY_USER")); it may be in none but its own"
require_subordinate_ids "$VERIFY_USER"
if [ ! -e "$VERIFY_DATA_IMAGE" ]; then
  (umask 077 && fallocate -l "$data_bytes" "$VERIFY_DATA_IMAGE.new")
  mkfs.ext4 -q -F "$VERIFY_DATA_IMAGE.new"
  mv "$VERIFY_DATA_IMAGE.new" "$VERIFY_DATA_IMAGE"
fi
install -d -m 0755 "$VERIFY_HOME"
grep -q " $VERIFY_HOME " /etc/fstab ||
  echo "$VERIFY_DATA_IMAGE $VERIFY_HOME ext4 loop,nodev,nosuid,nofail,x-systemd.requires-mounts-for=$(dirname "$VERIFY_DATA_IMAGE") 0 2" >>/etc/fstab
mountpoint -q "$VERIFY_HOME" || mount "$VERIFY_HOME"
chown "$VERIFY_USER:$VERIFY_USER" "$VERIFY_HOME"
chmod 0750 "$VERIFY_HOME"
as_account "$VERIFY_USER" mkdir -p "$VERIFY_HOME/docker" "$VERIFY_HOME/work"
# cron and at would run the account's jobs outside its user manager, where
# none of the masks below hold.
for tool in cron at; do
  takes_jobs "$tool" || continue
  [ ! -e "/etc/$tool.allow" ] || die "/etc/$tool.allow lets $VERIFY_USER run jobs; take it out"
  # With neither file, whoever this host lets run jobs may still, but it.
  echo "$VERIFY_USER" >>"/etc/$tool.deny"
done

make_socket_dir embry0-verify.conf "$SOCKET_DIR" "$VERIFY_USER"

# --- egress --------------------------------------------------------------------
# On the host, since code that holds the socket can rewrite any rule in the
# daemon's own namespace. Required by the account's user manager: with no
# rules there is no daemon.
install -d -m 0755 /etc/embry0
cat >/etc/embry0/verify-egress.conf <<EOF
VERIFY_USER="$VERIFY_USER"
HOST_RESOLVERS="$resolvers"
BLOCKED_ADDRESSES="$VERIFY_BLOCKED_ADDRESSES"
EOF
install -m 0755 "$HERE/verify-egress.sh" /usr/local/sbin/embry0-verify-egress
cat >/etc/systemd/system/embry0-verify-egress.service <<EOF
[Unit]
Description=embry0 verify daemon: the host's egress rules for $VERIFY_USER
After=network-pre.target
Before=user@$uid.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/embry0-verify-egress

[Install]
RequiredBy=user@$uid.service
EOF
cat >/etc/systemd/system/embry0-verify-egress-again.service <<EOF
[Unit]
Description=embry0 verify daemon: put the egress rules back if they changed

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/embry0-verify-egress
EOF
cat >/etc/systemd/system/embry0-verify-egress-again.timer <<EOF
[Unit]
Description=embry0 verify daemon: check the egress rules every minute

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF

# --- what the account's processes may see and use --------------------------------
install -d "/etc/systemd/system/user@$uid.service.d" "/etc/systemd/system/user-$uid.slice.d"
{
  echo "[Unit]"
  echo "RequiresMountsFor=$VERIFY_HOME"
  echo "[Service]"
  echo "Delegate=cpu cpuset io memory pids"
  printf 'InaccessiblePaths=-%s\n' "${MASKED[@]}" "${extra_masks[@]}"
  echo "DevicePolicy=closed"
  echo "DeviceAllow=/dev/net/tun rw"
  echo "DeviceAllow=/dev/fuse rw"
  echo "DeviceAllow=/dev/ptmx rw"
  echo "DeviceAllow=/dev/tty rw"
  echo "DeviceAllow=char-pts rw"
} >"/etc/systemd/system/user@$uid.service.d/50-embry0-verify.conf"
cat >"/etc/systemd/system/user-$uid.slice.d/50-embry0-verify.conf" <<EOF
[Slice]
MemoryMax=$user_memory_max
MemorySwapMax=0
CPUQuota=$VERIFY_CPU_QUOTA
TasksMax=$((VERIFY_TASKS_MAX + 2048))
CPUWeight=20
IOWeight=20
EOF
systemctl daemon-reload
systemctl enable embry0-verify-egress.service
systemctl restart embry0-verify-egress.service
systemctl enable --now embry0-verify-egress-again.timer
loginctl enable-linger "$VERIFY_USER"
systemctl restart "user@$uid.service" # the masks hold only for what starts after them

# --- the daemon --------------------------------------------------------------
filled="$(mktemp -d)"
trap 'rm -rf -- "${filled:?}"' EXIT
read -ra dns <<<"$VERIFY_DNS"
printf -v dns_json '"%s", ' "${dns[@]}"
sed -e "s|@HOME@|$VERIFY_HOME|" -e "s|@POOL@|$VERIFY_ADDRESS_POOL|" -e "s|@BIP@|$bip|" -e "s|@DNS@|${dns_json%, }|" \
  "$HERE/verify-daemon.json" >"$filled/daemon.json"
sed -e "s/@MEMORY_MAX@/$VERIFY_MEMORY_MAX/" -e "s/@CPU_QUOTA@/$VERIFY_CPU_QUOTA/" -e "s/@TASKS_MAX@/$VERIFY_TASKS_MAX/" \
  "$HERE/$SLICE" >"$filled/slice"
# The sandbox daemon's unit: slirp4netns, no route to the host's loopback, and
# one network namespace for the daemon, its bridges and the host network.
sed -e "s/^Description=.*/Description=embry0 verify Docker daemon (rootless)/" "$HERE/docker.service" >"$filled/docker.service"
start_user_daemon "$VERIFY_USER" "$VERIFY_HOME" "$SOCKET" "$filled/daemon.json" "$filled/docker.service" "$SLICE" "$filled/slice"

export DOCKER_HOST="unix://$SOCKET"
require_rootless_daemon
say "set up: VERIFY_RUNNER_DOCKER_HOST=unix://$SOCKET, VERIFY_RUNNER_GID=$(id -g "$VERIFY_USER")"
say "not ready until this passes: sudo VERIFY_BLOCKED_PROBES=\"address:port ...\" $0 --check"
