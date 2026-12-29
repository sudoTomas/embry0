# shellcheck shell=bash
# shellcheck disable=SC2034,SC2154 # the settings are set by name, and used by the scripts that source this
# The verify daemon's settings, the files that set it up and the account's
# processes: what provision-verify-daemon.sh, verify-check.sh, verify-reset.sh
# and verify-egress.sh share. Sourced after lib.sh, never run.

ETC=/etc
CONF_DIR="$ETC/embry0"
CONF="$CONF_DIR/verify.conf"
LIB_DIR=/usr/local/lib/embry0-verify
IMAGES_DIR=/var/lib/embry0-verify-images
# The orchestrator's VERIFY_RUNNER_WORK_PATH is $VERIFY_HOME/work.
VERIFY_HOME=/var/lib/embry0-verify
# The orchestrator's side of the socket, root's; and the account's, which
# stands at the same path in its processes' own view.
FRONT_DIR=/run/embry0-verify
BACK_DIR=/run/embry0-verify-daemon
SOCKET="$FRONT_DIR/docker.sock"
SLICE=embry0-verify.slice
# There from the moment a reset stops the daemon until one has ended well, a
# reboot in between included: nothing of the daemon starts beside it.
NEEDS_RESET=/var/lib/embry0-verify.needs-reset
TIMER_STAMPS=/var/lib/systemd/timers
PROC=/proc
CGROUPS=/sys/fs/cgroup
MASKED=(/boot /home /root /srv /mnt /media /opt /var/backups /var/log /var/lib/docker /var/lib/containerd)

# --- settings ----------------------------------------------------------------
# Every setting and its default. They are kept in $CONF, which is root's: a
# run of the script with none in its environment uses what was set before.
declare -gA DEFAULTS=(
  [VERIFY_USER]=embry0-verify
  [VERIFY_DATA_IMAGE]=/var/lib/embry0-verify.img
  [VERIFY_DATA_SIZE]=200G
  [VERIFY_MEMORY_MAX]=24G
  [VERIFY_MEMORY_EXTRA]=4G
  [VERIFY_CPU_QUOTA]=800%
  [VERIFY_TASKS_MAX]=8192
  [VERIFY_ADDRESS_POOL]=10.214.0.0/16
  [VERIFY_DNS]="1.1.1.1 9.9.9.9"
  [VERIFY_HOST_RESOLVERS]=""
  [VERIFY_BLOCKED_ADDRESSES]=""
  [VERIFY_MASKED_PATHS]=""
  [VERIFY_ALLOWED_SOCKETS]=""
  [VERIFY_RESERVED_PORTS]=""
  [VERIFY_RESET_CALENDAR]=daily
  [VERIFY_RESET_DRAIN_MINUTES]=60
  [VERIFY_BLOCKED_PROBES]=""
  [VERIFY_OPEN_PROBE]=registry-1.docker.io:443
  [VERIFY_PROBE_IMAGE]=debian:bookworm-slim
)
# Lists a value is only ever added to: leaving one out of the environment
# must not take a control away. --drop NAME=value does.
LISTS=" VERIFY_BLOCKED_ADDRESSES VERIFY_MASKED_PATHS VERIFY_ALLOWED_SOCKETS VERIFY_BLOCKED_PROBES VERIFY_RESERVED_PORTS "

setting_names() { printf '%s\n' "${!DEFAULTS[@]}" | sort; }

