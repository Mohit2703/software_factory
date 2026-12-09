from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config, db, report, repos
from . import spec as specmod
from .driver import Driver
from .executor import ExecutorError
from .gitops import GitError
from .prune import prune
from .resources import fmt_mem


def _status(conn, drv: Driver) -> str:
    cfg = config.load()
    tickets = conn.execute("SELECT * FROM tickets ORDER BY created_at").fetchall()
    if not tickets:
        return "No tickets. Submit one with `factory submit`."
    rows = [("TICKET", "STATE", "LATEST TASK", "ATTEMPT", "COST")]
    for t in tickets:
        tasks = conn.execute(
            "SELECT * FROM tasks WHERE ticket_id = ? ORDER BY created_at, rowid", (t["id"],)
        ).fetchall()
        last = tasks[-1] if tasks else None
        latest = f"{last['id']} ({last['state']})" if last else "—"
        attempt = max((x["attempt"] for x in tasks if x["stage"] == "build"), default=0)
        cost = sum(x["cost_usd"] or 0 for x in tasks)
        rows.append((t["id"], t["state"], latest, f"{attempt}/{cfg['max_build_attempts']}", report.fmt_cost(cost)))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=False)).rstrip() for r in rows]
    running_rows = conn.execute("SELECT * FROM tasks WHERE state = 'running'").fetchall()
    running = len(running_rows)
    ready = conn.execute("SELECT COUNT(*) FROM tasks WHERE state = 'ready'").fetchone()[0]
    gates = [t["id"] for t in tickets if t["state"] in ("gate1", "gate2")]
    stuck = [t["id"] for t in tickets if t["state"] == "needs_human"]
    lines.append("")
    lines.append(
        f"slots {running}/{cfg['max_concurrent']} busy · queued {ready} · "
        f"waiting on you: {', '.join(gates) or 'none'} · needs a human: {', '.join(stuck) or 'none'}"
    )
    try:
        used = sum(drv.reserve(r) for r in running_rows)  # worker limit + its services, as the scheduler counts
        lines.append(f"memory reserved {fmt_mem(used)} of {fmt_mem(drv.budget)} budget")
    except ExecutorError as e:
        lines.append(f"memory: {e}")
    return "\n".join(lines)


