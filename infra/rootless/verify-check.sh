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
# setpriv takes the ids inside that unit: systemd's User= knows no id without
# an account's name, which a subordinate one never has. check_probes reads that
# each probe is who, where and what it should be.
probe_as() { # <uid> <gid> <account's uid> <command...>
  local user=$1 group=$2 uid=$3 line
  local -a view=()
  shift 3
  while read -r line; do view+=(-p "$line"); done < <(view_properties "$uid")
  systemd-run --quiet --collect --wait --pipe --slice="user-$uid.slice" \
    -p RuntimeMaxSec=300 "${view[@]}" -- setpriv --reuid "$user" --regid "$group" --clear-groups "$@" | head -c 4194304 | tr -cd '[:print:]\n'
}

PROBE=embry0-check-probe
# Run a container to its end: what it wrote, and its exit code; 125 when it did
# not run, or that cannot be told. Not an attached `docker run`: its client
# closes its own side at once, and systemd-socket-proxyd, which carries the
# orchestrator's socket, then ends both, so the output is lost and the code is 0.
contained() { # <docker run's arguments>
  local code=125
  docker rm -fv "$PROBE" >/dev/null 2>&1 || true
  if docker run -d --name "$PROBE" "$@" >/dev/null; then
    code="$(docker wait "$PROBE")" || code=125
    docker logs "$PROBE" || code=125
  fi
  # A name that stays would be the next probe's.
  docker rm -fv "$PROBE" >/dev/null 2>&1 || code=125
  [[ "$code" =~ ^[0-9]{1,3}$ ]] || code=125
  return "$code"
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

# What of the host a process sees that it should not: each masked path, and each
# directory that should be the account's own.
shown_in() { # <the process's mountinfo>
  local info path real
  info="$(cat "$1")"
  while read -r path; do
    real="$(readlink -f "$path" || true)"
    [ -n "$real" ] && [ -e "$real" ] || continue
    masked_in /dev/stdin "$real" <<<"$info" || echo "$path"
  done < <(masked_paths)
  for path in /run /dev/shm /tmp /var/tmp; do
    real="$(mount_at /dev/stdin "$path" <<<"$info")"
    [ -n "$real" ] && [ "$real" != "$(mount_at "$PROC/1/mountinfo" "$path")" ] || echo "$path"
  done
}

# systemd's own helper that ends the manager's PAM session. It is forked before
# the manager gets its view, so it has the host's; it runs nothing of the
# account's, and the kernel lets no process of the account into it (its files in
# /proc are root's). The account can make no such process: whatever the manager
# starts, or takes over, has the manager's view, and who has the host's cannot
# become the manager's child.
is_pam_helper() { # <pid> <the manager's pid>
  [ "$(awk '$1 == "PPid:" {print $2}' "$PROC/$1/status")" = "$2" ] &&
    [ "$(stat -c %u "$PROC/$1/ns")" = 0 ] && grep -qx $'Name:\t(sd-pam)' "$PROC/$1/status"
}

check_view() { # <uid>
  local main info path target pid shown helpers=0
  main="$(systemctl show -P MainPID "user@$1.service" 2>/dev/null || echo 0)"
  info="$PROC/$main/mountinfo"
  if [ "$main" = 0 ] || [ ! -r "$info" ]; then
    bad "the account's user manager has no process to look at"
    return
  fi
  shown="$(shown_in "$info")"
  while read -r path; do [ -z "$path" ] || bad "$path is the host's own, for the account too"; done <<<"$shown"
  [ -n "$shown" ] || ok "every masked path is masked, and /run, /dev/shm, /tmp and /var/tmp are the account's own"
  while read -r target; do
    bad "$target is a filesystem of the host's that the account can see: add it to VERIFY_MASKED_PATHS"
  done < <(unmasked_mounts <(findmnt -rno TARGET,FSTYPE --real))
  # A process of the account's outside its manager would see the host's own view.
  while read -r pid; do
    [ -e "$PROC/$pid" ] || continue
    [ "$(readlink "$PROC/$pid/ns/mnt" || true)" = "$(readlink "$PROC/1/ns/mnt")" ] || continue
    if is_pam_helper "$pid" "$main" && [ $((helpers += 1)) = 1 ]; then continue; fi
    bad "process $pid of the account sees the host's own mounts"
  done < <(account_pids "$1")
}

# The probes below say what the account may do only if they are the account: its
# id, no capability, its slice, its view. One that never started says nothing.
# shellcheck disable=SC2016 # the probe's own shell expands these
WHO='echo "$(id -ru) $(id -u) $(id -rg) $(id -g) $(id -G)"
  awk '\''/^Cap(Inh|Prm|Eff|Amb):/ { if ($2 !~ /^0+$/) held = 1; n++ } END { print (n == 4 && !held ? "no capability" : "capabilities") }'\'' /proc/self/status
  cat /proc/self/cgroup /proc/self/mountinfo
  echo "embry0: that is all"'

check_probes() { # <uid> <gid> <subuid> <subgid>
  local uid=$1 who user group said shown
  for who in "$1 $2" "$3 $4"; do
    user="${who% *}" group="${who#* }"
    said="$(probe_as "$user" "$group" "$uid" bash -c "$WHO" || true)"
    if [ "$(tail -n 1 <<<"$said")" != "embry0: that is all" ]; then
      bad "a process of uid $user did not run"
      continue
    fi
    shown="$(shown_in /dev/stdin <<<"$said" | paste -sd' ')"
    if [ "$(sed -n 1p <<<"$said")" != "$user $user $group $group $group" ]; then
      bad "a process of uid $user is another: $(sed -n 1p <<<"$said")"
    elif [ "$(sed -n 2p <<<"$said")" != "no capability" ]; then
      bad "a process of uid $user has capabilities"
    elif [[ "$(sed -n 3p <<<"$said")" != "0::/user.slice/user-$uid.slice/"* ]]; then
      bad "a process of uid $user is not in the account's slice: $(sed -n 3p <<<"$said")"
    elif [ -n "$shown" ]; then
      bad "a process of uid $user sees the host's own $shown"
    else
      ok "a process of uid $user runs, in the account's slice, with its view and no capability"
    fi
  done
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

# The processes that listen on a socket.
holders() { # <socket>
  ss -xlpH | awk -v path="$1" '$5 == path' | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u || true
}

# Whether the service of that name, and nothing else, listens on a socket: its
# own processes, or systemd, which holds it for the service's socket unit.
held_by_service() { # <socket> <service>
  local pid pids
  pids="$(holders "$1")"
  [ -n "$pids" ] || return 1
  for pid in $pids; do
    if [ "$pid" = 1 ]; then
      systemctl show -P Listen "$2.socket" | grep -qxF "$1 (Stream)" || return 1
    else
      [ "$(cat "$PROC/$pid/cgroup")" = "0::/system.slice/$2.service" ] || return 1
    fi
  done
}

# The sockets a stock host has that any user may connect to and that do nothing
# for one who is not root. A name says little, since any process may take an
# abstract one: it counts only while the program it is for listens there.
#   multipathd  asks the kernel who connected. Whoever is not root may only list
#               the host's disks, which /sys shows as well.
#   iscsid      asks too, and refuses everybody but root.
#   docker      its client listens while a plugin of it (compose, buildx) runs, to
#               tell that one to end. It reads nothing, and is gone with the command.
harmless_socket() { # <uid> <socket>
  local pid pids program
  case "$2" in
    @/org/kernel/linux/storage/multipathd) held_by_service "$2" multipathd ;;
    @ISCSIADM_ABSTRACT_NAMESPACE) held_by_service "$2" iscsid ;;
    @docker_cli_*)
      [[ "$2" =~ ^@docker_cli_[0-9a-f]{32}$ ]] || return 1
      pids="$(holders "$2")"
      [ -n "$pids" ] || { ! grep -qF " $2" "$PROC/net/unix"; return; }
      program="$(readlink -f "$(type -P docker || true)")" || return 1
      for pid in $pids; do
        [ "$(readlink "$PROC/$pid/exe")" = "$program" ] && ! account_pids "$1" | grep -qx "$pid" || return 1
      done
      ;;
    *) return 1 ;;
  esac
}