# Set every setting from $CONF, the environment and the defaults. Each further
# argument is a --drop: NAME=value takes one value off a list, NAME puts a
# single one back to its default.
load_settings() { # [drop...]
  local name value line item drop -
  set -f # a value is its words, never a file's name
  local -A stored=()
  if [ -e "$CONF" ]; then
    while IFS= read -r line; do
      [[ "$line" =~ ^(VERIFY_[A-Z_]+)=\"([^\"\$\`\\]*)\"$ ]] || die "$CONF: not a setting: $line"
      stored["${BASH_REMATCH[1]}"]="${BASH_REMATCH[2]}"
    done < <(grep -v -e '^#' -e '^$' "$CONF")
  fi
  for drop in "$@"; do
    name="${drop%%=*}"
    [ -n "${DEFAULTS[$name]+set}" ] || die "--drop $drop: no such setting"
    if [[ "$LISTS" == *" $name "* ]]; then
      [[ " ${stored[$name]-} " == *" ${drop#*=} "* ]] || die "--drop $drop: $name does not hold it"
    elif [ "$drop" != "$name" ]; then
      die "--drop $drop: $name is no list: --drop $name puts it back to its default"
    fi
  done
  for name in "${!DEFAULTS[@]}"; do
    value="${!name-}"
    if [[ "$LISTS" == *" $name "* ]]; then
      line=""
      for item in ${stored[$name]-} $value; do
        [[ " $line " == *" $item "* ]] || line+="${line:+ }$item"
      done
      for drop in "$@"; do
        [ "${drop%%=*}" = "$name" ] || continue
        line=" $line "
        line="${line/" ${drop#*=} "/ }"
        line="${line# }"
        line="${line% }"
      done
      value="$line"
    else
      for drop in "$@"; do [ "$drop" != "$name" ] || unset "stored[$name]"; done
      value="${value:-${stored[$name]:-${DEFAULTS[$name]}}}"
    fi
    case "$name" in
      VERIFY_USER | VERIFY_DATA_IMAGE)
        [ "${stored[$name]:-$value}" = "$value" ] || die "$name is ${stored[$name]} here: --remove that daemon before setting up another"
        ;;
    esac
    printf -v "$name" %s "$value"
  done
}

is_ipv4() { [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; }

# An address and a port, never a name: one that no longer resolves would read
# as blocked whatever the rules are.
require_probe() { # <variable> <value>
  local host="${2%:*}"
  is_ipv4 "$host" || [[ "$host" =~ ^\[[0-9A-Fa-f:.]+\]$ ]] || die "$1: give an address and a port, such as 192.0.2.10:22, got '$2'"
  [[ "${2##*:}" =~ ^[0-9]{1,5}$ ]] || die "$1: no port in '$2'"
}

check_settings() {
  local item -
  set -f
  require_account_name VERIFY_USER "$VERIFY_USER"
  require_cpu_quota VERIFY_CPU_QUOTA "$VERIFY_CPU_QUOTA"
  require_number VERIFY_TASKS_MAX "$VERIFY_TASKS_MAX"
  require_number VERIFY_RESET_DRAIN_MINUTES "$VERIFY_RESET_DRAIN_MINUTES"
  parse_size memory_bytes "$VERIFY_MEMORY_MAX"
  parse_size extra_bytes "$VERIFY_MEMORY_EXTRA"
  parse_size data_bytes "$VERIFY_DATA_SIZE"
  for item in "$VERIFY_DATA_IMAGE" $VERIFY_MASKED_PATHS; do
    require_plain_path "VERIFY_DATA_IMAGE or VERIFY_MASKED_PATHS" "$item"
    case "$VERIFY_HOME/" in "$item"/*) die "$item holds the daemon's own directory, $VERIFY_HOME" ;; esac
    case "$item" in /proc/* | /sys/* | /dev/* | /run/*) die "$item is not a directory to mask" ;; esac
  done
  [[ "$VERIFY_ADDRESS_POOL" =~ ^([0-9]{1,3}\.[0-9]{1,3})\.0\.0/16$ ]] || die "VERIFY_ADDRESS_POOL must be a /16 such as 10.214.0.0/16"
  bip="${BASH_REMATCH[1]}.255.1/24"
  for item in $VERIFY_HOST_RESOLVERS $VERIFY_DNS; do is_ipv4 "$item" || die "not an IPv4 resolver: '$item'"; done
  for item in $VERIFY_BLOCKED_ADDRESSES; do
    [[ "$item" =~ ^[0-9A-Fa-f.:]+(/[0-9]{1,3})?$ ]] || die "not an address or network: '$item'"
  done
  for item in $VERIFY_BLOCKED_PROBES; do require_probe VERIFY_BLOCKED_PROBES "$item"; done
  [[ "$VERIFY_OPEN_PROBE" =~ ^[A-Za-z0-9.-]+:[0-9]{1,5}$ ]] || die "VERIFY_OPEN_PROBE: a host and a port, got '$VERIFY_OPEN_PROBE'"
  [[ "$VERIFY_PROBE_IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]] || die "VERIFY_PROBE_IMAGE: not an image: '$VERIFY_PROBE_IMAGE'"
  for item in $VERIFY_ALLOWED_SOCKETS; do
    [[ "$item" =~ ^[@/][A-Za-z0-9._/:@+-]*$ || "$item" =~ ^@[A-Za-z0-9._/:@+-]{7,}-\*$ ]] ||
      die "VERIFY_ALLOWED_SOCKETS: not a socket's path, an @name or the start of one (@some-service-*): '$item'"
  done
  for item in $VERIFY_RESERVED_PORTS; do
    [[ "$item" =~ ^([1-9][0-9]{0,4})(-([1-9][0-9]{0,4}))?$ ]] &&
      [ "${BASH_REMATCH[1]}" -le "${BASH_REMATCH[3]:-${BASH_REMATCH[1]}}" ] && [ "${BASH_REMATCH[3]:-${BASH_REMATCH[1]}}" -le 65535 ] ||
      die "VERIFY_RESERVED_PORTS: not a port or a range such as 8000-8010: '$item'"
  done
  [[ "$VERIFY_RESET_CALENDAR" =~ ^[A-Za-z0-9*.,:/\ ~-]+$ ]] || die "VERIFY_RESET_CALENDAR: not a systemd calendar: '$VERIFY_RESET_CALENDAR'"
}

render_settings() {
  local name
  echo "# The verify daemon's settings (docs/ops/provisioning.md). Change one by"
  echo "# running provision-verify-daemon.sh with it, or with --drop."
  while read -r name; do printf '%s="%s"\n' "$name" "${!name}"; done < <(setting_names)
}

# --- the account's processes --------------------------------------------------
# The first and the last id of each range that is the account's: its own, then
# its subordinate ones, which newuidmap lets it run processes of the host as.
account_ids() { # <uid>
  echo "$1 $1"
  awk -F: -v name="$VERIFY_USER" -v uid="$1" '$1 == name || $1 == uid {print $2, $2 + $3 - 1}' "${SUBUID_FILE:-$ETC/subuid}"
}

account_pids() { # <uid>
  local ranges
  ranges="$(account_ids "$1")"
  { grep -H '^Uid:' "$PROC"/[0-9]*/status 2>/dev/null || true; } | awk -v ranges="$ranges" '
    BEGIN { n = split(ranges, r, /[ \n]/) }
    {
      split($1, path, "/")
      for (i = 2; i <= 5; i++)
        for (k = 1; k < n; k += 2)
          if ($i + 0 >= r[k] + 0 && $i + 0 <= r[k + 1] + 0) { print path[length(path) - 1]; next }
    }'
}

# Stop everything of the account and see that nothing is left. Its manager is
# stopped first, and cron and at refuse it, so nothing starts another.
# What of the orchestrator's socket and its proxy is not down, one to a line. A
# state that cannot be read is not down.
socket_units_up() {
  local unit state
  for unit in embry0-verify-docker.socket embry0-verify-docker.service; do
    state="$(systemctl show -P ActiveState "$unit")" || state=""
    case "$state" in
      inactive | failed) ;;
      *) echo "$unit (${state:-its state cannot be read})" ;;
    esac
  done
}

