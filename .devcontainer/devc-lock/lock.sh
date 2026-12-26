#!/bin/bash
# Egress lock for the devcontainer. Installed root-owned as
# /usr/local/sbin/devc-lock and run by the container entrypoint on every start.
# If it fails, the container stops (see `docker logs`).
#
# The only way out is the Squid proxy on 127.0.0.1:3128, which filters by host
# name (/etc/squid/squid.conf, /etc/squid/allowed-domains.acl). iptables lets
# only the proxy's own user resolve names and open port 443. Rules match on that
# user, not on resolved addresses, because the allowed services change
# addresses often.
#
# Safe to run again in a running container.
set -euo pipefail

# Never look commands up through the container's PATH; see install.sh.
PATH=/usr/sbin:/usr/bin:/sbin:/bin

allowlist=/etc/squid/allowed-domains.acl
proxy_port=3128
proxy_uid=$(id -u proxy)

fail() {
  echo "devc-lock: ERROR: $*" >&2
  exit 1
}

proxy_listening() {
  (exec 3<>"/dev/tcp/127.0.0.1/$proxy_port") 2>/dev/null
}

# --- Firewall ---------------------------------------------------------------
# Each iptables-restore swaps the whole filter table in one step, so there is no
# moment with the rules half loaded. Only `filter` is named, which leaves
# Docker's own DNS rules in `nat` alone.

# DNS comes before the loopback accept, because Docker's resolver on
# user-defined networks is itself on loopback.
dns_rules="\
-A OUTPUT -p udp --dport 53 -m owner ! --uid-owner $proxy_uid -j REJECT
-A OUTPUT -p tcp --dport 53 -m owner ! --uid-owner $proxy_uid -j REJECT"

common_rules="\
-A OUTPUT -o lo -j ACCEPT
-A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
-A OUTPUT -p udp --dport 53 -m owner --uid-owner $proxy_uid -j ACCEPT
-A OUTPUT -p tcp --dport 53 -m owner --uid-owner $proxy_uid -j ACCEPT"

# Docker rewrites the port of queries to 127.0.0.11, so that address is matched
# as a whole. The private ranges keep the proxy away from the host, the LAN and
# cloud metadata; the resolver was already accepted above. Same list as
# `private_dst` in squid.conf.
iptables-restore <<EOF || fail "could not load the IPv4 rules"
*filter
:INPUT ACCEPT [0:0]
:FORWARD DROP [0:0]
:OUTPUT DROP [0:0]
$dns_rules
-A OUTPUT -d 127.0.0.11 -m owner ! --uid-owner $proxy_uid -j REJECT
$common_rules
-A OUTPUT -d 0.0.0.0/8 -j REJECT
-A OUTPUT -d 10.0.0.0/8 -j REJECT
-A OUTPUT -d 100.64.0.0/10 -j REJECT
-A OUTPUT -d 169.254.0.0/16 -j REJECT
-A OUTPUT -d 172.16.0.0/12 -j REJECT
-A OUTPUT -d 192.168.0.0/16 -j REJECT
-A OUTPUT -d 198.18.0.0/15 -j REJECT
-A OUTPUT -d 224.0.0.0/3 -j REJECT
-A OUTPUT -p tcp --dport 443 -m owner --uid-owner $proxy_uid -j ACCEPT
-A OUTPUT -j REJECT
COMMIT
EOF

# IPv6 carries DNS (a resolver may be IPv6) and replies on published ports, both
# of which need neighbour discovery. The proxy itself connects over IPv4 only.
if [[ -e /proc/net/if_inet6 ]]; then
  ip6tables-restore <<EOF || fail "IPv6 is present but its rules could not be loaded"
*filter
:INPUT ACCEPT [0:0]
:FORWARD DROP [0:0]
:OUTPUT DROP [0:0]
$dns_rules
$common_rules
-A OUTPUT -p ipv6-icmp --icmpv6-type neighbour-solicitation -j ACCEPT
-A OUTPUT -p ipv6-icmp --icmpv6-type neighbour-advertisement -j ACCEPT
-A OUTPUT -j REJECT
COMMIT
EOF
fi

# --- Allowlist --------------------------------------------------------------
# Squid ignores a missing list and entries it cannot match, so check here. Every
# entry needs at least two labels, which also rules out allowing a whole
# top-level domain.
[[ -r $allowlist ]] || fail "$allowlist is missing"
label='[A-Za-z0-9_-]+'
if bad=$(grep -nvE "^\\.?$label(\\.$label)+[[:space:]]*(#.*)?\$|^[[:space:]]*(#.*)?\$" "$allowlist"); then
  fail "not a host name in $allowlist: $bad"
fi

# --- Proxy ------------------------------------------------------------------
if proxy_listening; then
  squid -k reconfigure || fail "the running proxy rejected its configuration"
else
  # The PID file of a stopped container is stale, and Squid would trust it.
  rm -f /run/squid.pid
  squid || fail "squid did not start"
fi

for _ in {1..50}; do
  if proxy_listening && squid -k check 2>/dev/null; then
    echo "devc-lock: egress locked; proxy listening on 127.0.0.1:$proxy_port"
    exit 0
  fi
  sleep 0.2
done
tail -n 20 /var/log/squid/cache.log >&2 || true
fail "squid is not listening on 127.0.0.1:$proxy_port"
