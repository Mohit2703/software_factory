#!/usr/bin/env bash
# After tests/e2e.sh: merge ok-1 the way GitHub does (squash, then delete the remote branch),
# leave a stray container behind, and check that `factory prune` cleans up exactly what it should.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK=${1:?usage: e2e_prune.sh WORKDIR (the one e2e.sh used)}
export FACTORY_STATE="$WORK/state"
F="$ROOT/bin/factory"
STATE_ROOT="$(cd "$FACTORY_STATE" && pwd -P)"
IMAGE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["image"])' "$ROOT/config/executors.json")"
G=(git -c user.name=reviewer -c user.email=reviewer@localhost)

echo "===== dry run: changes nothing ====="
$F prune --dry-run --keep-days 0

echo; echo "===== push to an origin, squash-merge ok-1 there, delete its remote branch ====="
git init -q --bare -b main "$WORK/origin.git"
git -C "$WORK/repo" remote add origin "$WORK/origin.git"
git -C "$WORK/repo" push -q origin main factory/ok-1
git clone -q "$WORK/origin.git" "$WORK/reviewer"
"${G[@]}" -C "$WORK/reviewer" merge -q --squash origin/factory/ok-1
"${G[@]}" -C "$WORK/reviewer" commit -qm "Add mul (#1)"
git -C "$WORK/reviewer" push -q origin main
git -C "$WORK/reviewer" push -q origin --delete factory/ok-1

echo; echo "===== two stray containers: one from this state root, one from another ====="
docker create -q --label factory=1 --label "factory.state=$STATE_ROOT" --name factory-stray-mine "$IMAGE" >/dev/null
docker create -q --label factory=1 --label "factory.state=/somewhere/else" --name factory-stray-other "$IMAGE" >/dev/null

echo; echo "===== prune ====="
$F prune --keep-days 0
echo; echo "===== prune again: nothing left to do ====="
$F prune --keep-days 0
echo; echo "===== report for a pruned ticket ====="
$F report ok-1 | tail -3

echo; echo "===== assertions ====="
set +e
python3 "$ROOT/tests/e2e_prune_assert.py" "$WORK" "$STATE_ROOT"
rc=$?
docker rm -f factory-stray-other >/dev/null 2>&1
exit $rc