stop_account() { # <uid>
  local pids try up
  systemctl stop embry0-verify-docker.socket embry0-verify-docker.service 2>/dev/null || true
  # Before anything else is stopped: what embry0 reads of a run must not be this shutdown.
  up="$(socket_units_up)"
  [ -z "$up" ] || die "$(paste -sd' ' <<<"$up") did not stop: nothing else was stopped"
  systemctl stop "user@$1.service" 2>/dev/null || true
  systemctl stop "user-runtime-dir@$1.service" 2>/dev/null || true
  for try in $(seq 1 60); do
    pids="$(account_pids "$1")"
    [ -n "$pids" ] || return 0
    # shellcheck disable=SC2086 # one argument per process
    kill -KILL $pids 2>/dev/null || true
    sleep 0.5
  done
  die "processes of $VERIFY_USER are still there: $(paste -sd' ' <<<"$pids")"
}

# Whether cron or at, by its own two files, takes the account's jobs: they run
# outside its user manager, where none of the masks hold.
takes_jobs() { # <cron or at>
  if [ -e "$ETC/$1.allow" ]; then grep -qx "$VERIFY_USER" "$ETC/$1.allow"; return; fi
  if [ -e "$ETC/$1.deny" ]; then ! grep -qx "$VERIFY_USER" "$ETC/$1.deny"; return; fi
  [ "$1" = cron ] # with neither file, at takes root's alone and cron, on many systems, anyone's
}