def _logs(conn, task_id: str) -> str:
    t = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if t is None:
        raise ValueError(f"no task {task_id}")
    run_dir = Path(t["run_dir"])
    parts = [f"task {t['id']}: {report.outcome(t)}", f"run dir: {run_dir}"]
    for name in ("container.log", "out/stderr.log"):
        p = run_dir / name
        if p.exists():
            parts += ["", f"--- {name} (last 40 lines) ---", *p.read_text(errors="replace").splitlines()[-40:]]
    checks = run_dir / "out" / "checks.json"
    if checks.exists():
        parts += ["", "--- checks ---"]
        for c in json.loads(checks.read_text()):
            parts += [f"$ {c['cmd']}  → exit {c['exit']}", c["output"].rstrip()]
    return "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="factory", description="Personal software factory driver.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("submit", help="queue a ticket")
    s.add_argument("ticket")
    s.add_argument("--repo", required=True, help="path to the git repository")
    s.add_argument("--title", help="required unless the ticket id is a Linear issue (ENG-1234): taken from Linear")
    s.add_argument("--base", help="ref the work starts from (default: the repo config's base, else HEAD)")
    s.add_argument(
        "--repo-config", help="config/repos/<name>.json to use (default: matched by origin URL; 'none' for none)"
    )
    s.add_argument("--branch", help="branch to create (default: the Linear issue branch name, else factory/<ticket>)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--spec", help="an approved spec: skips the spec stage")
    g.add_argument("--brief", help="a brief: the spec stage writes the spec, then it builds")
    s.add_argument(
        "--agent",
        choices=["claude", "fake"],
        default="claude",
        help="fake = scripted stand-in for testing the driver; no model calls",
    )

    r = sub.add_parser("run", help="run the scheduler until idle")
    r.add_argument("--watch", action="store_true", help="keep running until the queue is empty")
    sub.add_parser("status", help="what is running, queued and waiting on you")
    a = sub.add_parser(
        "approve",
        help="approve a ticket stranded at an old gate (gates are off now)",
    )
    a.add_argument("ticket")
    pb = sub.add_parser("publish", help="push an approved ticket's branch, open its PR and queue it")
    pb.add_argument("ticket")
    rv = sub.add_parser("revise", help="send a ticket that is stuck back with your feedback")
    rv.add_argument("ticket")
    rv.add_argument("--feedback", required=True)
    j = sub.add_parser("reject", help="stop a ticket")
    j.add_argument("ticket")
    j.add_argument("--reason", required=True)
    lg = sub.add_parser("logs", help="logs for one task")
    lg.add_argument("task")
    rp = sub.add_parser("report", help="completion report for a ticket, or a digest of all")
    rp.add_argument("ticket", nargs="?")
    im = sub.add_parser("image", help="build a repo's worker image (dependencies from its lockfiles)")
    im.add_argument("action", choices=["build", "tag"])
    im.add_argument("name", help="repo config name (config/repos/<name>.json)")
    im.add_argument("--repo", required=True, help="path to a clone of the repository")
    im.add_argument("--ref", help="lockfiles from this ref (default: the config's base)")
    w = sub.add_parser("web", help="a web page: memory, executors, tasks, and hand tickets to the driver")
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--host", default="127.0.0.1", help="keep it on localhost: the page can start work")
    pr = sub.add_parser("prune", help="after merging: mark merged tickets, delete their branches and old run folders")
    pr.add_argument("--keep-days", type=float, default=7, help="days to keep run folders after merge or reject (7)")
    pr.add_argument("--dry-run", action="store_true", help="say what would be removed, change nothing")
    pr.add_argument("--no-fetch", action="store_true", help="don't fetch origin first; use local refs")
    pr.add_argument("--into", help="ref to check merges against (default origin/HEAD, else the ticket's base)")
    pr.add_argument("--rejected-branches", action="store_true", help="also delete branches of rejected tickets")

    args = p.parse_args(argv)
    conn = db.connect()
    drv = Driver(conn, config.load())
    try:
        if args.cmd == "submit":
            drv.submit(
                args.ticket,
                args.repo,
                args.title,
                args.base,
                args.branch,
                args.spec,
                args.brief,
                args.agent,
                args.repo_config,
            )
        elif args.cmd == "run":
            return drv.run(watch=args.watch)
        elif args.cmd == "status":
            print(_status(conn, drv))
        elif args.cmd == "approve":
            print(drv.approve(args.ticket))
        elif args.cmd == "publish":
            print(drv.publish_ticket(args.ticket))
        elif args.cmd == "revise":
            print(drv.revise(args.ticket, args.feedback))
        elif args.cmd == "reject":
            drv.reject(args.ticket, args.reason)
        elif args.cmd == "logs":
            print(_logs(conn, args.task))
        elif args.cmd == "report":
            t = drv.ticket(args.ticket) if args.ticket else None
            if t is not None and t["pruned_at"]:  # its outputs are gone; the saved report is the record
                print((config.RUNS / args.ticket / "report.md").read_text())
            elif args.ticket:
                path = report.write(conn, args.ticket)
                print(path.read_text())
                print(f"(saved to {path})", file=sys.stderr)
            else:
                print(report.digest(conn))
        elif args.cmd == "image":
            rc = repos.load(args.name)
            repo = Path(args.repo).resolve()
            ref = args.ref or rc.base or "HEAD"
            if args.action == "tag":
                tag = repos.image_tag(rc, repo, repos.gitops.resolve(repo, ref), drv.cfg["image"])
                print(f"{tag} ({'built' if tag and repos.image_exists(tag) else 'not built'})")
            else:
                print(f"built {repos.build_image(rc, repo, ref, drv.cfg['image'])}")
        elif args.cmd == "web":
            from .web import serve  # only this command needs it

            return serve(args.host, args.port)
        elif args.cmd == "prune":
            return prune(drv, args.keep_days, args.dry_run, not args.no_fetch, args.into, args.rejected_branches)
    except (ValueError, KeyError, GitError, specmod.SpecError, FileNotFoundError, ExecutorError) as e:
        print(f"factory: {e}", file=sys.stderr)
        return 1
    return 0