check_sockets() { # <uid> <gid>
  local found path pid holder
  found="$(probe_as "$1" "$2" "$1" bash -c "$SOCKETS" "$VERIFY_HOME" || true)"
  if [ "$(tail -n 1 <<<"$found")" != "embry0: that is all" ] || ! grep -q "^$FRONT_DIR/docker.sock\$" <<<"$found"; then
    bad "the account's sockets could not be listed: its own daemon's was not among them"
    return
  fi
  while read -r path; do
    if harmless_socket "$1" "$path"; then
      ok "$path does nothing for one who is not root"
      continue
    fi
    holder=""
    for pid in $(holders "$path"); do holder+="${holder:+, }$(tr -cd '[:print:]' <"$PROC/$pid/comm" || true) (process $pid)"; done
    bad "the account can connect to $path, where ${holder:-a process that is gone by now} listens. Stop that service or close its socket to other users; or, if it does nothing for whoever connects that a run may not have, name it: VERIFY_ALLOWED_SOCKETS=$path"
  done < <(sed '$d' <<<"$found" | unexpected_sockets "$1")
  ok "listed the sockets the account can connect to"
}

# --- what it may reach --------------------------------------------------------------
# shellcheck disable=SC2016 # the probe's own shell expands these
CONNECT='timeout 5 bash -c "echo trying; exec 3<>/dev/tcp/\$0/\$1 && echo open" "$0" "$1" 2>/dev/null; echo done'

