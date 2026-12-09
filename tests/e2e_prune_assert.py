"""Pass/fail checks after tests/e2e_prune.sh. Exit code = number of failures."""

import sqlite3
import subprocess
import sys
from pathlib import Path

work = Path(sys.argv[1])
conn = sqlite3.connect(work / "state" / "state" / "factory.db")
conn.row_factory = sqlite3.Row
runs = work / "state" / "runs"
fails = 0


def check(name, ok, detail=""):
    global fails
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    fails += 0 if ok else 1


def branch(name):
    cmd = ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{name}"]
    return subprocess.run(cmd, cwd=work / "repo").returncode == 0


t = {r["id"]: r for r in conn.execute("SELECT * FROM tickets")}
check("squash-merged ticket is marked merged", t["ok-1"]["state"] == "merged", t["ok-1"]["state"])
check("its local branch is deleted", not branch("factory/ok-1"))
kept = sorted(p.name for p in (runs / "ok-1").iterdir())
check("its run folder keeps only the brief, spec and report", kept == ["brief.md", "report.md", "spec.md"], str(kept))
check("its report says it was pruned", "Pruned on" in (runs / "ok-1" / "report.md").read_text())

left = sorted(p.name for p in (runs / "fail-1").iterdir())
check("rejected ticket's run folder is pruned too", left == ["report.md", "spec.md"], str(left))
check("rejected ticket's branch is kept without --rejected-branches", branch("factory/fail-1"))

waiting = [i for i, r in t.items() if r["state"] == "approved"]
untouched = all(r["pruned_at"] is None and any((runs / i).glob(f"{i}.verify-*")) for i, r in t.items() if i in waiting)
check(f"approved tickets not yet merged are untouched ({len(waiting)})", waiting and untouched)
oh = t["oomheavy-1"]
check("needs_human ticket is untouched", oh["pruned_at"] is None and any((runs / "oomheavy-1").glob("*.build-*")))
unmerged_branches = [i for i in waiting if not branch(f"factory/{i}")]
check("branches of unmerged tickets are kept", not unmerged_branches, str(unmerged_branches))

names = subprocess.run(
    ["docker", "ps", "-a", "--filter", "label=factory=1", "--format", "{{.Names}}"], capture_output=True, text=True
).stdout.split()
check("stray container from this state root removed", "factory-stray-mine" not in names, str(names))
check("container from another state root left alone", "factory-stray-other" in names, str(names))

dirty = subprocess.run(["git", "status", "--porcelain"], cwd=work / "repo", capture_output=True, text=True).stdout
check("your working tree is still clean", not dirty.strip(), dirty)

print("---")
print("e2e prune: all checks passed" if not fails else f"e2e prune: {fails} check(s) failed")
sys.exit(fails)
