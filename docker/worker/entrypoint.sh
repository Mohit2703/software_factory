#!/usr/bin/env bash
# Starts as root only to install the firewall, then drops to 'worker' with no
# capabilities and no-new-privs. Modes: run (default) | check | selftest | shell.
set -euo pipefail
mode="${1:-run}"; shift || true

[[ "$(id -u)" -eq 0 ]] || { echo "[entrypoint] must start as root to install the firewall" >&2; exit 1; }

if [[ "${FACTORY_NO_FIREWALL:-0}" == "1" ]]; then
  echo "[entrypoint] WARNING: firewall disabled (FACTORY_NO_FIREWALL=1)" >&2
else
  /usr/local/bin/init-firewall.sh
fi

# Files the worker writes in its run directory must stay writable by the driver on the host.
# On Linux the worker's uid (1000) differs from the host user's, and nothing maps ownership
# the way Docker Desktop does, so without this the driver cannot commit or clean up.
umask 0000

drop=(setpriv --reuid=worker --regid=worker --init-groups
      --inh-caps=-all --bounding-set=-all --no-new-privs
      env HOME=/home/worker USER=worker LOGNAME=worker)

case "$mode" in
  run)      exec "${drop[@]}" /usr/local/bin/run-task.sh "$@" ;;
  check)    exec "${drop[@]}" /usr/local/bin/check-task.sh "$@" ;;
  selftest) exec "${drop[@]}" /usr/local/bin/selftest.sh "$@" ;;
  shell)    exec "${drop[@]}" bash -l ;;
  *) echo "usage: run | check | selftest | shell" >&2; exit 2 ;;
esac