# What a probe with that command found. Only one that was there to try, and said
# it was done, found anything: no answer is never "closed".
answer() { # <what it wrote>
  case "$(paste -sd' ' <<<"$1")" in
    "trying open done") echo open ;;
    "trying done") echo closed ;;
    *) echo "did not run" ;;
  esac
}

check_egress() { # <uid> <gid> <subuid> <subgid> <image>
  local uid=$1 gid=$2 subuid=$3 subgid=$4 image=$5 target host port network said who open_host open_port
  if said="$("$HERE/verify-egress.sh" --check)"; then ok "the egress rules are in place, for IPv4 and IPv6"; else bad "egress: $said"; fi
  open_host="${VERIFY_OPEN_PROBE%:*}" open_port="${VERIFY_OPEN_PROBE##*:}"
  for network in bridge host; do
    said="$(answer "$(contained --network "$network" "$image" bash -c "$CONNECT" "$open_host" "$open_port" || true)")"
    if [ "$said" = open ]; then ok "a container on the $network network reaches $VERIFY_OPEN_PROBE"; else bad "a container on the $network network and $VERIFY_OPEN_PROBE: $said"; fi
  done
  for who in "$uid $gid" "$subuid $subgid"; do
    # shellcheck disable=SC2086 # two ids
    said="$(answer "$(probe_as $who "$uid" bash -c "$CONNECT" "$open_host" "$open_port" || true)")"
    if [ "$said" = open ]; then ok "a process of uid ${who% *} reaches $VERIFY_OPEN_PROBE"; else bad "a process of uid ${who% *} and $VERIFY_OPEN_PROBE: $said"; fi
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
      said="$(answer "$(contained --network "$network" "$image" bash -c "$CONNECT" "$host" "$port" || true)")"
      if [ "$said" = closed ]; then ok "a container on the $network network cannot reach $target"; else bad "a container on the $network network and $target: $said"; fi
    done
    for who in "$uid $gid" "$subuid $subgid"; do
      # shellcheck disable=SC2086
      said="$(answer "$(probe_as $who "$uid" bash -c "$CONNECT" "$host" "$port" || true)")"
      if [ "$said" = closed ]; then ok "a process of uid ${who% *} cannot reach $target"; else bad "a process of uid ${who% *} and $target: $said"; fi
    done
  done
}

# --- containers ----------------------------------------------------------------------
check_mounts() { # <image>
  local path said
  if contained -v /:/host:ro "$1" ls /host/usr/bin/env >/dev/null 2>&1; then
    ok "control: a container can mount /"
  else
    bad "control: a container cannot read the host's /usr/bin, so the masks were not tried"
  fi
  while read -r path; do
    [ -n "$(ls -A "$path" 2>/dev/null)" ] || continue
    # shellcheck disable=SC2016
    said="$(contained -v /:/host:ro "$1" bash -c '[ -n "$(ls -A "/host$0" 2>/dev/null)" ] && echo seen || echo empty' "$path" || true)"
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
    said="$(contained --privileged -v /dev:/hostdev "$1" bash -c 'if [ ! -e "$0" ]; then echo absent; elif (: <"$0") 2>/dev/null; then echo open; else echo closed; fi' "/hostdev/${device#/dev/}" || true)"
    case "$said" in
      closed) ok "$device is closed to a privileged container" ;;
      *) bad "$device: ${said:-did not run}" ;;
    esac
  done < <(find /dev -maxdepth 2 -type c -perm -0666 ! -path '/dev/net/*' ! -name fuse ! -name ptmx ! -name tty ! -name null ! -name zero ! -name full ! -name random ! -name urandom ! -path '/dev/pts/*' -print)
}

