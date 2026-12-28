# shellcheck shell=bash
# What provision-sandbox-daemon.sh and provision-verify-daemon.sh share: each
# sets up a rootless Docker daemon under an account of its own. Sourced, never
# run; its messages carry the name of the script that was.
PROG="$(basename "$0" .sh)"

say() { echo "$PROG: $*"; }
die() {
  echo "$PROG: $*" >&2
  exit 1
}

# A size such as 8G, into <variable> in bytes. Not printed: a die inside $()
# would end the subshell alone, and the caller would go on with no number.
parse_size() { # <variable> <value>
  local number="${2%[KMGTkmgt]}" shift=0
  case "$number" in '' | *[!0-9]*) die "not a size: '$2' (use e.g. 8G)" ;; esac
  case "${2#"$number"}" in
    [Kk]) shift=10 ;;
    [Mm]) shift=20 ;;
    [Gg]) shift=30 ;;
    [Tt]) shift=40 ;;
  esac
  printf -v "$1" %s $((10#$number << shift))
}

require_account_name() { # <variable> <value>
  case "$2" in '' | *[!a-z0-9_-]*) die "$1 must be a plain account name, got '$2'" ;; esac
}

require_cpu_quota() { # <variable> <value>
  [[ "$2" =~ ^[0-9]+%$ ]] || die "$1 must be a percentage such as 400%, got '$2'"
}

require_plain_path() { # <variable> <value>
  local tree
  [[ "$2" =~ ^(/[A-Za-z0-9._-]+)+$ && ! "$2/" =~ /\.\.?/ ]] || die "$1: not a plain absolute path with no slash at its end: '$2'"
  for tree in /bin /boot /dev /etc /lib /lib64 /proc /run /sbin /sys /tmp /usr /var /var/lib /var/run; do
    [ "$2" != "$tree" ] || die "$1: $2 is one the daemon itself needs"
  done
}

require_number() { # <variable> <value>
  case "$2" in '' | *[!0-9]*) die "$1 must be a number, got '$2'" ;; esac
}

require_rootless_host() { # [more commands...]
  local bin missing=()
  # Each as a file: a script may have a function of that name.
  for bin in docker dockerd dockerd-rootless.sh rootlesskit newuidmap newgidmap slirp4netns iptables systemctl loginctl "$@"; do
    type -P "$bin" >/dev/null || missing+=("$bin")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    die "missing: ${missing[*]}. Install Docker Engine with its rootless extras (docker-ce-rootless-extras), uidmap, slirp4netns, iptables and dbus-user-session from your distribution or Docker's repository."
  fi
  [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ] || die "cgroup v2 is required: without it a rootless daemon cannot enforce --memory, --cpus or --pids-limit"
}

# An unprivileged namespace cannot load modules, so root loads them here and
# at every boot.
load_modules() { # <modules-load.d file name> <module...>
  local file=$1 module
  shift
  printf '%s\n' "# embry0 rootless daemon (infra/rootless)" "$@" >"/etc/modules-load.d/$file"
  for module in "$@"; do
    modprobe "$module" 2>/dev/null || say "note: modprobe $module failed (fine if it is built into the kernel)"
  done
}

require_subordinate_ids() { # <account>
  local file
  for file in /etc/subuid /etc/subgid; do
    grep -q "^$1:" "$file" 2>/dev/null ||
      die "$1 has no range in $file; add one of at least 65536 ids (usermod --add-subuids / --add-subgids)"
  done
}

# DOCKER_HOST's daemon is rootless and able to hold a container to its limits.
require_rootless_daemon() {
  local info
  info="$(docker info --format '{{json .}}')" || die "the daemon on $DOCKER_HOST does not answer"
  grep -q 'name=rootless' <<<"$info" || die "the daemon on $DOCKER_HOST is not rootless"
  grep -q '"CgroupVersion":"2"' <<<"$info" || die "the daemon on $DOCKER_HOST is not on cgroup v2"
  grep -q '"MemoryLimit":true' <<<"$info" || die "the daemon on $DOCKER_HOST cannot enforce memory limits (cgroup delegation)"
  grep -q '"CpuCfsQuota":true' <<<"$info" || die "the daemon on $DOCKER_HOST cannot enforce CPU limits (cgroup delegation)"
  grep -q '"PidsLimit":true' <<<"$info" || die "the daemon on $DOCKER_HOST cannot enforce pids limits (cgroup delegation)"
}

# A ceiling is only real if the containers land under it. Read from the host
# side: inside, a cgroup namespace shows the container its own root.
require_containers_under() { # <slice> <image>
  local probe pid cgroup
  probe="$(docker run -d --rm --network none "$2" sleep 30)" || die "could not start a probe container"
  [[ "$probe" =~ ^[0-9a-f]{64}$ ]] || die "the daemon gave no container id"
  pid="$(docker inspect -f '{{.State.Pid}}' "$probe")"
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || die "the daemon gave no process of the probe container's"
  cgroup="$(cat "/proc/$pid/cgroup")"
  docker rm -f "$probe" >/dev/null
  grep -q "/$1/" <<<"$cgroup" || die "containers do not run under $1: $cgroup"
}