# --- what the account's processes may see and use --------------------------------
masked_paths() { printf '%s\n' "${MASKED[@]}" $VERIFY_MASKED_PATHS; }

# As [Service] lines: of the account's user manager, and of the check's own
# probes, which must see what a run's processes would.
view_properties() { # <uid>
  local path resolv
  # Nothing of the host is writable but the daemon's own filesystem.
  echo "ProtectSystem=strict"
  echo "ReadWritePaths=$VERIFY_HOME"
  # /run holds the control sockets of the host's other services. What the
  # manager and a daemon under it need of it is put back, one by one.
  echo "TemporaryFileSystem=/run:mode=0755 /dev/shm:mode=1777"
  echo "BindPaths=-/run/user/$1 -$BACK_DIR:$FRONT_DIR"
  echo "BindReadOnlyPaths=/run/systemd/notify /run/systemd/journal/stdout /run/systemd/journal/socket /run/systemd/system"
  resolv="$(readlink -f "$ETC/resolv.conf" || true)"
  case "$resolv" in /run/*) echo "BindReadOnlyPaths=-$resolv" ;; esac
  echo "PrivateTmp=yes"
  echo "PrivateIPC=yes"
  while read -r path; do echo "InaccessiblePaths=-$path"; done < <(masked_paths)
  echo "DevicePolicy=closed"
  for path in /dev/net/tun /dev/fuse /dev/ptmx /dev/tty char-pts; do echo "DeviceAllow=$path rw"; done
}

own_addresses() {
  ip -o addr show scope global | awk '{sub("/.*", "", $4); print $4}' | sort -u
}

ipv4_number() { # <address>
  local a b c d
  IFS=. read -r a b c d <<<"$1"
  echo $(((a << 24) + (b << 16) + (c << 8) + d))
}

overlaps() { # <IPv4 network> <IPv4 network>
  local bits=$((${1#*/} < ${2#*/} ? ${1#*/} : ${2#*/})) mask
  mask=$((bits == 0 ? 0 : (0xffffffff << (32 - bits)) & 0xffffffff))
  [ $(($(ipv4_number "${1%/*}") & mask)) = $(($(ipv4_number "${2%/*}") & mask)) ]
}