# The daemon that runs, which goes on as it was when the host's Docker is
# upgraded, and the program the next reset starts.
check_version() {
  local running installed
  running="$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)"
  installed="$(installed_docker || true)"
  if ! docker_is_enough "$installed"; then
    bad "the Docker installed here is ${installed:-of a version that cannot be read}, not $MIN_DOCKER or later: $UPGRADE"
  elif ! docker_is_enough "$running"; then
    bad "the daemon still runs Docker ${running:-of a version that cannot be read}, not $MIN_DOCKER or later, though $installed is installed: $0 --reset"
  else
    ok "the daemon runs Docker $running, and $installed is installed: $MIN_DOCKER or later"
  fi
}
UPGRADE="upgrade the host's Docker Engine (docs/ops/provisioning.md, \"Upgrade the host's Docker\"), then $0 --reset"

# Copy a file into a container that is made and not started, as test libraries
# do, then have the container read it: what it wrote, or why there is nothing.
copied() { # <file> <image> <docker create's options...>
  local file=$1 image=$2 said code
  shift 2
  docker rm -fv "$PROBE" >/dev/null 2>&1 || true
  if ! said="$(docker create --user 0:0 --name "$PROBE" "$@" "$image" bash -c \
    'cat /embry0-copy; ! grep -q " /embry0-ro ro[, ]" /proc/self/mountinfo || echo beside a read-only mount' 2>&1)"; then
    said="no container was made: $said"
  elif said="$(docker cp "$file" "$PROBE:/embry0-copy" 2>&1)"; then
    code="$(docker start "$PROBE" >/dev/null && docker wait "$PROBE")" || code=""
    said="$(docker logs "$PROBE" 2>&1)" || code=""
    [ "$code" = 0 ] || said="the container did not run to its end: $said"
  fi
  # A name that stays would be the next probe's.
  docker rm -fv "$PROBE" >/dev/null 2>&1 || said="the container was not removed: $said"
  paste -sd' ' <<<"$said"
}

# Docker mounts a container's bind mounts anew for a copy. Before MIN_DOCKER it
# did so without the flags of the filesystem they are on, which the kernel
# refuses in a user namespace.
check_copy() { # <image>
  local from="$VERIFY_HOME/work/check-copy" file said
  file="$(mktemp)" && echo "embry0 copy" >"$file" || {
    bad "no file could be made to copy"
    return
  }
  said="$(copied "$file" "$1")"
  if [ "$said" != "embry0 copy" ]; then
    bad "control: a file cannot be copied into a container at all: ${said:-it was not there}"
  else
    said="$(copied "$file" "$1" -v "$from:/embry0-ro:ro")"
    if [ "$said" = "embry0 copy beside a read-only mount" ]; then
      ok "a file is copied into a container that has a read-only bind mount"
    else
      bad "a file cannot be copied into a container that has a read-only bind mount: ${said:-it was not there}. The likely cause is a daemon that runs a Docker before $MIN_DOCKER: $UPGRADE"
    fi
    contained --user 0:0 -v "$VERIFY_HOME/work:$VERIFY_HOME/work" "$1" rm -rf "$from" || bad "$from could not be removed"
  fi
  rm -f -- "${file:?}"
}

