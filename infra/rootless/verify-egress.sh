#!/usr/bin/env bash
# The host's egress rules for the verify account: what a verification run may
# not reach (docs/ops/provisioning.md, "A verification runner daemon").
# provision-verify-daemon.sh installs it as /usr/local/sbin/embry0-verify-egress
# with its settings in /etc/embry0/verify-egress.conf; a unit runs it before
# the account's user manager may start, and a timer every minute, since
# another tool that rewrites the host's rules can drop these.
#
# Every packet a rootless container sends leaves through a process of the
# account, so the rules match by owner. The account's subordinate ids are
# matched too: newuidmap lets it run a process of the host as any of them.
#
# Each run replaces the whole chain in one transaction, and only then puts the
# jump to it first in OUTPUT, so there is no moment with half the rules.
set -euo pipefail

CONF="${1:-/etc/embry0/verify-egress.conf}"
SUBUID_FILE="${SUBUID_FILE:-/etc/subuid}"
CHAIN=EMBRY0-VERIFY-OUT

# VERIFY_USER, HOST_RESOLVERS, BLOCKED_ADDRESSES (see the provisioning script)
# shellcheck disable=SC1090
. "$CONF"

NETS4=(0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.168.0.0/16 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4)
NETS6=(::1/128 ::ffff:0:0/96 64:ff9b::/96 fc00::/7 fe80::/10 ff00::/8)

uid="$(id -u "$VERIFY_USER")"
owners=("$uid")
while IFS=: read -r name start count; do
  if [ "$name" = "$VERIFY_USER" ] || [ "$name" = "$uid" ]; then
    owners+=("$start-$((start + count - 1))")
  fi
done <"$SUBUID_FILE"
[ "${#owners[@]}" -gt 1 ] || {
  echo "embry0-verify-egress: $VERIFY_USER has no subordinate ids in $SUBUID_FILE" >&2
  exit 1
}

own4="$(ip -o -4 addr show | awk '{sub("/.*", "", $4); print $4}')"
own6="$(ip -o -6 addr show scope global | awk '{sub("/.*", "", $4); print $4}')"

rules4() {
  local address proto
  echo "*filter"
  echo ":$CHAIN - [0:0]"
  for address in $HOST_RESOLVERS; do
    for proto in udp tcp; do
      echo "-A $CHAIN -d $address -p $proto -m $proto --dport 53 -j RETURN"
    done
  done
  for address in "${NETS4[@]}" $own4; do echo "-A $CHAIN -d $address -j REJECT"; done
  for address in $BLOCKED_ADDRESSES; do
    case "$address" in *:*) ;; *) echo "-A $CHAIN -d $address -j REJECT" ;; esac
  done
  echo "COMMIT"
}

rules6() {
  local address
  echo "*filter"
  echo ":$CHAIN - [0:0]"
  if [ -n "$own6" ]; then
    for address in "${NETS6[@]}" $own6; do echo "-A $CHAIN -d $address -j REJECT"; done
    for address in $BLOCKED_ADDRESSES; do
      case "$address" in *:*) echo "-A $CHAIN -d $address -j REJECT" ;; esac
    done
  else
    echo "-A $CHAIN -j REJECT"
  fi
  echo "COMMIT"
}

# The jumps come first in OUTPUT, one per owner. They are put in again only
# when they are not already there in that place: the new ones first, then the
# older copies go, so the account is never without one.
jump() { # <iptables or ip6tables>
  local ipt=$1 owner at first wanted=""
  for owner in "${owners[@]}"; do
    wanted+="-A OUTPUT -m owner --uid-owner $owner -j $CHAIN"$'\n'
  done
  first="$("$ipt" -S OUTPUT | grep '^-A' | head -n "${#owners[@]}" || true)"
  if [ "$first" != "${wanted%$'\n'}" ]; then
    for ((at = ${#owners[@]} - 1; at >= 0; at--)); do
      "$ipt" -w -I OUTPUT 1 -m owner --uid-owner "${owners[$at]}" -j "$CHAIN"
    done
  fi
  "$ipt" -S OUTPUT | grep '^-A' | grep -n -- "-j $CHAIN\$" | cut -d: -f1 | tail -n "+$((${#owners[@]} + 1))" | sort -rn |
    while read -r at; do "$ipt" -w -D OUTPUT "$at"; done
}

rules4 | iptables-restore -w --noflush
rules6 | ip6tables-restore -w --noflush
jump iptables
jump ip6tables