# What the account's slice refuses to send to, whatever becomes of the
# packet rules: a second layer. systemd's filter holds for every packet of the
# slice's processes, those between a run's own containers included, so it can
# only name addresses no such container has.
slice_denied() {
  local address found own=""
  # A list without them would look like any other.
  found="$(own_addresses)" && [ -n "$found" ] || die "could not list the host's own addresses"
  for address in 169.254.169.254 $found $VERIFY_BLOCKED_ADDRESSES; do
    case "$address" in
      *:*) ;;
      */*) ! overlaps "$address" "$VERIFY_ADDRESS_POOL" && ! overlaps "$address" 10.0.2.0/24 && ! overlaps "$address" 127.0.0.0/8 || continue ;;
      *) ! overlaps "$address/32" "$VERIFY_ADDRESS_POOL" && ! overlaps "$address/32" 127.0.0.0/8 || continue ;;
    esac
    [[ " $VERIFY_HOST_RESOLVERS $own " == *" $address "* ]] || own+="${own:+ }$address"
  done
  echo "$own"
}

# --- the files ------------------------------------------------------------------
# Every file that sets the daemon up: its mode, its path and what writes it. The
# same list installs, checks and removes them, so the three cannot drift apart.
# The two that name the host's addresses are root's to read: a run can mount /etc.
files() { # <uid>
  cat <<EOF
0600 $CONF render_settings
0644 $CONF_DIR/verify-daemon.json render_daemon_json
0644 $ETC/modules-load.d/embry0-verify.conf render_modules
0644 $ETC/tmpfiles.d/embry0-verify.conf render_tmpfiles
0755 $LIB_DIR/lib.sh cat $HERE/lib.sh
0755 $LIB_DIR/verify-lib.sh cat $HERE/verify-lib.sh
0755 $LIB_DIR/verify-egress.sh cat $HERE/verify-egress.sh
0755 $LIB_DIR/verify-reset.sh cat $HERE/verify-reset.sh
0755 $LIB_DIR/verify-images.sh cat $HERE/verify-images.sh
0644 $ETC/systemd/system/embry0-verify-egress.service render_egress_service $1
0644 $ETC/systemd/system/embry0-verify-egress-again.service render_egress_again
0644 $ETC/systemd/system/embry0-verify-egress-again.timer render_egress_timer
0644 $ETC/systemd/system/embry0-verify-reset.service render_reset_service
0644 $ETC/systemd/system/embry0-verify-reset.timer render_reset_timer
0644 $ETC/systemd/system/embry0-verify-images.service render_images_service
0644 $ETC/systemd/system/embry0-verify-images.timer render_images_timer
0644 $ETC/systemd/system/embry0-verify-docker.socket render_socket
0644 $ETC/systemd/system/embry0-verify-docker.service render_proxy
0644 $ETC/systemd/system/user@$1.service.d/50-embry0-verify.conf render_manager $1
0600 $ETC/systemd/system/user-$1.slice.d/50-embry0-verify.conf render_user_slice
0644 $ETC/systemd/user/embry0-verify-dockerd.service render_dockerd $1
0644 $ETC/systemd/user/$SLICE render_container_slice
EOF
}

MODULES=(ip_tables iptable_filter iptable_nat ip6_tables ip6table_filter nf_conntrack xt_conntrack xt_owner xt_comment xt_MASQUERADE xt_addrtype)
render_modules() { printf '%s\n' "# embry0 rootless daemon (infra/rootless)" "${MODULES[@]}"; }

render_tmpfiles() {
  echo "d $FRONT_DIR 0755 root root -"
  echo "d $BACK_DIR 0750 $VERIFY_USER $VERIFY_USER -"
}

render_daemon_json() {
  local dns dns_json
  read -ra dns <<<"$VERIFY_DNS"
  printf -v dns_json '"%s", ' "${dns[@]}"
  sed -e "s|@HOME@|$VERIFY_HOME|" -e "s|@POOL@|$VERIFY_ADDRESS_POOL|" -e "s|@BIP@|$bip|" -e "s|@DNS@|${dns_json%, }|" "$HERE/verify-daemon.json"
}

render_container_slice() {
  # In bytes: systemd reads no 24g, and goes on without a ceiling.
  sed -e "s/@MEMORY_MAX@/$memory_bytes/" -e "s/@CPU_QUOTA@/$VERIFY_CPU_QUOTA/" -e "s/@TASKS_MAX@/$VERIFY_TASKS_MAX/" "$HERE/$SLICE"
}

# The sandbox daemon's unit: slirp4netns, no route to the host's loopback, and
# one network namespace for the daemon, its bridges and the host network. Root
# keeps it, with its configuration, where the account cannot change either.
# With no port driver: rootlesskit listens nowhere on the host for a container's
# published port, which is then in the daemon's own network namespace alone,
# where the runners are too.
render_dockerd() { # <uid>
  sed -e "s/^Description=.*/Description=embry0 verify Docker daemon (rootless)\nConditionUser=$1/" \
    -e "s/_PORT_DRIVER=.*/_PORT_DRIVER=none/" \
    -e "s|--config-file=[^ ]*|--config-file=$CONF_DIR/verify-daemon.json|" "$HERE/docker.service"
}

