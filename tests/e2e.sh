#!/usr/bin/env bash
# End to end with the fake agent: 7 tickets, 2 slots, every failure path. No model calls.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK=${1:?usage: e2e.sh WORKDIR}
rm -rf "$WORK" && mkdir -p "$WORK"
export FACTORY_STATE="$WORK/state"
F="$ROOT/bin/factory"
SPEC="$ROOT/tests/fixtures/spec-mul.md"
"$ROOT/tests/make_fixture_repo.sh" "$WORK/repo"

$F submit ok-1         --repo "$WORK/repo" --title "Add mul (spec stage, no gates)" --brief "$ROOT/tests/fixtures/brief-mul.md" --agent fake
$F submit verifyfail-1 --repo "$WORK/repo" --title "Add mul (verify catches a bug tests miss)" --spec "$SPEC" --agent fake
$F submit fail-1       --repo "$WORK/repo" --title "Add mul (always wrong)" --spec "$SPEC" --agent fake
$F submit oom-1        --repo "$WORK/repo" --title "Add mul (out of memory on standard)" --spec "$SPEC" --agent fake
$F submit claims-1     --repo "$WORK/repo" --title "Add mul (overclaiming report)" --spec "$SPEC" --agent fake
$F submit oomheavy-1   --repo "$WORK/repo" --title "Add mul (out of memory even on heavy)" --spec "$SPEC" --agent fake
$F submit oomsurvive-1 --repo "$WORK/repo" --title "Add mul (a child process OOMs, agent finishes)" --spec "$SPEC" --agent fake

echo; echo "===== run 1 ====="; $F run
echo; echo "===== status after run 1 ====="; $F status
echo; echo "===== run 2 (ok-1 went from spec to build on its own) ====="; $F run
echo; echo "===== final status ====="; $F status
echo; echo "===== reject fail-1 (frees its clone; the others approved themselves) ====="
$F reject fail-1 --reason "e2e: confirming cleanup"
echo; echo "===== digest ====="; $F report
echo; echo "===== assertions ====="
python3 "$ROOT/tests/e2e_assert.py" "$WORK"
