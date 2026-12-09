#!/usr/bin/env bash
# A repo config with a service: the check stage must reach its Redis by name through the
# firewall, run the config's setup and extra checks, still be blocked from the internet,
# and leave no container or network behind. Fake agent, no model calls.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK=${1:?usage: e2e_services.sh WORKDIR}
rm -rf "$WORK" && mkdir -p "$WORK"
export FACTORY_STATE="$WORK/state" FACTORY_REPOS_DIR="$ROOT/tests/fixtures/repos"
F="$ROOT/bin/factory"
"$ROOT/tests/make_fixture_repo.sh" "$WORK/repo"

$F submit ok-svc --repo "$WORK/repo" --repo-config fixture --title "Service reachable, internet not" \
  --spec "$ROOT/tests/fixtures/spec-services.md" --agent fake
$F run

python3 "$ROOT/tests/e2e_services_assert.py" "$WORK"