# After network-online: the rules name the host's own addresses and networks,
# and before that it may have none yet. After the host's own Docker too, which
# makes its bridges as it starts: before it, their networks and addresses were
# in the rules only once the timer had run. An order alone: a host without it
# waits for nothing.
render_egress_service() { # <uid>
  cat <<EOF
[Unit]
Description=embry0 verify daemon: the host's egress rules for $VERIFY_USER
Wants=network-online.target
After=network-online.target docker.service
Before=user@$1.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$LIB_DIR/verify-egress.sh

[Install]
RequiredBy=user@$1.service
EOF
}

render_egress_again() {
  cat <<EOF
[Unit]
Description=embry0 verify daemon: put the egress rules back if they changed

[Service]
Type=oneshot
ExecStart=$LIB_DIR/verify-egress.sh
EOF
}

render_egress_timer() {
  cat <<EOF
[Unit]
Description=embry0 verify daemon: check the egress rules every minute

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
}

render_reset_service() {
  cat <<EOF
[Unit]
Description=embry0 verify daemon: start it again from nothing
After=embry0-verify-egress.service

[Service]
Type=oneshot
ExecStart=$LIB_DIR/verify-reset.sh
TimeoutStartSec=$((VERIFY_RESET_DRAIN_MINUTES + 30))min
EOF
}

render_reset_timer() {
  cat <<EOF
[Unit]
Description=embry0 verify daemon: start it again from nothing, regularly

[Timer]
OnCalendar=$VERIFY_RESET_CALENDAR
RandomizedDelaySec=10min
Persistent=yes

[Install]
WantedBy=timers.target
EOF
}

# It holds the lock a reset waits for, and the daemon it asks may never answer:
# hence the limit.
render_images_service() {
  cat <<EOF
[Unit]
Description=embry0 verify daemon: load the runner images that are gone from it

[Service]
Type=oneshot
ExecStart=$LIB_DIR/verify-images.sh
TimeoutStartSec=15min
EOF
}

render_images_timer() {
  cat <<EOF
[Unit]
Description=embry0 verify daemon: check its runner images every minute

[Timer]
OnBootSec=2min
OnUnitInactiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
}

# The socket the orchestrator uses is root's, in a directory of root's: the
# account cannot put another in its place. systemd hands its connections to a
# proxy that runs as neither root nor the account and sees one socket, the
# daemon's.
render_socket() {
  cat <<EOF
[Unit]
Description=embry0 verify daemon: the socket the orchestrator uses
ConditionPathExists=!$NEEDS_RESET

[Socket]
ListenStream=$SOCKET
SocketUser=root
SocketGroup=$VERIFY_USER
SocketMode=0660
DirectoryMode=0755
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
EOF
}