# What a run needs: a work directory the daemon can make, the socket as an
# image's ordinary user, and the ports its tests' containers publish.
check_run_needs() { # <uid> <image>
  local uid=$1 image=$2 work="$VERIFY_HOME/work" address port said listening
  if contained -v "$work/check:$work/check" "$image" touch "$work/check/file" && [ -e "$work/check/file" ]; then ok "a container writes to $work"; else bad "a container cannot write to $work"; fi
  contained --user 0:0 -v "$work:$work" "$image" rm -r "$work/check" || bad "$work/check could not be removed"
  if contained --user 1000:1000 --group-add 0 --cap-drop ALL --security-opt no-new-privileges -v "$SOCKET:$SOCKET" "$image" test -w "$SOCKET"; then ok "an ordinary user in group 0 opens the socket"; else bad "an ordinary user in group 0 cannot open the socket"; fi
  # A whole exchange, not a connection: docker's own proxy accepts one for a
  # container that answers nobody.
  for address in 127.0.0.1 0.0.0.0; do
    # shellcheck disable=SC2016 # perl's variables
    docker run -d --name "$PROBE-port" -p "$address::8000" "$image" perl -MIO::Socket::INET -e \
      '$s = IO::Socket::INET->new(Listen => 5, LocalPort => 8000, ReuseAddr => 1) or die; while ($c = $s->accept) { print $c "embry0\n"; close $c }' >/dev/null || true
    port="$(docker port "$PROBE-port" 8000/tcp | head -n 1 || true)"
    port="${port##*:}"
    [[ "$port" =~ ^[0-9]+$ ]] || port=0
    sleep 1
    # shellcheck disable=SC2016 # expanded by the container's shell
    said="$(contained --network host "$image" timeout 5 bash -c 'exec 3<>"/dev/tcp/localhost/$0"; head -n 1 <&3' "$port" 2>/dev/null || true)"
    if [ "$said" = embry0 ]; then ok "a runner reaches a container published on $address at localhost"; else bad "a runner cannot reach a container published on $address at localhost"; fi
    if ! listening="$(account_listeners "$uid")"; then
      bad "could not list what listens on the host"
    elif [ -n "$listening" ]; then
      bad "with a port published on $address the account listens on the host itself at $(paste -sd' ' <<<"$listening")"
    else
      ok "with a port published on $address nothing of the account's listens on the host"
    fi
    docker rm -fv "$PROBE-port" >/dev/null || true
  done
}

# The TCP addresses the account listens on in the host's own network namespace.
# Not UDP: slirp4netns opens a UDP socket for every one a container sends from.
account_listeners() { # <uid>
  local found
  found="$(ss -ltnHe)" || return 1
  awk -v ranges="$(account_ids "$1")" '
    BEGIN { n = split(ranges, r, /[ \n]/) }
    {
      for (i = 6; i <= NF; i++) if ($i ~ /^uid:[0-9]+$/)
        for (k = 1; k < n; k += 2)
          if (substr($i, 5) + 0 >= r[k] + 0 && substr($i, 5) + 0 <= r[k + 1] + 0) { print $4; next }
    }' <<<"$found"
}

# What the slice denies holds in every network namespace, so a container's own
# shows it; a port that is not reserved is the control.
check_reserved_ports() { # <image>
  local item said listen
  [ -n "$VERIFY_RESERVED_PORTS" ] || return 0
  # shellcheck disable=SC2016 # perl's variables
  listen='print IO::Socket::INET->new(Listen => 1, LocalPort => $ARGV[0]) ? "open\n" : "$!\n"'
  for item in $VERIFY_RESERVED_PORTS; do
    said="$(contained --network none "$1" perl -MIO::Socket::INET -e "$listen" "${item%-*}" || true)"
    if [ "$said" = "Operation not permitted" ]; then ok "port ${item%-*} is refused to the account"; else bad "port ${item%-*} is reserved, and a container: ${said:-did not run}. This host's systemd or kernel may not enforce it: --drop VERIFY_RESERVED_PORTS=$item"; fi
  done
  said="$(contained --network none "$1" perl -MIO::Socket::INET -e "$listen" 0 || true)"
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
  docker rm -fv "$PROBE" "$PROBE-port" >/dev/null 2>&1 || true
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
  check_probes "$uid" "$gid" "$subuid" "$subgid"
  check_sockets "$uid" "$gid"

  require_rootless_daemon
  ok "the daemon is rootless, on cgroup v2, and enforces memory, CPU and process limits"
  check_version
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
  check_run_needs "$uid" "$image"
  check_copy "$image"
  check_reserved_ports "$image"

  if [ "$checks_failed" -gt 0 ]; then die "$checks_failed checks failed: do not use this daemon"; fi
  say "ready: every check passed. Set local_egress_blocked_probes to: $VERIFY_BLOCKED_PROBES"
}
