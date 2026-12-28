#!/usr/bin/env bash
# Stand up the dedicated rootless Docker daemon that runs embry0's sandboxes
# (AGENT_RUNTIME=rootless). Run as root on the deploy host, once, and again
# after changing a setting below; every step is idempotent.
#
#   sudo infra/rootless/provision-sandbox-daemon.sh
#
# What it does, and why each step exists, is in docs/ops/provisioning.md
# ("A rootless sandbox daemon"). In short: an unprivileged account runs
# dockerd under rootlesskit as a systemd user service; its socket lives in
# /run/embry0-sandbox, the directory compose mounts into the orchestrator;
# every container it runs sits in one slice that carries the collective
# MemoryMax/CPUQuota/TasksMax ceiling for all sandboxes and proxies together.
# The account's whole user slice is capped too, a little higher, so the
# daemon and image builds are bounded as well.
#
# Settings (environment):
#   SANDBOX_USER         the account that owns the daemon        (embry0-sandbox)
#   SANDBOX_MEMORY_MAX   memory ceiling for all sandboxes        (8G)
#   SANDBOX_CPU_QUOTA    CPU ceiling, 100% per core              (400%)
#   SANDBOX_TASKS_MAX    process/thread ceiling                  (16384)
#   DAEMON_MEMORY_EXTRA  the daemon's room above the ceiling     (2G)
set -euo pipefail

SANDBOX_USER="${SANDBOX_USER:-embry0-sandbox}"
SANDBOX_MEMORY_MAX="${SANDBOX_MEMORY_MAX:-8G}"
SANDBOX_CPU_QUOTA="${SANDBOX_CPU_QUOTA:-400%}"
SANDBOX_TASKS_MAX="${SANDBOX_TASKS_MAX:-16384}"
DAEMON_MEMORY_EXTRA="${DAEMON_MEMORY_EXTRA:-2G}"
SOCKET_DIR=/run/embry0-sandbox
SOCKET="$SOCKET_DIR/docker.sock"
HERE="$(cd "$(dirname "$0")" && pwd)"

PROG=provision-sandbox-daemon
# shellcheck source=infra/rootless/lib.sh
. "$HERE/lib.sh"

[ "$(id -u)" = 0 ] || die "run as root"
require_account_name SANDBOX_USER "$SANDBOX_USER"
require_cpu_quota SANDBOX_CPU_QUOTA "$SANDBOX_CPU_QUOTA"
require_number SANDBOX_TASKS_MAX "$SANDBOX_TASKS_MAX"
parse_size sandbox_memory "$SANDBOX_MEMORY_MAX"
parse_size extra_memory "$DAEMON_MEMORY_EXTRA"
# shellcheck disable=SC2154 # parse_size sets both
user_memory_max=$((sandbox_memory + extra_memory))

# --- prerequisites -----------------------------------------------------------
# shellcheck disable=SC2119 # it takes only what else to look for
require_rootless_host

# --- kernel ------------------------------------------------------------------
# br_netfilter is the module the isolation chain depends on: with it absent,
# iptables never sees traffic between two containers on one bridge.
load_modules embry0-sandbox.conf br_netfilter ip_tables iptable_filter iptable_nat nf_conntrack xt_conntrack xt_limit xt_LOG xt_MASQUERADE xt_addrtype
[ -e /proc/sys/net/bridge/bridge-nf-call-iptables ] || die "br_netfilter is not available; the sandbox isolation chain cannot work without it"

# --- the account -------------------------------------------------------------
if ! id "$SANDBOX_USER" >/dev/null 2>&1; then
  useradd --create-home --user-group --shell /usr/sbin/nologin "$SANDBOX_USER"
  say "created account $SANDBOX_USER"
fi
uid="$(id -u "$SANDBOX_USER")"
home="$(getent passwd "$SANDBOX_USER" | cut -d: -f6)"
require_subordinate_ids "$SANDBOX_USER"

