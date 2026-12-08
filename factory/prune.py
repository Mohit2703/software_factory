"""`factory prune`: clean up after tickets that are finished.

The driver never hears about a merge on GitHub, so this checks for it. A ticket approved at Gate 2
whose branch is now in the base branch (merged, squashed or rebased) becomes `merged` and loses its
local branch. Merged and rejected tickets, once older than --keep-days, lose their run folders
except the spec, brief and report. Leftover containers from this state root are removed.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from . import db, gitops, report
from .config import RUNS, STATE_ROOT
from .driver import Driver, _dir_size
from .executor import ExecutorError
from .resources import fmt_mem

KEEP = {"report.md", "spec.md", "brief.md"}
DAY = 86400


class Pruner:
    def __init__(
        self, drv: Driver, keep_days: float, dry_run: bool, fetch: bool, into: str | None, rejected_branches: bool
    ):
        self.drv, self.conn = drv, drv.conn
        self.keep_days, self.dry_run, self.fetch, self.into = keep_days, dry_run, fetch, into
        self.rejected_branches = rejected_branches
        self.freed = 0
        self.problems = 0

    def say(self, msg: str, ticket: str | None = None) -> None:
        if self.dry_run:
            print(f"(dry run) {ticket or 'factory':<24} {msg}", file=self.drv.out, flush=True)
        else:
            self.drv.log(msg, ticket=ticket)

    def warn(self, msg: str, ticket: str | None = None) -> None:
        self.problems += 1
        self.say("⚠ " + msg, ticket)

    # ----- 1. which approved tickets have been merged -----

    def targets(self, repo: Path, t: sqlite3.Row) -> list[str]:
        if self.into:
            return [self.into]
        if gitops.has_remote(repo):
            # The merge happens on the remote; the local base branch may not have it yet.
            head = gitops.remote_head(repo)
            if head:
                return [head]
            found = [r for r in ("origin/main", "origin/master") if gitops.ref_sha(repo, r)]
            if found:
                return found
        if t["base_ref"] != "HEAD" and gitops.ref_sha(repo, t["base_ref"]):
            return [t["base_ref"]]
        return [b for b in ("main", "master") if gitops.ref_sha(repo, b)]

    def detect_merges(self) -> None:
        approved = self.conn.execute("SELECT * FROM tickets WHERE state = 'approved' ORDER BY created_at").fetchall()
        fetched: set[str] = set()
        for t in approved:
            repo = Path(t["repo"])
            if not repo.exists():
                self.warn(f"repo {repo} is gone; skipping", t["id"])
                continue
            if self.fetch and t["repo"] not in fetched and gitops.has_remote(repo):
                fetched.add(t["repo"])
                try:
                    gitops.fetch(repo)
                except gitops.GitError as e:
                    self.warn(f"could not fetch origin, using local refs: {e}", t["id"])
            self.check_merged(repo, t)

    def check_merged(self, repo: Path, t: sqlite3.Row) -> None:
        tid, branch = t["id"], t["branch"]
        targets = self.targets(repo, t)
        if not targets:
            self.warn("no base branch to compare with; pass --into <ref>", tid)
            return
        local = gitops.ref_sha(repo, f"refs/heads/{branch}")
        sha = local or t["head_sha"]
        if not sha or not gitops.ref_sha(repo, sha):
            self.warn(f"neither branch {branch} nor commit {t['head_sha']} is in {repo}; skipping", tid)
            return
        remote = gitops.ref_sha(repo, f"refs/remotes/origin/{branch}")
        into = None
        for target in targets:
            # Direct: the local tip (or its squash) is in the base branch.
            # Via the pushed branch: review fixes were pushed on top, and that branch was merged.
            if gitops.merged_into(repo, sha, target) or (
                remote and gitops.is_ancestor(repo, sha, remote) and gitops.merged_into(repo, remote, target)
            ):
                into = target
                break
        if into is None:
            self.say(f"approved, not merged into {' or '.join(targets)} yet: kept", tid)
            return

        self.say(f"merged into {into}", tid)
        if not self.dry_run:
            self.drv.set_ticket(tid, state="merged", merged_at=db.now())
        if not local:
            return
        if branch in gitops.checked_out_branches(repo):
            self.warn(f"branch {branch} is checked out in a worktree; not deleting it", tid)
            return
        self.say(f"deleting local branch {branch} (it was at {local[:7]})", tid)
        if not self.dry_run:
            try:
                gitops.delete_branch(repo, branch, local)
            except gitops.GitError as e:
                self.warn(f"could not delete branch {branch}: {e}", tid)

    # ----- 2. run folders of finished tickets -----

    def prune_runs(self) -> None:
        now = time.time()
        rows = self.conn.execute(
            "SELECT * FROM tickets WHERE state IN ('merged', 'rejected') AND pruned_at IS NULL ORDER BY created_at"
        ).fetchall()
        for t in rows:
            tid = t["id"]
            finished = t["merged_at"] or t["updated_at"]
            age = (now - finished) / DAY
            if age < self.keep_days:
                self.say(f"{t['state']} {age:.1f} days ago; run folder kept until {self.keep_days:g} days", tid)
                continue
            if t["state"] == "rejected" and self.rejected_branches:
                self.drop_rejected_branch(t)
            self.prune_folder(t)

    def drop_rejected_branch(self, t: sqlite3.Row) -> None:
        repo, branch = Path(t["repo"]), t["branch"]
        sha = gitops.ref_sha(repo, f"refs/heads/{branch}") if repo.exists() else None
        if not sha:
            return
        if branch in gitops.checked_out_branches(repo):
            self.warn(f"branch {branch} is checked out in a worktree; not deleting it", t["id"])
            return
        self.say(
            f"deleting rejected branch {branch} (it was at {sha[:7]}; recover with git branch {branch} {sha})", t["id"]
        )
        if not self.dry_run:
            try:
                gitops.delete_branch(repo, branch, sha)
            except gitops.GitError as e:
                self.warn(f"could not delete branch {branch}: {e}", t["id"])

    def prune_folder(self, t: sqlite3.Row) -> None:
        tid = t["id"]
        tdir = RUNS / tid
        doomed = [p for p in tdir.iterdir() if p.name not in KEEP] if tdir.exists() else []
        size = sum(_dir_size(p) if p.is_dir() else p.stat().st_size for p in doomed)
        if self.dry_run:
            self.say(f"would delete {len(doomed)} items ({fmt_mem(size)}), keeping {', '.join(sorted(KEEP))}", tid)
            return
        rpt = tdir / "report.md"
        if not rpt.exists() and any(p.is_dir() for p in doomed):
            try:  # the report is the record that outlives the folder, so make sure there is one
                report.write(self.conn, tid)
            except (ValueError, OSError, KeyError) as e:
                self.warn(f"could not write a report before pruning, so nothing was deleted: {e}", tid)
                return
        for p in doomed:
            try:
                shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
            except OSError as e:
                self.warn(f"could not delete {p}: {e}", tid)
                return
        if rpt.exists():
            stamp = time.strftime("%Y-%m-%d")
            with open(rpt, "a") as f:
                f.write(
                    f"\n\n> Pruned on {stamp}: the task logs, outputs and evidence files linked above were deleted.\n"
                )
        self.freed += size
        self.drv.set_ticket(tid, pruned_at=db.now())
        self.say(f"run folder pruned: {fmt_mem(size)} freed; kept {', '.join(sorted(KEEP))}", tid)

    # ----- 3. containers nothing is waiting for -----

    def prune_containers(self) -> None:
        try:
            containers = self.drv.ex.containers()
            networks = self.drv.ex.networks()
        except ExecutorError as e:
            self.warn(f"skipped containers: {e}")
            return
        running = self.conn.execute("SELECT id, container FROM tasks WHERE state = 'running'").fetchall()
        live_names = {r["container"] for r in running}
        live_tasks = {r["id"] for r in running}  # a running task's services and network carry its id
        mine = str(STATE_ROOT)
        for c in containers:
            if c["name"] in live_names or c["task"] in live_tasks:
                continue
            if c["state"] == mine or (c["state"] is None and not c["running"]):
                self.say(f"removing leftover container {c['name']}{' (running)' if c['running'] else ''}")
                if not self.dry_run:
                    self.drv.ex.remove(c["name"])
        for n in networks:
            if n["state"] == mine and n["task"] not in live_tasks:
                self.say(f"removing leftover network {n['name']}")
                if not self.dry_run:
                    subprocess.run(["docker", "network", "rm", n["name"]], capture_output=True)

    def run(self) -> int:
        self.detect_merges()
        self.prune_runs()
        self.prune_containers()
        done = "dry run done: nothing changed" if self.dry_run else f"prune done: {fmt_mem(self.freed)} freed"
        self.say(done + (f"; {self.problems} warning(s) above" if self.problems else ""))
        return 1 if self.problems else 0


def prune(
    drv: Driver,
    keep_days: float = 7,
    dry_run: bool = False,
    fetch: bool = True,
    into: str | None = None,
    rejected_branches: bool = False,
) -> int:
    return Pruner(drv, keep_days, dry_run, fetch, into, rejected_branches).run()
