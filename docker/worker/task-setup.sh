#!/usr/bin/env bash
# Per-repo preparation before a task, from /task/setup.sh (written by the driver from the
# repo's config): link the dependencies baked into the repo image, wait for services.
# Runs as the worker. Output goes to the container log. A failure here exits non-zero
# without writing /out/exit_code, so the driver records an infrastructure failure, not
# an agent failure.
set -uo pipefail
[[ -f /task/setup.sh ]] || exit 0
cd /workspace || exit 2
echo "[setup] running /task/setup.sh" >&2
if ! bash -e /task/setup.sh >&2; then
  echo "[setup] FAILED: the task did not run" >&2
  exit 3
fi
echo "[setup] done" >&2