# --- socket directory ----------------------------------------------------------
# The orchestrator's compose service mounts this directory (not the socket
# file, which a daemon restart replaces) and joins the account's group.
printf 'd %s 0750 %s %s -\n' "$SOCKET_DIR" "$SANDBOX_USER" "$SANDBOX_USER" >/etc/tmpfiles.d/embry0-sandbox.conf
systemd-tmpfiles --create /etc/tmpfiles.d/embry0-sandbox.conf

# --- cgroups: delegation and the collective ceiling -----------------------------
# Delegation lets the rootless daemon set per-sandbox limits. The ceiling is
# the role the DinD container's own cgroup played (DIND_CPUS / DIND_MEMORY).
# It sits on embry0-sandboxes.slice, where the daemon puts every container
# (daemon.json "cgroup-parent"), so a sandbox that hits it is what the kernel
# kills, not dockerd. The user slice above it holds the daemon and builds as
# well, and gets the same CPU quota and DAEMON_MEMORY_EXTRA more memory.
install -d "/etc/systemd/system/user@$uid.service.d" "/etc/systemd/system/user-$uid.slice.d"
cat >"/etc/systemd/system/user@$uid.service.d/50-embry0-delegate.conf" <<EOF
[Service]
Delegate=cpu cpuset io memory pids
EOF
cat >"/etc/systemd/system/user-$uid.slice.d/50-embry0-ceiling.conf" <<EOF
[Slice]
MemoryMax=$user_memory_max
MemorySwapMax=0
CPUQuota=$SANDBOX_CPU_QUOTA
EOF
systemctl daemon-reload
loginctl enable-linger "$SANDBOX_USER"
systemctl start "user@$uid.service"

# --- the daemon --------------------------------------------------------------
units="$home/.config/systemd/user"
install -d -o "$SANDBOX_USER" -g "$SANDBOX_USER" -m 0700 "$home/.config" "$home/.config/docker" "$home/.config/systemd" "$units"
install -o "$SANDBOX_USER" -g "$SANDBOX_USER" -m 0644 "$HERE/daemon.json" "$home/.config/docker/daemon.json"
install -o "$SANDBOX_USER" -g "$SANDBOX_USER" -m 0644 "$HERE/docker.service" "$units/docker.service"
sed -e "s/@MEMORY_MAX@/$SANDBOX_MEMORY_MAX/" -e "s/@CPU_QUOTA@/$SANDBOX_CPU_QUOTA/" -e "s/@TASKS_MAX@/$SANDBOX_TASKS_MAX/" \
  "$HERE/embry0-sandboxes.slice" >"$units/embry0-sandboxes.slice"
chown "$SANDBOX_USER:$SANDBOX_USER" "$units/embry0-sandboxes.slice"
user_systemctl() { systemctl --user --machine="$SANDBOX_USER@" "$@"; }
user_systemctl daemon-reload
user_systemctl enable docker.service
user_systemctl restart docker.service

for _ in $(seq 1 60); do
  [ -S "$SOCKET" ] && break
  sleep 1
done
[ -S "$SOCKET" ] || die "the daemon did not create $SOCKET; see: journalctl --user -M $SANDBOX_USER@ -u docker"

# --- verify ------------------------------------------------------------------
export DOCKER_HOST="unix://$SOCKET"
require_rootless_daemon
# Every sandbox runs under runc: gVisor is not offered under rootless (runsc
# would need --ignore-cgroups, which drops the per-sandbox limits).
grep -q '"DefaultRuntime":"runc"' <<<"$(docker info --format '{{json .}}')" || die "the daemon on $SOCKET does not default to runc"
if grep -q 'runsc' <<<"$(docker info --format '{{json .Runtimes}}')"; then
  die "the daemon on $SOCKET registers runsc; gVisor is not offered under AGENT_RUNTIME=rootless (docs/ops/provisioning.md)"
fi
require_containers_under embry0-sandboxes.slice busybox:1.36
say "ready: DOCKER_HOST=unix://$SOCKET, group $SANDBOX_USER (gid $(id -g "$SANDBOX_USER")), sandbox ceiling MemoryMax=$SANDBOX_MEMORY_MAX CPUQuota=$SANDBOX_CPU_QUOTA TasksMax=$SANDBOX_TASKS_MAX"
