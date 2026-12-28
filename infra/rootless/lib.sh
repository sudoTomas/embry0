# shellcheck shell=bash
# What provision-sandbox-daemon.sh and provision-verify-daemon.sh share: each
# sets up a rootless Docker daemon under an account of its own. Sourced, never
# run; the caller sets PROG, the name its messages carry.

say() { echo "$PROG: $*"; }
die() {
  echo "$PROG: $*" >&2
  exit 1
}

# A size such as 8G, in bytes.
to_bytes() {
  local value=$1 number unit
  number="${value%[KMGTkmgt]}"
  unit="${value#"$number"}"
  case "$number" in '' | *[!0-9]*) die "not a size: '$value' (use e.g. 8G)" ;; esac
  case "$unit" in
    '') echo "$number" ;;
    [Kk]) echo $((number << 10)) ;;
    [Mm]) echo $((number << 20)) ;;
    [Gg]) echo $((number << 30)) ;;
    [Tt]) echo $((number << 40)) ;;
  esac
}

require_account_name() { # <variable> <value>
  case "$2" in '' | *[!a-z0-9_-]*) die "$1 must be a plain account name, got '$2'" ;; esac
}

require_cpu_quota() { # <variable> <value>
  [[ "$2" =~ ^[0-9]+%$ ]] || die "$1 must be a percentage such as 400%, got '$2'"
}

require_number() { # <variable> <value>
  case "$2" in '' | *[!0-9]*) die "$1 must be a number, got '$2'" ;; esac
}

require_rootless_host() { # [more commands...]
  local bin missing=()
  for bin in dockerd dockerd-rootless.sh rootlesskit newuidmap newgidmap slirp4netns iptables runuser systemctl loginctl "$@"; do
    command -v "$bin" >/dev/null 2>&1 || missing+=("$bin")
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

# The orchestrator's compose service mounts this directory (not the socket
# file, which a daemon restart replaces) and joins the account's group.
make_socket_dir() { # <tmpfiles.d file name> <directory> <account>
  printf 'd %s 0750 %s %s -\n' "$2" "$3" "$3" >"/etc/tmpfiles.d/$1"
  systemd-tmpfiles --create "/etc/tmpfiles.d/$1"
}

as_account() { # <account> <command...>
  local account=$1
  shift
  (cd / && runuser -u "$account" -- "$@")
}

write_as() { # <account> <file>, from standard input
  # shellcheck disable=SC2016 # $1 is the inner shell's
  as_account "$1" sh -c 'umask 022 && cat >"$1"' sh "$2"
}

user_systemctl() { # <account> <systemctl arguments...>
  local account=$1
  shift
  systemctl --user --machine="$account@" "$@"
}

# Install the account's user units and configuration and (re)start its daemon.
# Each file is given ready to install: any placeholder is filled in already.
# They are written as the account, not as root: it owns the directories above
# them, and could have made one a link.
start_user_daemon() { # <account> <home> <socket> <daemon.json> <docker.service> <slice name> <slice file>
  local account=$1 home=$2 socket=$3 units="$2/.config/systemd/user"
  as_account "$account" install -d -m 0700 "$home/.config" "$home/.config/docker" "$home/.config/systemd" "$units"
  write_as "$account" "$home/.config/docker/daemon.json" <"$4"
  write_as "$account" "$units/docker.service" <"$5"
  write_as "$account" "$units/$6" <"$7"
  user_systemctl "$account" daemon-reload
  user_systemctl "$account" enable docker.service
  user_systemctl "$account" restart docker.service
  for _ in $(seq 1 60); do
    [ -S "$socket" ] && break
    sleep 1
  done
  [ -S "$socket" ] || die "the daemon did not create $socket; see: journalctl --user -M $account@ -u docker"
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
  local probe cgroup
  probe="$(docker run -d --rm --network none "$2" sleep 30)" || die "could not start a probe container"
  cgroup="$(cat "/proc/$(docker inspect -f '{{.State.Pid}}' "$probe")/cgroup")"
  docker rm -f "$probe" >/dev/null
  grep -q "/$1/" <<<"$cgroup" || die "containers do not run under $1: $cgroup"
}
