#!/usr/bin/env bash
# Runs one task headless. Contract with the driver:
#   /workspace        task's own clone (rw)
#   /task/prompt.md   the task prompt (ro); /task/meta.json stage, attempt, profile
#   /out              result.json, stderr.log, exit_code, plus stage outputs (rw)
# Env: ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN (one is required for the claude agent),
#      TASK_MODEL, TASK_MAX_TURNS.
#      FACTORY_AGENT=script runs /task/agent.sh instead (deterministic test agent).
set -uo pipefail
PROMPT_FILE="${TASK_PROMPT_FILE:-/task/prompt.md}"
OUT="${TASK_OUT_DIR:-/out}"

[[ -r "$PROMPT_FILE" ]] || { echo "[run] no prompt at $PROMPT_FILE" >&2; exit 2; }
[[ -w "$OUT" ]] || { echo "[run] $OUT is not writable" >&2; exit 2; }
cd /workspace || { echo "[task] /workspace is missing" >&2; exit 2; }
/usr/local/bin/task-setup.sh || exit $?

if [[ "${FACTORY_AGENT:-claude}" == "script" ]]; then
  [[ -x /task/agent.sh ]] || { echo "[run] FACTORY_AGENT=script but /task/agent.sh is missing" >&2; exit 2; }
  /task/agent.sh > "$OUT/result.json" 2> "$OUT/stderr.log"
  rc=$?
else
  [[ -n "${ANTHROPIC_API_KEY:-}${CLAUDE_CODE_OAUTH_TOKEN:-}" ]] \
    || { echo "[run] no Claude credential: ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN" >&2; exit 2; }
  args=(-p --output-format json --dangerously-skip-permissions
        --max-turns "${TASK_MAX_TURNS:-60}")
  [[ -n "${TASK_MODEL:-}" ]] && args+=(--model "$TASK_MODEL")
  # MCP servers the driver chose for this stage (bearer tokens arrive as env vars, never in the file).
  [[ -r /task/mcp.json ]] && args+=(--mcp-config /task/mcp.json)
  claude "${args[@]}" < "$PROMPT_FILE" > "$OUT/result.json" 2> "$OUT/stderr.log"
  rc=$?
fi
# Peak memory of this container, read by the driver for the run log.
cat /sys/fs/cgroup/memory.peak > "$OUT/memory_peak" 2>/dev/null || true
echo "$rc" > "$OUT/exit_code"
exit "$rc"
