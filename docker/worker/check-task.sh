#!/usr/bin/env bash
# Runs the spec's Done-when commands, one per line of /task/checks.txt, from the
# repository root. Writes /out/checks.json. The driver uses this instead of
# trusting the agent's claim that tests pass. No model credential is involved.
set -uo pipefail
cd /workspace || { echo "[task] /workspace is missing" >&2; exit 2; }
/usr/local/bin/task-setup.sh || exit $?
results=/tmp/checks.json
echo '[]' > "$results"
while IFS= read -r cmd || [[ -n "$cmd" ]]; do
  [[ -z "${cmd//[[:space:]]/}" || "$cmd" == \#* ]] && continue
  start=$(date +%s.%N)
  output=$(timeout "${CHECK_TIMEOUT:-600}" bash -lc "$cmd" 2>&1); rc=$?
  secs=$(awk -v s="$start" -v e="$(date +%s.%N)" 'BEGIN {printf "%.2f", e - s}')
  jq --arg cmd "$cmd" --argjson rc "$rc" --arg out "$(printf '%s' "$output" | tail -c 4000)" \
     --argjson secs "$secs" '. + [{cmd: $cmd, exit: $rc, output: $out, seconds: $secs}]' \
     "$results" > "$results.new" && mv "$results.new" "$results"
done < /task/checks.txt
OUT=/out
cp "$results" /out/checks.json
echo 0 > /out/exit_code
# Peak memory of this container, read by the driver for the run log.
cat /sys/fs/cgroup/memory.peak > "$OUT/memory_peak" 2>/dev/null || true
