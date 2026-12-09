"""Pass/fail checks on the state an e2e run leaves behind. Exit code = number of failures."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

work = Path(sys.argv[1])
conn = sqlite3.connect(work / "state" / "state" / "factory.db")
conn.row_factory = sqlite3.Row
fails = 0


def check(name, ok, detail=""):
    global fails
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    fails += 0 if ok else 1


def tasks(ticket):
    return conn.execute("SELECT * FROM tasks WHERE ticket_id = ? ORDER BY created_at, rowid", (ticket,)).fetchall()


states = {r["id"]: r["state"] for r in conn.execute("SELECT id, state FROM tickets")}
expected = {
    "ok-1": "approved",
    "verifyfail-1": "approved",
    "fail-1": "rejected",
    "oom-1": "approved",
    "claims-1": "approved",
    "oomheavy-1": "needs_human",
    "oomsurvive-1": "approved",
}
check("every ticket ends in the expected state", states == expected, f"got {states}")

attempts = {t: max([x["attempt"] for x in tasks(t) if x["stage"] == "build"], default=0) for t in expected}
check(
    "build attempts: OOM never counts, failures do",
    attempts
    == {"ok-1": 1, "verifyfail-1": 2, "fail-1": 2, "oom-1": 1, "claims-1": 1, "oomheavy-1": 1, "oomsurvive-1": 1},
    f"got {attempts}",
)

oh = tasks("oomheavy-1")
check(
    "OOM on heavy stops at a human: exactly one standard then one heavy attempt",
    [(x["profile"], x["failure_kind"]) for x in oh] == [("standard", "infra:oom"), ("heavy", "infra:oom")],
    str([(x["id"], x["profile"], x["failure_kind"]) for x in oh]),
)
note = conn.execute("SELECT note FROM tickets WHERE id = 'oomheavy-1'").fetchone()["note"] or ""
check("its note says why", "largest profile" in note, note)

os_build = [x for x in tasks("oomsurvive-1") if x["stage"] == "build"]
check(
    "a finished task that survived an OOM kill is kept, not re-run",
    len(os_build) == 1
    and os_build[0]["state"] == "passed"
    and "oom_survived" in json.loads(os_build[0]["notes"] or "[]"),
    str([dict(x) for x in os_build]),
)
check(
    "its peak memory reached the standard limit",
    os_build
    and os_build[0]["peak_mem_bytes"]
    and os_build[0]["peak_mem_bytes"] >= 0.9 * os_build[0]["mem_limit_bytes"],
)

finished = conn.execute("SELECT id, peak_mem_bytes FROM tasks WHERE ended_at IS NOT NULL").fetchall()
missing = [r["id"] for r in finished if r["peak_mem_bytes"] is None]
check(f"peak memory recorded for all {len(finished)} finished tasks", not missing, f"missing: {missing}")

# Memory invariant: at every launch, the limits of everything running fit in the budget.
budget_line = conn.execute("SELECT msg FROM events WHERE msg LIKE 'driver up:%' LIMIT 1").fetchone()["msg"]
budget_gib = float(budget_line.split("memory budget ")[1].split(" GiB")[0])
spans = conn.execute(
    "SELECT id, started_at, ended_at, mem_limit_bytes FROM tasks "
    "WHERE started_at IS NOT NULL AND ended_at IS NOT NULL AND mem_limit_bytes IS NOT NULL"
).fetchall()
worst = 0
for s in spans:
    load = sum(o["mem_limit_bytes"] for o in spans if o["started_at"] <= s["started_at"] < o["ended_at"])
    worst = max(worst, load)
check(
    f"reserved memory never exceeded the budget (peak {worst / 1024**3:.2f} of {budget_gib:.2f} GiB)",
    worst <= budget_gib * 1024**3 * 1.001,
)
waits = conn.execute("SELECT COUNT(*) FROM events WHERE msg LIKE 'waiting for memory%'").fetchone()[0]
print(f"info  tasks waited for memory {waits} time(s)")

clones = sorted(str(p.relative_to(work)) for p in (work / "state" / "runs").glob("*/*/repo"))
check("no clones left: passed, infra-failed and terminal tickets all cleaned", not clones, f"left: {clones}")
check(
    "logs and outputs kept after cleanup",
    (work / "state" / "runs" / "ok-1" / "ok-1.verify-1" / "out" / "verdict.json").exists()
    and (work / "state" / "runs" / "ok-1" / "ok-1.verify-1" / "container.log").exists(),
)

ok_report = (work / "state" / "runs" / "ok-1" / "report.md").read_text()
check("report has a peak memory column", "| Peak memory |" in ok_report)
os_report = (work / "state" / "runs" / "oomsurvive-1" / "report.md").read_text()
check("report flags the surviving OOM kill", "killed for memory, but the task finished" in os_report)

leftover = subprocess.run(
    ["docker", "ps", "-aq", "--filter", "label=factory=1"], capture_output=True, text=True
).stdout.split()
check("no containers left behind", not leftover, f"{len(leftover)} left")
repo = work / "repo"
main_sha = subprocess.run(["git", "rev-parse", "main"], cwd=repo, capture_output=True, text=True).stdout.strip()
base = conn.execute("SELECT DISTINCT base_sha FROM tickets").fetchall()
dirty = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout.strip()
check("your repo: main untouched, working tree clean", len(base) == 1 and base[0][0] == main_sha and not dirty)

print("---")
print("e2e: all checks passed" if not fails else f"e2e: {fails} check(s) failed")
sys.exit(fails)
