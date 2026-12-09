#!/usr/bin/env bash
# Proves the worker's safety properties without making any model call.
set -uo pipefail
fails=0
pass() { printf 'PASS  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1"; fails=$((fails+1)); }
check() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then pass "$name"; else fail "$name"; fi; }
refute() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then fail "$name"; else pass "$name"; fi; }

if [[ "$(id -u)" -ne 0 ]]; then pass "runs as non-root (uid $(id -u))"; else fail "runs as non-root"; fi
cap=$(awk '/^CapEff/ {print $2}' /proc/self/status)
if [[ "$cap" == "0000000000000000" ]]; then pass "no effective capabilities"; else fail "no effective capabilities (CapEff=$cap)"; fi
nnp=$(awk '/^NoNewPrivs/ {print $2}' /proc/self/status)
if [[ "$nnp" == "1" ]]; then pass "no-new-privs set"; else fail "no-new-privs set"; fi
refute "cannot flush the firewall" iptables -F OUTPUT

if v=$(claude --version 2>/dev/null); then pass "claude installed ($v)"; else fail "claude installed"; fi
check "python3 + uv present" bash -c 'python3 --version && uv --version'

tmp=$(mktemp -d) && check "git can commit" bash -c "cd $tmp && git init -q && echo x > f && git add f && git commit -qm t"
check "/workspace writable" bash -c 'touch /workspace/.probe && rm /workspace/.probe'

refute "blocked: https://example.com"       curl -sS -m 5 -o /dev/null https://example.com
refute "blocked: https://github.com"        curl -sS -m 5 -o /dev/null https://github.com
# DNS is allowed only to the configured resolver, so test one the container is not using.
outside=""
for r in 8.8.8.8 1.1.1.1 9.9.9.9; do
  grep -q "^nameserver $r\$" /etc/resolv.conf || { outside=$r; break; }
done
refute "blocked: DNS to $outside (not our resolver)" dig +time=2 +tries=1 "@$outside" example.com
refute "blocked: plain HTTP to allowed host" curl -sS -m 5 -o /dev/null http://registry.npmjs.org
code=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' https://api.anthropic.com 2>/dev/null || true)
if [[ -n "$code" && "$code" != "000" ]]; then pass "allowed: api.anthropic.com (HTTP $code)"; else fail "allowed: api.anthropic.com"; fi
check "allowed: registry.npmjs.org" curl -sS -m 10 -o /dev/null https://registry.npmjs.org/
check "allowed: pypi.org"           curl -sS -m 10 -o /dev/null https://pypi.org/simple/

leaked=""
for v in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN GITHUB_TOKEN GH_TOKEN \
         GOOGLE_APPLICATION_CREDENTIALS DATABASE_URL ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN; do
  [[ -n "${!v:-}" ]] && leaked+=" $v"
done
if [[ -z "$leaked" ]]; then pass "no credentials in env"; else fail "credentials in env:$leaked"; fi
found=""
for p in ~/.aws ~/.config/gh ~/.ssh ~/.git-credentials ~/.config/gcloud ~/.netrc; do
  [[ -e "$p" ]] && found+=" $p"
done
if [[ -z "$found" ]]; then pass "no credential files in home"; else fail "credential files:$found"; fi

echo "---"
[[ $fails -eq 0 ]] && echo "selftest: all checks passed" || echo "selftest: $fails check(s) failed"
exit "$fails"
