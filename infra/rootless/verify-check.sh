# shellcheck shell=bash
# shellcheck disable=SC2154 # the settings are verify-lib.sh's
# provision-verify-daemon.sh --check: whether every control the verify daemon
# leans on is there, as installed, and holds. Sourced after verify-lib.sh,
# never run by itself. Each probe has a control that shows it can fail, and
# whatever cannot be read is a failure.

checks_failed=0
ok() { say "ok: $*"; }
bad() {
  say "FAILED: $*"
  checks_failed=$((checks_failed + 1))
}

connects() { # <address:port>, from the host as root
  timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$(bare "${1%:*}")" "${1##*:}" 2>/dev/null
}

bare() { # an IPv6 address without its brackets
  local host="${1#[}"
  echo "${host%]}"
}

# Run a command as the account, or as one of its subordinate ids, in a unit of
# its own that sees what the account's manager does. Never in the host's own
# view: a process the account had left could then get at more through it.
probe_as() { # <uid> <gid> <account's uid> <command...>
  local user=$1 group=$2 uid=$3 line
  local -a view=()
  shift 3
  while read -r line; do view+=(-p "$line"); done < <(view_properties "$uid")
  systemd-run --quiet --collect --wait --pipe --slice="user-$uid.slice" \
    -p "User=$user" -p "Group=$group" -p RuntimeMaxSec=300 "${view[@]}" -- "$@" | head -c 4194304 | tr -cd '[:print:]\n'
}

# --- as installed ---------------------------------------------------------------
check_files() { # <uid>
  local mode path writer want have binary
  while read -r mode path writer; do
    # shellcheck disable=SC2086 # the writer is its words
    if [ ! -f "$path" ] || ! cmp -s "$path" <($writer); then
      case "$path" in
        */user-*.slice.d/*) bad "$path is not what this script writes with the settings in $CONF and the host's addresses as they are now: $0 --refresh-addresses, which resets nothing" ;;
        *) bad "$path is not what this script writes with the settings in $CONF: run it again" ;;
      esac
      continue
    fi
    want="root ${mode#0}"
    have="$(stat -c '%U %a' "$path")"
    [ "$have" = "$want" ] || bad "$path is $have, not $want"
  done < <(files "$1")
  for binary in dockerd dockerd-rootless.sh rootlesskit slirp4netns runc containerd; do
    path="$(readlink -f "$(type -P "$binary" || true)" || true)"
    if [ -z "$path" ] || [ -n "$(find "$path" "$(dirname "$path")" -maxdepth 0 \( ! -user root -o -perm /022 \) -print)" ]; then
      bad "$binary (${path:-not found}) is not root's alone to change"
    fi
  done
  ok "read the installed files"
}

shows() { # <unit> <property> <value>
  local found
  found="$(systemctl show -P "$2" "$1" 2>/dev/null || true)"
  if [ "$found" = "$3" ]; then ok "$1: $2 is $3"; else bad "$1: $2 is '$found', not '$3'"; fi
}

# What the kernel holds a slice to, not what a file says: systemd goes on
# without a limit it cannot read. The kernel counts memory in whole pages.
check_ceilings() { # <what> <cgroup's directory> <memory in bytes> <tasks>
  [ "$(cat "$2/memory.max" 2>/dev/null)" = "$(($3 / 4096 * 4096))" ] || bad "$1's memory ceiling is not in force"
  [ "$(cat "$2/memory.swap.max" 2>/dev/null)" = 0 ] || bad "$1 may swap"
  [ "$(cat "$2/pids.max" 2>/dev/null)" = "$4" ] || bad "$1's process ceiling is not in force"
  [ "$(cat "$2/cpu.max" 2>/dev/null)" = "$((${VERIFY_CPU_QUOTA%\%} * 1000)) 100000" ] || bad "$1's CPU ceiling is not in force"
  ok "read $1's ceilings"
}

# The containers' slice is there while one runs.
check_container_slice() { # <uid> <image>
  local probe pid cgroup=""
  probe="$(docker run -d --rm --network none "$2" sleep 60 || true)"
  if [[ "$probe" =~ ^[0-9a-f]{64}$ ]]; then
    pid="$(docker inspect -f '{{.State.Pid}}' "$probe" || true)"
    [[ ! "$pid" =~ ^[1-9][0-9]*$ ]] || cgroup="$(sed -n 's/^0:://p' "$PROC/$pid/cgroup" || true)"
  fi
  if [[ "$cgroup" == "/user.slice/user-$1.slice/user@$1.service/"*"/$SLICE/"* && "$cgroup" != *..* ]]; then
    check_ceilings "the containers' slice" "$CGROUPS${cgroup%"/$SLICE/"*}/$SLICE" "$memory_bytes" "$VERIFY_TASKS_MAX"
  else
    bad "the containers' slice was not found: ${cgroup:-no container to look at}"
  fi
  [[ ! "$probe" =~ ^[0-9a-f]{64}$ ]] || docker rm -f "$probe" >/dev/null || true
}

check_units() { # <uid>
  local unit address denied expected
  for unit in embry0-verify-egress.service embry0-verify-egress-again.timer embry0-verify-images.timer embry0-verify-reset.timer embry0-verify-docker.socket; do
    shows "$unit" ActiveState active
    shows "$unit" UnitFileState enabled
    shows "$unit" NeedDaemonReload no
  done
  shows "user@$1.service" ActiveState active
  shows "user@$1.service" NeedDaemonReload no
  shows "user@$1.service" DevicePolicy closed
  shows "user@$1.service" ProtectSystem strict
  shows "user@$1.service" PrivateTmp yes
  check_ceilings "the account" "$CGROUPS/user.slice/user-$1.slice" "$((memory_bytes + extra_bytes))" "$((VERIFY_TASKS_MAX + 2048))"
  [ ! -e "$NEEDS_RESET" ] || bad "the last reset did not end: $0 --reset"
  denied=" $(systemctl show -P IPAddressDeny "user-$1.slice" 2>/dev/null || true) "
  expected="$(slice_denied)" || bad "could not say what the account's slice must refuse"
  for address in $expected; do
    [[ "$denied" == *" $address"[\ /]* ]] || bad "the account's slice does not refuse $address"
  done
}

check_filesystem() {
  local source options size
  read -r source options < <(findmnt -rno SOURCE,OPTIONS --mountpoint "$VERIFY_HOME" || true)
  if [ -z "${source:-}" ]; then
    bad "$VERIFY_HOME is no filesystem of its own"
    return
  fi
  [ "$(losetup -nO BACK-FILE "$source" 2>/dev/null)" = "$VERIFY_DATA_IMAGE" ] || bad "$VERIFY_HOME is not on $VERIFY_DATA_IMAGE"
  [[ ",$options," == *,nosuid,* && ",$options," == *,nodev,* ]] || bad "$VERIFY_HOME is mounted $options"
  size="$(stat -c %s "$VERIFY_DATA_IMAGE")"
  [ "$size" = "$data_bytes" ] || bad "$VERIFY_DATA_IMAGE has $size bytes, not $data_bytes"
  [ "$(stat -c '%U %a' "$VERIFY_HOME")" = "root 750" ] || bad "the top of $VERIFY_HOME is not root's"
  ok "read the filesystem of $VERIFY_HOME"
}

# --- what the account sees --------------------------------------------------------
# Whether a mount namespace has systemd's empty stand-in at a path. From the
# mounts themselves: a directory that cannot be listed is not one that is masked.
masked_in() { # <mountinfo> <path>
  awk -v path="$2" '$5 == path { root = $4 } END { exit !(root ~ /^\/systemd\/inaccessible\//) }' "$1"
}

mount_at() { awk -v path="$2" '$5 == path { found = $3 " " $4 } END { print found }' "$1"; } # <mountinfo> <path>

# The mounts of the host that hold data and that no mask covers. squashfs is
# read-only software; the root filesystem and the daemon's own stay.
unmasked_mounts() { # <file of "TARGET FSTYPE" lines>
  local target type path covered
  while read -r target type; do
    case "$target:$type" in *:squashfs | "/:"* | "$VERIFY_HOME:"* | /run/*) continue ;; esac
    covered=""
    while read -r path; do
      case "$target/" in "$path"/*) covered=1 ;; esac
    done < <(masked_paths)
    [ -n "$covered" ] || echo "$target"
  done <"$1"
}

check_view() { # <uid>
  local main info path real target pid
  main="$(systemctl show -P MainPID "user@$1.service" 2>/dev/null || echo 0)"
  info="$PROC/$main/mountinfo"
  if [ "$main" = 0 ] || [ ! -r "$info" ]; then
    bad "the account's user manager has no process to look at"
    return
  fi
  while read -r path; do
    real="$(readlink -f "$path" || true)"
    [ -n "$real" ] && [ -e "$real" ] || continue
    if masked_in "$info" "$real"; then ok "$path is masked"; else bad "$path is not masked for the account"; fi
  done < <(masked_paths)
  for path in /run /dev/shm /tmp /var/tmp; do
    if [ -n "$(mount_at "$info" "$path")" ] && [ "$(mount_at "$info" "$path")" != "$(mount_at "$PROC/1/mountinfo" "$path")" ]; then
      ok "$path is the account's own"
    else
      bad "$path is the host's, for the account too"
    fi
  done
  while read -r target; do
    bad "$target is a filesystem of the host's that the account can see: add it to VERIFY_MASKED_PATHS"
  done < <(unmasked_mounts <(findmnt -rno TARGET,FSTYPE --real))
  # A process of the account's outside its manager would see the host's own view.
  while read -r pid; do
    [ -e "$PROC/$pid" ] || continue
    [ "$(readlink "$PROC/$pid/ns/mnt" || true)" != "$(readlink "$PROC/1/ns/mnt")" ] || bad "process $pid of the account sees the host's own mounts"
  done < <(account_pids "$1")
}

# Of the sockets a probe found, the ones the account has no business with.
unexpected_sockets() { # <uid>, from standard input
  local path allowed
  local -a names
  read -ra names <<<"$VERIFY_ALLOWED_SOCKETS"
  while read -r path; do
    case "$path" in
      '' | "/run/user/$1"/* | "$FRONT_DIR"/* | /run/systemd/notify | /run/systemd/journal/stdout | /run/systemd/journal/socket) continue ;;
    esac
    for allowed in "${names[@]}"; do
      [ "$path" != "$allowed" ] || continue 2
      # An abstract name that changes with the process: its start, then more of a plain name, then the zero bytes some
      # programs pad it with, which the kernel's list shows as "@".
      [[ "$allowed" != *\* || ! "${path#"${allowed%\*}"}" =~ ^[A-Za-z0-9._-]+@*$ ]] || continue 2
    done
    echo "$path"
  done
}

# Every socket the account can connect to: those it may write to, in what it
# sees of the filesystem, and the abstract ones, which only a network namespace
# would hide and any process may connect to. A last line says it looked at all.
# shellcheck disable=SC2016 # the probe's own shell expands these
SOCKETS='
  { find / \( -path /proc -o -path /sys -o -path "$0" \) -prune -o -type s -writable -print 2>/dev/null
    awk '\''$8 ~ /^@/ && ($4 == "00010000" || $5 == "0002") { print $8 }'\'' /proc/net/unix; } | sort -u
  echo "embry0: that is all"'

check_sockets() { # <uid> <gid>
  local found path
  found="$(probe_as "$1" "$2" "$1" bash -c "$SOCKETS" "$VERIFY_HOME" || true)"
  if [ "$(tail -n 1 <<<"$found")" != "embry0: that is all" ] || ! grep -q "^$FRONT_DIR/docker.sock\$" <<<"$found"; then
    bad "the account's sockets could not be listed: its own daemon's was not among them"
    return
  fi
  while read -r path; do
    bad "the account can connect to $path: close it, or name it in VERIFY_ALLOWED_SOCKETS"
  done < <(sed '$d' <<<"$found" | unexpected_sockets "$1")
  ok "listed the sockets the account can connect to"
}

# --- what it may reach --------------------------------------------------------------
# shellcheck disable=SC2016 # the probe's own shell expands these
CONNECT='timeout 5 bash -c "exec 3<>/dev/tcp/\$0/\$1" "$0" "$1" 2>/dev/null && echo open || echo closed'

check_egress() { # <uid> <gid> <subuid> <subgid> <image>
  local uid=$1 gid=$2 subuid=$3 subgid=$4 image=$5 target host port network said who open_host open_port
  if said="$("$HERE/verify-egress.sh" --check)"; then ok "the egress rules are in place, for IPv4 and IPv6"; else bad "egress: $said"; fi
  open_host="${VERIFY_OPEN_PROBE%:*}" open_port="${VERIFY_OPEN_PROBE##*:}"
  for network in bridge host; do
    said="$(docker run --rm --network "$network" "$image" bash -c "$CONNECT" "$open_host" "$open_port" || true)"
    if [ "$said" = open ]; then ok "a container on the $network network reaches $VERIFY_OPEN_PROBE"; else bad "a container on the $network network and $VERIFY_OPEN_PROBE: ${said:-did not run}"; fi
  done
  for who in "$uid $gid" "$subuid $subgid"; do
    # shellcheck disable=SC2086 # two ids
    said="$(probe_as $who "$uid" bash -c "$CONNECT" "$open_host" "$open_port" || true)"
    if [ "$said" = open ]; then ok "a process of uid ${who% *} reaches $VERIFY_OPEN_PROBE"; else bad "a process of uid ${who% *} and $VERIFY_OPEN_PROBE: ${said:-did not run}"; fi
  done
  # Each target must answer the host: one that answers nobody would read as
  # blocked whatever the rules are.
  [ -n "$VERIFY_BLOCKED_PROBES" ] || bad "VERIFY_BLOCKED_PROBES is empty: the egress rules were not tried"
  for target in $VERIFY_BLOCKED_PROBES; do
    host="$(bare "${target%:*}")" port="${target##*:}"
    if ! connects "$target"; then
      bad "the host itself cannot reach $target, so it proves nothing: name another"
      continue
    fi
    for network in bridge host; do
      said="$(docker run --rm --network "$network" "$image" bash -c "$CONNECT" "$host" "$port" || true)"
      if [ "$said" = closed ]; then ok "a container on the $network network cannot reach $target"; else bad "a container on the $network network and $target: ${said:-did not run}"; fi
    done
    for who in "$uid $gid" "$subuid $subgid"; do
      # shellcheck disable=SC2086
      said="$(probe_as $who "$uid" bash -c "$CONNECT" "$host" "$port" || true)"
      if [ "$said" = closed ]; then ok "a process of uid ${who% *} cannot reach $target"; else bad "a process of uid ${who% *} and $target: ${said:-did not run}"; fi
    done
  done
}

# --- containers ----------------------------------------------------------------------
check_mounts() { # <image>
  local path said
  if docker run --rm -v /:/host:ro "$1" ls /host/usr/bin/env >/dev/null 2>&1; then
    ok "control: a container can mount /"
  else
    bad "control: a container cannot read the host's /usr/bin, so the masks were not tried"
  fi
  while read -r path; do
    [ -n "$(ls -A "$path" 2>/dev/null)" ] || continue
    # shellcheck disable=SC2016
    said="$(docker run --rm -v /:/host:ro "$1" bash -c '[ -n "$(ls -A "/host$0" 2>/dev/null)" ] && echo seen || echo empty' "$path" || true)"
    [ "$said" = empty ] || bad "a container and $path: ${said:-did not run}"
  done < <(masked_paths)
}

# A node any user of the host may open is closed to the account.
check_devices() { # <image>
  local device said
  while read -r device; do
    # shellcheck disable=SC2016
    setpriv --reuid=65534 --regid=65534 --clear-groups bash -c ': <"$0"' "$device" 2>/dev/null || {
      say "note: $device opens for nobody, so it was not tried"
      continue
    }
    # shellcheck disable=SC2016
    said="$(docker run --rm --privileged -v /dev:/hostdev "$1" bash -c 'if [ ! -e "$0" ]; then echo absent; elif (: <"$0") 2>/dev/null; then echo open; else echo closed; fi' "/hostdev/${device#/dev/}" || true)"
    case "$said" in
      closed) ok "$device is closed to a privileged container" ;;
      *) bad "$device: ${said:-did not run}" ;;
    esac
  done < <(find /dev -maxdepth 2 -type c -perm -0666 ! -path '/dev/net/*' ! -name fuse ! -name ptmx ! -name tty ! -name null ! -name zero ! -name full ! -name random ! -name urandom ! -path '/dev/pts/*' -print)
}

# What a run needs: a work directory the daemon can make, the socket as an
# image's ordinary user, and the ports its tests' containers publish.
check_run_needs() { # <image>
  local image=$1 work="$VERIFY_HOME/work" port said
  if docker run --rm -v "$work/check:$work/check" "$image" touch "$work/check/file" && [ -e "$work/check/file" ]; then ok "a container writes to $work"; else bad "a container cannot write to $work"; fi
  docker run --rm --user 0:0 -v "$work:$work" "$image" rm -r "$work/check" || bad "$work/check could not be removed"
  if docker run --rm --user 1000:1000 --group-add 0 --cap-drop ALL --security-opt no-new-privileges -v "$SOCKET:$SOCKET" "$image" test -w "$SOCKET"; then ok "an ordinary user in group 0 opens the socket"; else bad "an ordinary user in group 0 cannot open the socket"; fi
  # A whole exchange, not a connection: docker's own proxy accepts one for a
  # container that answers nobody.
  # shellcheck disable=SC2016 # perl's variables
  docker run -d --name embry0-check-port -p 127.0.0.1::8000 "$image" perl -MIO::Socket::INET -e \
    '$s = IO::Socket::INET->new(Listen => 5, LocalPort => 8000, ReuseAddr => 1) or die; while ($c = $s->accept) { print $c "embry0\n"; close $c }' >/dev/null
  port="$(docker port embry0-check-port 8000/tcp | head -n 1)"
  port="${port##*:}"
  [[ "$port" =~ ^[0-9]+$ ]] || port=0
  sleep 1
  # shellcheck disable=SC2016 # expanded by the container's shell
  said="$(docker run --rm --network host "$image" timeout 5 bash -c 'exec 3<>"/dev/tcp/localhost/$0"; head -n 1 <&3' "$port" 2>/dev/null || true)"
  if [ "$said" = embry0 ]; then ok "a runner reaches a published container at localhost"; else bad "a runner cannot reach a published container at localhost"; fi
  docker rm -f embry0-check-port >/dev/null
  docker run -d --name embry0-check-port -p 0.0.0.0::8000 "$image" sleep 60 >/dev/null
  port="$(docker port embry0-check-port 8000/tcp | head -n 1)"
  port="${port##*:}"
  [[ "$port" =~ ^[0-9]+$ ]] || port=0
  sleep 1
  say "report: a port a run publishes on 0.0.0.0 listens on the host at: $(ss -ltnH "sport = :$port" | awk '{print $4}' | paste -sd' ')"
  docker rm -f embry0-check-port >/dev/null
}

# What the slice denies holds in every network namespace, so a container's own
# shows it; a port that is not reserved is the control.
check_reserved_ports() { # <image>
  local item said listen
  [ -n "$VERIFY_RESERVED_PORTS" ] || return 0
  # shellcheck disable=SC2016 # perl's variables
  listen='print IO::Socket::INET->new(Listen => 1, LocalPort => $ARGV[0]) ? "open\n" : "$!\n"'
  for item in $VERIFY_RESERVED_PORTS; do
    said="$(docker run --rm --network none "$1" perl -MIO::Socket::INET -e "$listen" "${item%-*}" || true)"
    if [ "$said" = "Operation not permitted" ]; then ok "port ${item%-*} is refused to the account"; else bad "port ${item%-*} is reserved, and a container: ${said:-did not run}"; fi
  done
  said="$(docker run --rm --network none "$1" perl -MIO::Socket::INET -e "$listen" 0 || true)"
  [ "$said" = open ] || bad "control: a container listens on no port at all: ${said:-did not run}"
}

check_images() {
  local archive id
  for archive in "$IMAGES_DIR"/*.tar; do
    [ -e "$archive" ] || continue
    id="$(cat "${archive%.tar}.id" 2>/dev/null || true)"
    if [ -n "$id" ] && docker image inspect "$id" >/dev/null 2>&1; then
      ok "the image of $(basename "$archive") is on the daemon: $id"
    else
      bad "the image of $archive is not on the daemon: reset it"
    fi
  done
}

check_ended() {
  docker rm -f embry0-check-port >/dev/null 2>&1 || true
  rm -rf -- "${DOCKER_CONFIG:?}"
}

check_daemon() {
  local uid gid subuid subgid said there tool image="$VERIFY_PROBE_IMAGE"
  uid="$(id -u "$VERIFY_USER")" || die "no account $VERIFY_USER: run this without --check first"
  gid="$(id -g "$VERIFY_USER")"
  subuid="$(awk -F: -v n="$VERIFY_USER" '$1 == n {print $2; exit}' /etc/subuid)"
  subgid="$(awk -F: -v n="$VERIFY_USER" '$1 == n {print $2; exit}' /etc/subgid)"
  DOCKER_CONFIG="$(mktemp -d)" # empty: the caller's registry logins stay its own
  export DOCKER_CONFIG DOCKER_HOST="unix://$SOCKET"
  trap check_ended EXIT

  check_files "$uid"
  check_units "$uid"
  check_filesystem
  check_view "$uid"
  for tool in cron at; do
    if takes_jobs "$tool"; then bad "$tool takes jobs from $VERIFY_USER"; else ok "$tool takes no job from $VERIFY_USER"; fi
  done
  [ "$(stat -c '%U %a' "$FRONT_DIR") $(stat -c '%U %F' "$SOCKET")" = "root 755 root socket" ] || bad "$SOCKET is not a socket of root's in a directory of root's"
  check_sockets "$uid" "$gid"

  require_rootless_daemon
  ok "the daemon is rootless, on cgroup v2, and enforces memory, CPU and process limits"
  said="$(docker info --format '{{json .Labels}} {{json .DriverStatus}}')"
  if [[ "$said" == *embry0.daemon=verify* && "$said" != *containerd* ]]; then
    ok "it says it is the verify daemon, with Docker's own image store"
  else
    bad "its label or its image store: $said"
  fi
  there="$(docker ps -aq)" || die "the daemon does not list its containers"
  [ -z "$there" ] || die "the daemon has containers: check it while no verification run is going on"
  docker pull -q "$image" >/dev/null || die "the daemon cannot pull $image"
  require_containers_under "$SLICE" "$image"
  ok "containers run under $SLICE"
  check_container_slice "$uid" "$image"
  check_images
  check_egress "$uid" "$gid" "$subuid" "$subgid" "$image"
  check_mounts "$image"
  check_devices "$image"
  check_run_needs "$image"
  check_reserved_ports "$image"

  if [ "$checks_failed" -gt 0 ]; then die "$checks_failed checks failed: do not use this daemon"; fi
  say "ready: every check passed. Set local_egress_blocked_probes to: $VERIFY_BLOCKED_PROBES"
}