render_proxy() {
  local path
  cat <<EOF
[Unit]
Description=embry0 verify daemon: from the orchestrator's socket to the daemon's
Requires=embry0-verify-docker.socket

[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd $BACK_DIR/docker.sock
DynamicUser=yes
SupplementaryGroups=$VERIFY_USER
PrivateNetwork=yes
PrivateDevices=yes
PrivateIPC=yes
ProtectSystem=strict
ProtectProc=invisible
NoNewPrivileges=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX
TemporaryFileSystem=/run /dev/shm
BindReadOnlyPaths=$BACK_DIR
EOF
  while read -r path; do echo "InaccessiblePaths=-$path"; done < <(masked_paths)
}

render_manager() { # <uid>
  echo "[Unit]"
  echo "RequiresMountsFor=$VERIFY_HOME"
  # Not after a reset that failed, but during one, which /run forgets.
  echo "ConditionPathExists=|!$NEEDS_RESET"
  echo "ConditionPathExists=|$FRONT_DIR/resetting"
  echo
  echo "[Service]"
  echo "Delegate=cpu cpuset io memory pids"
  view_properties "$1"
}

# Whether this host's systemd can refuse the account a port. One built without
# BPF takes SocketBindDeny= and does nothing, with no more than a line in its log.
denies_ports() { [[ " $(systemctl --version) " == *" +BPF_FRAMEWORK "* ]]; }

# Before it a rootless daemon refuses to copy a file into a container that has a
# read-only bind mount from this data filesystem, which is nosuid and nodev.
MIN_DOCKER=29.10.0

# Whether a Docker version is MIN_DOCKER or a later one. A distribution's suffix
# changes nothing; a pre-release of MIN_DOCKER itself is earlier. What cannot be
# read as a version is not enough.
docker_is_enough() { # <version>
  local -a have want
  local i rest
  [[ "$1" =~ ^([0-9]+:)?v?([0-9]{1,6})\.([0-9]{1,6})(\.([0-9]{1,6}))?([-+~].*)?$ ]] || return 1
  have=("${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}" "${BASH_REMATCH[5]:-0}")
  rest="${BASH_REMATCH[6]}"
  IFS=. read -ra want <<<"$MIN_DOCKER"
  for i in 0 1 2; do
    [ $((10#${have[i]})) = $((10#${want[i]})) ] || { [ $((10#${have[i]})) -gt $((10#${want[i]})) ]; return; }
  done
  [[ ! "$rest" =~ ^[-+~](alpha|beta|dev|nightly|pre|rc|tp) ]]
}

# The version of the daemon's program on the host, which the next reset starts.
installed_docker() { dockerd --version 2>/dev/null | sed -n 's/^Docker version \([^ ,]*\).*/\1/p'; }

render_user_slice() {
  local port denied
  denied="$(slice_denied)" || return 1
  cat <<EOF
[Slice]
MemoryMax=$((memory_bytes + extra_bytes))
MemorySwapMax=0
CPUQuota=$VERIFY_CPU_QUOTA
TasksMax=$((VERIFY_TASKS_MAX + 2048))
CPUWeight=20
IOWeight=20
IPAddressDeny=$denied
EOF
  for port in $VERIFY_RESERVED_PORTS; do echo "SocketBindDeny=$port"; done
}

# --- the runner images --------------------------------------------------------------
# The id Docker gives an archive's image, which is the digest of its
# configuration: the same on every daemon that keeps images in Docker's own store.
archive_image_id() { # <archive>
  local manifest config digest
  manifest="$(archive_member "$1" manifest.json | tr -d ' \n')" || die "$1 is not an archive \`docker save\` wrote"
  [ "$(grep -o '"Config":' <<<"$manifest" | wc -l)" = 1 ] || die "$1 must hold exactly one image"
  # Docker names the configuration by its digest. No other name is taken.
  [[ "$manifest" =~ \"Config\":\"(blobs/sha256/([0-9a-f]{64})|([0-9a-f]{64})\.json)\" ]] || die "$1: its manifest names no image configuration"
  config="${BASH_REMATCH[1]}" digest="${BASH_REMATCH[2]}${BASH_REMATCH[3]}"
  # The sweep after each run keeps local images of this name alone.
  grep -qE '"RepoTags":\["embry0-verify-runner:[A-Za-z0-9._-]+"\]' <<<"$manifest" || die "$1: name the image embry0-verify-runner:<something> before you save it"
  [ "$(archive_member "$1" "$config" | sha256sum | cut -d' ' -f1)" = "$digest" ] || die "$1 does not hold the configuration its manifest names"
  echo "sha256:$digest"
}

# A file of an archive somebody made, 4 MiB at most. The name is the caller's
# own or one it checked, and even so is never read as an option.
archive_member() { # <archive> <name>
  tar --force-local -xOf "$1" -- "$2" 2>/dev/null | head -c 4194304
}

# --- the daemon's answers ------------------------------------------------------------
# Every docker command of these scripts goes through this. What a daemon that
# runs other people's code answers may be of any size or never end: the client
# gets 512 MiB of memory and a time, and the script 1 MiB of its answer, in
# plain characters. Past any of them the command has failed.
docker() {
  (
    ulimit -d 524288
    exec timeout -k 5 "${DOCKER_SECONDS:-600}" docker "$@"
  ) 2> >(head -c 65536 | tr -cd '[:print:]\n' >&2) | head -c 1048576 | tr -cd '[:print:]\n'
}
