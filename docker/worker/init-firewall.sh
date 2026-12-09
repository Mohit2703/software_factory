#!/usr/bin/env bash
# Default-deny egress for a factory worker. Runs as root, before privileges drop.
# Fails closed: any error here stops the container before the task starts.
set -euo pipefail

ALLOWLIST_FILE="${ALLOWLIST_FILE:-/etc/factory/allowlist.txt}"
log() { echo "[firewall] $*" >&2; }

mapfile -t domains < <(grep -Ev '^[[:space:]]*(#|$)' "$ALLOWLIST_FILE" | awk '{print $1}')
if [[ -n "${FACTORY_EXTRA_DOMAINS:-}" ]]; then
  for d in ${FACTORY_EXTRA_DOMAINS//,/ }; do domains+=("$d"); done
fi

# DNS is allowed only to the resolvers this container is configured with.
mapfile -t resolvers < <(awk '/^nameserver/ {print $2}' /etc/resolv.conf | grep -E '^[0-9.]+$' || true)
[[ ${#resolvers[@]} -gt 0 ]] || { log "no IPv4 resolver in /etc/resolv.conf"; exit 1; }

ipset destroy factory-allowed 2>/dev/null || true
ipset create factory-allowed hash:ip

for d in "${domains[@]}"; do
  ips=$(dig +short +time=3 +tries=2 A "$d" | grep -E '^[0-9]+(\.[0-9]+){3}$' || true)
  [[ -n "$ips" ]] || { log "could not resolve $d"; exit 1; }
  n=0
  while read -r ip; do ipset add -exist factory-allowed "$ip"; n=$((n+1)); done <<< "$ips"
  log "allow $d ($n addrs)"
done

# Filter table only: the nat table carries Docker's embedded-DNS rules.
iptables -F INPUT; iptables -F OUTPUT; iptables -F FORWARD
iptables -A INPUT  -i lo -j ACCEPT
iptables -A OUTPUT -o lo -j ACCEPT
iptables -A INPUT  -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for r in "${resolvers[@]}"; do
  iptables -A OUTPUT -p udp -d "$r" --dport 53 -j ACCEPT
  iptables -A OUTPUT -p tcp -d "$r" --dport 53 -j ACCEPT
done
iptables -A OUTPUT -p tcp --dport 443 -m set --match-set factory-allowed dst -j ACCEPT
# The task's own service containers (Postgres and so on), by name and port, on its private
# network. Resolved through Docker's embedded DNS, so only containers on that network match.
for hp in ${FACTORY_ALLOW_TCP:-}; do
  host=${hp%:*}; port=${hp##*:}
  [[ "$port" =~ ^[0-9]+$ && "$host" != "$hp" ]] || { log "bad FACTORY_ALLOW_TCP entry: $hp"; exit 1; }
  ip=$(getent ahostsv4 "$host" | awk 'NR==1 {print $1}')
  [[ -n "$ip" ]] || { log "service $host does not resolve"; exit 1; }
  iptables -A OUTPUT -p tcp -d "$ip" --dport "$port" -j ACCEPT
  log "allow service $host ($ip) on $port"
done
iptables -A OUTPUT -j REJECT --reject-with icmp-admin-prohibited
iptables -P INPUT DROP; iptables -P FORWARD DROP; iptables -P OUTPUT DROP

# IPv6: deny all, or refuse to start if it is live and cannot be filtered.
if ip6tables -L -n >/dev/null 2>&1; then
  ip6tables -F INPUT; ip6tables -F OUTPUT; ip6tables -F FORWARD
  ip6tables -A INPUT -i lo -j ACCEPT; ip6tables -A OUTPUT -o lo -j ACCEPT
  ip6tables -P INPUT DROP; ip6tables -P FORWARD DROP; ip6tables -P OUTPUT DROP
elif ip -6 addr show scope global 2>/dev/null | grep -q inet6; then
  log "IPv6 is live but ip6tables is unusable; refusing to start"; exit 1
fi

# Prove it before handing over.
if curl -sS -m 5 -o /dev/null https://example.com 2>/dev/null; then
  log "FAIL: example.com is reachable"; exit 1
fi
code=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' https://api.anthropic.com 2>/dev/null || true)
if [[ -z "$code" || "$code" == "000" ]]; then
  log "FAIL: api.anthropic.com is unreachable"; exit 1
fi
log "ready: default-deny egress, ${#domains[@]} domains allowed on 443"
