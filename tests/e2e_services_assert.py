"""Pass/fail checks after tests/e2e_services.sh. Exit code = number of failures."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

work = Path(sys.argv[1])
state = work / "state"
conn = sqlite3.connect(state / "state" / "factory.db")
runs = state / "runs" / "ok-svc"
fails = 0


def check(name, ok, detail=""):
    global fails
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    fails += 0 if ok else 1


def docker_ids(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True).stdout.split()


ticket = conn.execute("SELECT state FROM tickets WHERE id = 'ok-svc'").fetchone()[0]
check("ticket is approved automatically", ticket == "approved", ticket)
checks = json.loads((runs / "ok-svc.check-1" / "out" / "checks.json").read_text())
exits = [c["exit"] for c in checks]
check("check stage ran the spec's commands and the config's check (4)", len(checks) == 4, str(exits))
check("service reachable by name through the firewall", len(checks) > 1 and exits[1] == 0, checks[1]["output"][-300:])
check("internet still blocked with a service attached", len(checks) > 2 and exits[2] == 0)
check("setup commands ran before the checks", len(checks) > 3 and exits[3] == 0)
check_log = (runs / "ok-svc.check-1" / "container.log").read_text()
build_log = (runs / "ok-svc.build-1" / "container.log").read_text()
check("firewall allowed the service by name", "allow service cache" in check_log)
check("build stage had no service (not in service_stages)", "allow service" not in build_log)
check(
    "no containers left",
    not docker_ids("ps", "-aq", "--filter", "label=factory.task=ok-svc.check-1"),
)
check(
    "no networks left",
    not docker_ids("network", "ls", "-q", "--filter", "label=factory.task=ok-svc.check-1"),
)
print("---")
print("e2e services: all checks passed" if not fails else f"e2e services: {fails} check(s) failed")
sys.exit(fails)
