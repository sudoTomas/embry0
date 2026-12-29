#!/usr/bin/env bash
# The host's egress rules for the verify account: what a verification run may
# not reach (docs/ops/provisioning.md, "A verification runner daemon").
# provision-verify-daemon.sh installs it with its settings in
# /etc/embry0/verify.conf; a unit runs it before the account's user manager may
# start, and a timer every minute, since another tool that rewrites the host's
# rules can drop these.
#
# Every packet a rootless container sends leaves through a process of the
# account, so the rules match by owner. The account's subordinate ids are
# matched too: newuidmap lets it run a process of the host as any of them.
#
# Nor may the account answer: a packet that replies to a connection somebody
# else opened is refused first of all, wherever it goes. So a process of the
# account's that listens on the host itself serves no TCP connection. UDP has
# none: an answer sent from another address than the one that was asked is a new
# flow to conntrack, and goes where the rules below let the account send.
#
# Each run replaces the whole chain in one transaction, and only then puts the
# jumps to it first in OUTPUT, so there is no moment with half the rules.
#
#   verify-egress.sh           put the rules in place
#   verify-egress.sh --check   say what of them is missing, and change nothing
#   verify-egress.sh --remove  take them out
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=infra/rootless/lib.sh
. "$HERE/lib.sh"
# shellcheck source=infra/rootless/verify-lib.sh
. "$HERE/verify-lib.sh"
CONF="${VERIFY_CONF:-$CONF}"
RESOLV_FILES="${RESOLV_FILES:-/run/systemd/resolve/resolv.conf /etc/resolv.conf}"
CHAIN=EMBRY0-VERIFY-OUT
TAG=embry0-verify

[ -e "$CONF" ] || die "no $CONF: run provision-verify-daemon.sh"
load_settings

NETS4=(0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.168.0.0/16 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4)
NETS6=(::1/128 ::ffff:0.0.0.0/96 64:ff9b::/96 fc00::/7 fe80::/10 ff00::/8)

uid="$(id -u "$VERIFY_USER")"
owners=()
while read -r first last; do
  if [ "$first" = "$last" ]; then owners+=("$first"); else owners+=("$first-$last"); fi
done < <(account_ids "$uid")
[ "${#owners[@]}" -gt 1 ] || die "$VERIFY_USER has no subordinate ids"

# The resolvers the daemon asks, unless they are set: the host's own, from
# whichever of these files it has.
resolvers() {
  local file
  if [ -n "$VERIFY_HOST_RESOLVERS" ]; then
    tr ' ' '\n' <<<"$VERIFY_HOST_RESOLVERS"
    return
  fi
  for file in $RESOLV_FILES; do
    [ ! -r "$file" ] || awk '$1 == "nameserver" && $2 ~ /^[0-9.]+$/ {print $2}' "$file"
  done | awk '!seen[$0]++'
}

# The networks the host is on, each neighbour of its included: every route
# with no gateway. A route that is no plain one says its type first; a "throw"
# and the like name nothing one can reach. One wider than a /8 is no network of neighbours but a
# tunnel that takes everything, and rejecting it would reject the internet.
near() { # <4 or 6>
  ip -o "-$1" route show table main | awk '
    $1 ~ /^(unicast|local|broadcast|anycast)$/ { sub(/^[a-z]+ /, "") }
    $1 !~ /^[0-9]/ && $1 !~ /:/ || / via / { next }
    { split($1, net, "/"); if (net[2] == "" || net[2] >= 8) print $1 }' | sort -u
}

# What the rules name of the host. Taking them out needs none of it.
look() {
  own4="$(ip -o -4 addr show | awk '{sub("/.*", "", $4); print $4}')"
  own6="$(ip -o -6 addr show scope global | awk '{sub("/.*", "", $4); print $4}')"
  near4="$(near 4)" || die "could not list the networks the host is on"
  near6="$(near 6)" || [ -z "$own6" ] || die "could not list the IPv6 networks the host is on"
}

rules() { # <4 or 6>
  local address proto
  [ "$1$own6" = 6 ] || echo "-A $CHAIN -m conntrack --ctdir REPLY -j REJECT"
  if [ "$1" = 4 ]; then
    for address in $(resolvers); do
      for proto in udp tcp; do echo "-A $CHAIN -d $address/32 -p $proto -m $proto --dport 53 -j RETURN"; done
    done
    for address in "${NETS4[@]}" $near4 $own4; do echo "-A $CHAIN -d $address -j REJECT"; done
  elif [ -z "$own6" ]; then
    echo "-A $CHAIN -j REJECT"
    return
  else
    for address in "${NETS6[@]}" $near6 $own6; do echo "-A $CHAIN -d $address -j REJECT"; done
  fi
  for address in $VERIFY_BLOCKED_ADDRESSES; do
    case "$1$address" in 4*:*) ;; 4* | 6*:*) echo "-A $CHAIN -d $address -j REJECT" ;; esac
  done
}

tables() { if [ "$1" = 4 ]; then echo iptables; else echo ip6tables; fi; }

restore() { # <4 or 6>
  { echo "*filter" && echo ":$CHAIN - [0:0]" && rules "$1" && echo "COMMIT"; } | "$(tables "$1")-restore" -w --noflush
}

# The rules that send the account's packets to the chain, one per owner. The
# tag tells a new set from the one it takes the place of, so that each is
# removed by what it says, never by a number that may have moved.
wanted() { # <a or b>
  local owner
  for owner in "${owners[@]}"; do echo "OUTPUT -m owner --uid-owner $owner -m comment --comment $TAG-$1 -j $CHAIN"; done
}

in_place() { # <iptables or ip6tables> <a or b>: they are first, and there are no others
  local all
  all="$("$1" -S OUTPUT | grep '^-A' || true)"
  [ "$(head -n "${#owners[@]}" <<<"$all")" = "$(wanted "$2" | sed 's/^/-A /')" ] &&
    [ "$(grep -c -- "-j $CHAIN\$" <<<"$all")" = "${#owners[@]}" ]
}

drop_jumps() { # <iptables or ip6tables> [a or b]
  local rule
  while read -r rule; do
    # shellcheck disable=SC2086 # a rule is its words
    "$1" -w -D $rule
  done < <("$1" -S OUTPUT | { grep -- "--comment $TAG-${2:-[ab]} -j $CHAIN\$" || true; } | sed 's/^-A //')
}

# How many of a set's rules are there.
held() { # <iptables or ip6tables> <a or b>
  "$1" -S OUTPUT | grep -cxFf <(wanted "$2" | sed 's/^/-A /') || true
}

# The new set takes the tag that is nowhere in the chain, so nothing is removed
# before it is in. Both are there only after a run that was cut off: then the
# one that holds less makes way, and of two alike the one further down.
jump() { # <iptables or ip6tables>
  local tag=a old=b rule all a b
  if in_place "$1" a || in_place "$1" b; then return; fi
  all="$("$1" -S OUTPUT)"
  if [[ "$all" == *"$TAG-a "* && "$all" == *"$TAG-b "* ]]; then
    a="$(held "$1" a)" b="$(held "$1" b)"
    if [ "$a" -gt "$b" ] || { [ "$a" = "$b" ] && [[ "${all%%"$TAG-b "*}" == *"$TAG-a "* ]]; }; then tag=b old=a; fi
    drop_jumps "$1" "$tag"
  elif [[ "$all" == *"$TAG-a "* ]]; then
    tag=b old=a
  fi
  while read -r rule; do
    # shellcheck disable=SC2086
    "$1" -w -I ${rule/OUTPUT/OUTPUT 1}
  done < <(wanted "$tag" | tac)
  drop_jumps "$1" "$old"
}

# As iptables prints a rule: a lone address with its length, and how REJECT
# rejects.
printed() { # <4 or 6>
  if [ "$1" = 4 ]; then
    sed -E 's|-d ([0-9.]+) |-d \1/32 |; s|-j REJECT$|-j REJECT --reject-with icmp-port-unreachable|'
  else
    sed -E 's|-d ([0-9a-f:.]+) |-d \1/128 |; s|-j REJECT$|-j REJECT --reject-with icmp6-port-unreachable|'
  fi
}

# What two sets of rules do not share, 20 of them at most, on one line.
differ() { # <the rules there should be> <those there are>
  {
    grep -vxFf <(echo "$2") <<<"$1" | sed 's/^-A [^ ]*/missing:/' || true
    grep -vxFf <(echo "$1") <<<"$2" | sed 's/^-A [^ ]*/too many:/' || true
  } | head -n 20 | paste -sd';'
}

check() {
  local family command want have wrong fails=0
  for family in 4 6; do
    command="$(tables "$family")"
    if ! in_place "$command" a && ! in_place "$command" b; then
      echo "the jumps to $CHAIN are not first in $command's OUTPUT"
      fails=1
    fi
    want="$(rules "$family" | printed "$family")"
    have="$("$command" -S "$CHAIN" 2>/dev/null | grep '^-A' || true)"
    if [ "$want" != "$have" ]; then
      wrong="$(differ "$want" "$have")"
      echo "$command's $CHAIN does not hold the rules it should for the host's addresses and networks as they are now, and embry0-verify-egress-again.timer puts that right within a minute (${wrong:-they are in another order})"
      fails=1
    fi
  done
  return "$fails"
}

case "${1:-}" in
  --check)
    look
    check
    ;;
  --remove)
    for family in 4 6; do
      command="$(tables "$family")"
      drop_jumps "$command"
      "$command" -w -F "$CHAIN" 2>/dev/null || true
      "$command" -w -X "$CHAIN" 2>/dev/null || true
    done
    ;;
  '')
    look
    [ -n "$(resolvers)" ] || say "note: no IPv4 resolver in $RESOLV_FILES, so the daemon can ask none: set VERIFY_HOST_RESOLVERS"
    for family in 4 6; do
      restore "$family"
      jump "$(tables "$family")"
    done
    ;;
  *) die "usage: $0 [--check|--remove]" ;;
esac
