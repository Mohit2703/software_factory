"""The driver: deterministic code, not an LLM. It schedules stage tasks onto executor slots,
classifies every outcome, retries within bounds, and stops at the two human gates."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from . import db, gitops, linear, notify, prompts, report, repos
from . import publish as publishmod
from . import spec as specmod
from .config import FAKE_AGENT, RUNS
from .executor import ExecutorError, LocalDocker
from .resources import fmt_mem, parse_mem, pick_launchable

STAGE_PROFILE = {"spec": "standard", "build": "standard", "check": "standard", "verify": "heavy"}
STAGE_MODEL = {"spec": "opus", "build": "sonnet", "verify": "sonnet"}
AGENT_STAGES = ("spec", "build", "verify")  # stages where a model does the work
MAX_SPEC_ATTEMPTS = 2
MAX_VERIFY_RUNS = 2  # verifier crashes / bad verdict files, per build attempt
MAX_INFRA_RETRIES = 1  # launch/startup errors; out-of-memory has its own rule
# How a worker authenticates to Claude, in order of preference when both are set. Each is passed
# into the container by NAME only. CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) runs on a
# Claude plan: usage counts against the plan's limits and is not billed per call.
AUTH_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


TOKEN_FILE = Path(
    os.environ.get("FACTORY_CLAUDE_TOKEN_FILE") or Path.home() / ".config" / "software-factory" / "claude-oauth-token"
)


def _load_token_file() -> None:
    """Plan token from a private file, when neither variable is set: lets any shell run the factory.

    Refused unless only the owner can read it. Loaded into this process's environment, and from
    there into workers by NAME, like the variables themselves.
    """
    if any(os.environ.get(v) for v in AUTH_VARS) or not TOKEN_FILE.exists():
        return
    if TOKEN_FILE.stat().st_mode & 0o077:
        raise LaunchBlocked(f"{TOKEN_FILE} is readable by others: run `chmod 600 {TOKEN_FILE}`")
    token = TOKEN_FILE.read_text().strip()
    if token:
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = token


def _load_tool_token(name: str, var: str) -> None:
    """A tool token from ~/.config/software-factory/<name>-token when the variable is unset (owner-only file)."""
    f = TOKEN_FILE.parent / f"{name}-token"
    if os.environ.get(var) or not f.exists() or f.stat().st_mode & 0o077:
        return
    token = f.read_text().strip()
    if token:
        os.environ[var] = token


def auth_var() -> str | None:
    _load_token_file()
    return next((v for v in AUTH_VARS if os.environ.get(v)), None)


def mcp_config(servers: dict[str, dict]) -> dict:
    """The --mcp-config file: HTTP servers whose bearer token is read from a variable inside the container."""
    return {
        "mcpServers": {
            name: {"type": "http", "url": m["url"], "headers": {"Authorization": "Bearer ${" + m["env"] + "}"}}
            for name, m in servers.items()
        }
    }


TICKET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
PR_URL = re.compile(r"^https://[^\s<>\"']{3,300}$")  # https only: it becomes a link on the web page


# Runs before the repo's setup commands in /task/setup.sh: wait for each service's port.
SETUP_PRELUDE = """wait_for() {
  for _ in $(seq 120); do (exec 3<>"/dev/tcp/$1/$2") 2>/dev/null && return 0; sleep 1; done
  echo "[setup] service $1:$2 never accepted a connection" >&2; return 1
}
"""


class LaunchBlocked(Exception):
    """Nothing more should launch until the operator fixes something (e.g. a missing credential)."""


def _tail(path: Path, n: int = 30) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
    except FileNotFoundError:
        return ""


def _dir_size(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def _open_perms(root: Path) -> None:
    """The worker runs as uid 1000; make its run directory writable regardless of host uid."""
    for dirpath, _dirs, files in os.walk(root):
        os.chmod(dirpath, 0o777)
        for name in files:
            p = os.path.join(dirpath, name)
            if not os.path.islink(p):
                mode = os.stat(p).st_mode
                os.chmod(p, mode | 0o666 | (0o111 if mode & 0o100 else 0))


class Driver:
    def __init__(self, conn: sqlite3.Connection, cfg: dict, out=sys.stdout):
        self.conn, self.cfg, self.out = conn, cfg, out
        self.ex = LocalDocker(cfg["image"], cfg["profiles"])
        self._budget: int | None = None
        self._last_wait: str | None = None

    # ----- bookkeeping -----

    def log(self, msg: str, ticket: str | None = None, task: str | None = None) -> None:
        self.conn.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (db.now(), ticket, task, msg))
        who = task or ticket or "factory"
        print(f"{time.strftime('%H:%M:%S')}  {who:<24} {msg}", file=self.out, flush=True)

    def ticket(self, tid: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM tickets WHERE id = ?", (tid,)).fetchone()

    def task(self, tid: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()

    def tasks_in(self, state: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM tasks WHERE state = ? ORDER BY created_at, rowid", (state,)).fetchall()

    def _update(self, table: str, row_id: str, **fields) -> None:
        if table == "tickets":
            fields["updated_at"] = db.now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE {table} SET {cols} WHERE id = ?", (*fields.values(), row_id))

    def set_ticket(self, tid: str, **fields) -> None:
        self._update("tickets", tid, **fields)

    def set_task(self, tid: str, **fields) -> None:
        self._update("tasks", tid, **fields)

    def mem(self, profile: str) -> str:
        p = self.cfg["profiles"][profile]
        return f"{p['cpus']} cpu, {fmt_mem(self.limit(profile))}"

    def limit(self, profile: str) -> int:
        return parse_mem(self.cfg["profiles"][profile]["memory"])

    def repo_cfg(self, ticket: sqlite3.Row) -> repos.RepoConfig | None:
        return repos.load(ticket["repo_config"]) if ticket["repo_config"] else None

    def services(self, task: sqlite3.Row) -> list[repos.Service]:
        rc = self.repo_cfg(self.ticket(task["ticket_id"]))
        return rc.services_for(task["stage"]) if rc else []

    def reserve(self, task: sqlite3.Row) -> int:
        """Memory a task holds while it runs: its worker's limit plus its service containers'."""
        return self.limit(task["profile"]) + sum(parse_mem(s.memory) for s in self.services(task))

    @property
    def budget(self) -> int:
        """Memory the factory may reserve: an explicit memory_budget, or Docker's memory minus headroom."""
        if self._budget is None:
            if self.cfg.get("memory_budget"):
                self._budget = parse_mem(self.cfg["memory_budget"])
            else:
                self._budget = self.ex.capacity() - parse_mem(self.cfg["memory_headroom"])
        return self._budget

    def add_note(self, task_id: str, note: str) -> None:
        notes = json.loads(self.task(task_id)["notes"] or "[]")
        if note not in notes:
            notes.append(note)
            self.set_task(task_id, notes=json.dumps(notes))

    def had_oom(self, ticket_id: str, stage: str) -> bool:
        return (
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE ticket_id = ? AND stage = ?"
                " AND (failure_kind = 'infra:oom' OR notes LIKE '%oom_survived%')",
                (ticket_id, stage),
            ).fetchone()[0]
            > 0
        )

    # ----- disk -----

    def drop_clone(self, task: sqlite3.Row) -> int:
        """Delete a task's clone; logs, prompt and outputs stay. Returns bytes freed."""
        repo = Path(task["run_dir"]) / "repo"
        if not repo.exists():
            return 0
        size = _dir_size(repo)
        try:
            shutil.rmtree(repo)
        except OSError as e:  # say so: a silent failure here would fill the disk unnoticed
            self.log(f"could not remove clone {repo}: {e}", ticket=task["ticket_id"], task=task["id"])
            return 0
        return size

    def cleanup_ticket(self, ticket_id: str) -> None:
        tasks = self.conn.execute("SELECT * FROM tasks WHERE ticket_id = ?", (ticket_id,)).fetchall()
        freed = sum(self.drop_clone(t) for t in tasks)
        if freed:
            self.log(f"cleaned up: {fmt_mem(freed)} of clones removed; logs and outputs kept", ticket=ticket_id)
        else:
            self.log("no clones left to remove; logs and outputs kept", ticket=ticket_id)

    # ----- intake -----

    def submit(
        self,
        ticket_id: str,
        repo: str,
        title: str | None,
        base: str | None,
        branch: str | None,
        spec_file: str | None,
        brief_file: str | None,
        agent: str,
        repo_config: str | None = None,
    ) -> str:
        """Queue a ticket and return its id (a new Linear issue's id when one had to be created)."""
        if not TICKET_ID.match(ticket_id):
            raise ValueError("ticket id: letters, digits, '-' and '_' only")
        if self.ticket(ticket_id):
            raise ValueError(f"ticket {ticket_id} already exists")
        made = None
        issue = self.linear_issue(ticket_id)
        if issue:  # the id is a real Linear issue: its title, description and branch name fill what you left out
            title = title or issue.title
            branch = branch or issue.branch
            if not spec_file:
                # What you typed (if anything) comes first; the issue's own text follows it, so "do ENG-1234" is enough.
                typed = Path(brief_file).read_text().strip() if brief_file else ""
                fd, brief_file = tempfile.mkstemp(suffix=".md")
                with os.fdopen(fd, "w") as f:
                    f.write((typed + "\n\n---\n\n" if typed else "") + linear.brief_text(issue))
                made = brief_file
        if not title:
            raise ValueError("Give a title (or use a Linear issue id like ENG-1234 and it is taken from Linear).")
        if not (spec_file or brief_file):
            raise ValueError("Give a brief or a spec.")
        created = None
        if not issue and self.can_create_issue(ticket_id, agent) and (title or brief_file or spec_file):
            # No Linear issue was given: make one, and the ticket takes its id, title and branch name.
            src = Path(spec_file or brief_file).read_text() if (spec_file or brief_file) else ""
            head = " ".join(src.strip().split("\n", 1)[0].split())[:120]
            try:
                created = linear.create_issue(self.cfg["linear_team"], title or head, src.strip() or (title or head))
            except linear.LinearError as e:
                raise ValueError(f"Could not create the Linear issue: {e}") from None
            ticket_id, title, branch = created.identifier, title or created.title, branch or created.branch
        try:
            self._submit(ticket_id, repo, title, base, branch, spec_file, brief_file, agent, repo_config)
        except Exception:
            if created:  # don't leave an issue behind for work that never started
                self.linear_note(
                    created.identifier,
                    "The factory could not start this task, so it is cancelled.",
                    "canceled",
                    force=True,
                )
            raise
        finally:
            if made:
                os.unlink(made)
        if created:
            self.log(f"created Linear {created.identifier}: {created.url}", ticket=ticket_id)
        return ticket_id

    def _submit(
        self,
        ticket_id: str,
        repo: str,
        title: str,
        base: str | None,
        branch: str | None,
        spec_file: str | None,
        brief_file: str | None,
        agent: str,
        repo_config: str | None = None,
    ) -> None:
        if not TICKET_ID.match(ticket_id):
            raise ValueError("ticket id: letters, digits, '-' and '_' only")
        if self.ticket(ticket_id):
            raise ValueError(f"ticket {ticket_id} already exists")
        repo_path = Path(repo).resolve()
        gitops.git("rev-parse", "--git-dir", cwd=repo_path)
        if repo_config == "none":
            rc = None
        else:
            rc = repos.load(repo_config) if repo_config else repos.find(repo_path)
        base = base or (rc.base if rc and rc.base else "HEAD")
        base_sha = gitops.resolve(repo_path, base)
        image = repos.image_tag(rc, repo_path, base_sha, self.cfg["image"]) if rc else None
        if image and not repos.image_exists(image):
            raise ValueError(
                f"{rc.name} needs its image {image} for {base} ({base_sha[:7]}): its lockfiles changed or it "
                f"was never built. Build it with:\n  factory image build {rc.name} --repo {repo_path} --ref {base}"
            )
        branch = branch or f"factory/{ticket_id.lower()}"
        if gitops.branch_exists(repo_path, branch):
            raise ValueError(f"branch {branch} already exists in {repo_path}; choose another with --branch")

        tdir = RUNS / ticket_id
        tdir.mkdir(parents=True, exist_ok=True)
        spec_path = brief_path = None
        if spec_file:
            text = Path(spec_file).read_text()
            specmod.parse(text)  # refuse a spec the driver can't use
            spec_path = tdir / "spec.md"
            spec_path.write_text(text)
        else:
            brief_path = tdir / "brief.md"
            brief_path.write_text(Path(brief_file).read_text())

        now = db.now()
        self.conn.execute(
            "INSERT INTO tickets (id, title, repo, base_ref, base_sha, branch, agent, brief_path, spec_path,"
            " state, created_at, updated_at, repo_config, image) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ticket_id,
                title,
                str(repo_path),
                base,
                base_sha,
                branch,
                agent,
                str(brief_path) if brief_path else None,
                str(spec_path) if spec_path else None,
                "build" if spec_file else "spec",
                now,
                now,
                rc.name if rc else None,
                image,
            ),
        )
        how = "spec supplied, Gate 1 skipped" if spec_file else "spec stage first"
        where = f"repo config {rc.name}, image {image or self.cfg['image']}" if rc else "generic image"
        self.log(f"submitted ({how}); base {base_sha[:7]} → {branch}; {where}", ticket=ticket_id)
        self.new_task(ticket_id, "build" if spec_file else "spec", 1)

    def new_task(
        self,
        ticket_id: str,
        stage: str,
        attempt: int,
        profile: str | None = None,
        feedback: str | None = None,
        infra_retries: int = 0,
    ) -> str:
        n = (
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE ticket_id = ? AND stage = ?", (ticket_id, stage)
            ).fetchone()[0]
            + 1
        )
        tid = f"{ticket_id}.{stage}-{n}"
        if profile is None:
            profile = STAGE_PROFILE[stage]
            if profile == "standard" and self.had_oom(ticket_id, stage):
                profile = "heavy"  # this stage ran out of memory before on this ticket
        self.conn.execute(
            "INSERT INTO tasks (id, ticket_id, stage, attempt, profile, state, run_dir, feedback,"
            " created_at, infra_retries) VALUES (?, ?, ?, ?, ?, 'ready', ?, ?, ?, ?)",
            (tid, ticket_id, stage, attempt, profile, str(RUNS / ticket_id / tid), feedback, db.now(), infra_retries),
        )
        self.log(f"queued (attempt {attempt}, {profile})", ticket=ticket_id, task=tid)
        return tid

    # ----- gates -----

    def approve(self, ticket_id: str) -> str:
        t = self.ticket(ticket_id)
        if t is None:
            raise ValueError(f"no ticket {ticket_id}")
        if t["state"] == "gate1":
            self.set_ticket(ticket_id, state="build")
            self.log("Gate 1 approved: spec accepted", ticket=ticket_id)
            self.new_task(ticket_id, "build", 1)
            return "Spec approved. Run `factory run` to build it."
        if t["state"] == "gate2":
            self.set_ticket(ticket_id, state="approved")
            self.log("Gate 2 approved", ticket=ticket_id)
            self.cleanup_ticket(ticket_id)
            return "Approved. " + self.publish_ticket(ticket_id)
        raise ValueError(f"{ticket_id} is not at a gate (state: {t['state']})")

    def can_create_issue(self, ticket_id: str, agent: str) -> bool:
        """Real (claude) work with no Linear issue behind it gets one created, when configured."""
        c = self.cfg
        return bool(
            agent == "claude"
            and c.get("linear")
            and c.get("linear_create")
            and c.get("linear_team")
            and not linear.is_issue_id(ticket_id)
            and linear.token()
        )

    def linear_note(
        self, ticket_id: str, comment: str | None = None, state: str | None = None, force: bool = False
    ) -> None:
        """Comment on the ticket's Linear issue and/or move its status. Best effort: a Linear problem is logged only.

        state is a key of `linear_states` ("started", "review", "canceled"). Only real (claude) tickets whose id is a
        Linear issue are touched; the fake agent and plain ids never reach Linear.
        """
        t = self.ticket(ticket_id)
        if not (self.cfg.get("linear") and linear.is_issue_id(ticket_id) and linear.token()):
            return
        if not force and (t is None or t["agent"] != "claude"):
            return
        if state and (name := (self.cfg.get("linear_states") or {}).get(state)):
            try:
                linear.set_state(ticket_id, name)
            except linear.LinearError as e:
                self.log(f"could not move Linear {ticket_id} to {name!r}: {e}", ticket=ticket_id)
        if comment:  # tried even if the status change failed
            try:
                linear.comment(ticket_id, comment)
            except linear.LinearError as e:
                self.log(f"could not comment on Linear {ticket_id}: {e}", ticket=ticket_id)

    def completion_summary(self, ticket_id: str) -> str:
        """One line for the Linear comment: what verification said, what changed, how many build attempts."""
        bits = []
        v = self.conn.execute(
            "SELECT failure_detail FROM tasks WHERE ticket_id = ? AND stage = 'verify' AND state = 'passed' "
            "ORDER BY rowid DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        if v and v["failure_detail"]:
            bits.append(f"verification {v['failure_detail']}")
        rpt = RUNS / ticket_id / "report.md"
        if rpt.exists():
            m = re.search(r"\d+ files? changed[^\n]*", rpt.read_text())
            if m:
                bits.append(m.group(0).strip())
        n = self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE ticket_id = ? AND stage = 'build'", (ticket_id,)
        ).fetchone()[0]
        bits.append(f"{n} build attempt{'s' if n != 1 else ''}")
        return " · ".join(bits)

    def linear_issue(self, ticket_id: str) -> linear.Issue | None:
        """The Linear issue behind this ticket id, if it looks like one and a Linear key is set."""
        if not (self.cfg.get("linear") and linear.is_issue_id(ticket_id) and linear.token()):
            return None
        try:
            issue = linear.fetch(ticket_id)
        except linear.LinearError as e:
            raise ValueError(f"{ticket_id} looks like a Linear issue, but: {e}") from None
        self.log(f"linked to Linear {issue.identifier}: {issue.url}", ticket=ticket_id)
        return issue

    def mcp_servers(self, stage: str) -> dict[str, dict]:
        """Configured MCP servers this stage may use and whose token exists on the host."""
        out = {}
        for name, m in (self.cfg.get("mcp_servers") or {}).items():
            _load_tool_token(name, m["env"])
            if stage in m.get("stages", []) and os.environ.get(m["env"]):
                out[name] = m
        return out

    def publish_ticket(self, ticket_id: str) -> str:
        """Push the approved ticket's branch, open the PR and queue it (per config). Git/gh failures don't raise."""
        t = self.ticket(ticket_id)
        if t is None:
            raise ValueError(f"no ticket {ticket_id}")
        if t["state"] != "approved":
            raise ValueError(f"{ticket_id} is not approved (state: {t['state']})")
        rpt = RUNS / ticket_id / "report.md"
        body = rpt
        if self.cfg.get("linear") and linear.is_issue_id(ticket_id):
            body = RUNS / ticket_id / "pr-body.md"  # Linear's GitHub integration closes the issue on merge
            body.write_text(f"Closes {ticket_id}\n\n" + rpt.read_text())
        manual = (
            "The branch is in your repo; to open the PR yourself:\n"
            f"  cd {t['repo']}\n"
            f"  git push -u origin {t['branch']}\n"
            f'  gh pr create --head {t["branch"]} --title "{t["title"]}" --body-file {rpt}'
        )
        if not self.cfg.get("open_pr") or t["agent"] == "fake":
            return manual
        try:
            out = publishmod.publish(
                t["repo"],
                t["branch"],
                t["base_ref"],
                ticket_id,
                t["title"],
                body,
                enqueue=bool(self.cfg.get("enqueue_pr")),
            )
        except publishmod.PublishError as e:
            self.log(f"could not open the PR: {e}", ticket=ticket_id)
            return f"The PR was not opened ({e}). " + manual
        self.set_ticket(ticket_id, pr_url=out["url"])
        self.log(f"PR opened{' and queued for merge' if out['queued'] else ''}: {out['url']}", ticket=ticket_id)
        if out.get("created") and self.cfg.get("linear") and linear.is_issue_id(ticket_id) and linear.token():
            self.linear_note(
                ticket_id,
                f"Pull request opened by the factory: {out['url']}\n\n{self.completion_summary(ticket_id)}",
                "review",
            )
        if out.get("created") and self.cfg.get("notify_slack"):
            try:  # a failed notification never undoes the PR
                if notify.announce(out["url"]):
                    self.log("sent the PR link to the review channel on Slack", ticket=ticket_id)
                else:
                    self.log("no Slack webhook configured: review channel not told", ticket=ticket_id)
            except notify.NotifyError as e:
                self.log(f"could not tell the review channel: {e}", ticket=ticket_id)
        return f"PR {out['url']}" + (" is in the merge queue." if out["queued"] else " is open.")

    def set_pr(self, ticket_id: str, url: str | None) -> None:
        """Attach (or, with an empty value, remove) the ticket's pull request link."""
        if self.ticket(ticket_id) is None:
            raise ValueError(f"no ticket {ticket_id}")
        url = (url or "").strip()
        if url and not PR_URL.match(url):
            raise ValueError("That doesn't look like a PR link. Paste the full https:// address.")
        self.set_ticket(ticket_id, pr_url=url or None)
        self.log(f"PR link {'set: ' + url if url else 'removed'}", ticket=ticket_id)

    def revise(self, ticket_id: str, feedback: str) -> str:
        """Send a ticket back with the reviewer's words: re-spec at Gate 1, rebuild at Gate 2 or when stuck.

        A person asking for changes is not a failed attempt, so this is not capped by max_build_attempts.
        """
        t = self.ticket(ticket_id)
        if t is None:
            raise ValueError(f"no ticket {ticket_id}")
        feedback = feedback.strip()
        if not feedback:
            raise ValueError("Say what should change.")
        if t["state"] == "gate1":
            old = Path(t["spec_path"]).read_text() if t["spec_path"] else ""
            last = self.conn.execute(
                "SELECT MAX(attempt) FROM tasks WHERE ticket_id = ? AND stage = 'spec'", (ticket_id,)
            ).fetchone()[0]
            self.set_ticket(ticket_id, state="spec")
            self.log(f"changes requested at Gate 1: {feedback[:300]}", ticket=ticket_id)
            self.new_task(
                ticket_id,
                "spec",
                (last or 0) + 1,
                feedback=f"The spec you wrote:\n\n{old}\n\nThe reviewer asks for these changes:\n\n{feedback}",
            )
            return "Sent back to the spec stage."
        if t["state"] in ("gate2", "needs_human") and t["spec_path"]:
            done = self.conn.execute(
                "SELECT MAX(attempt) FROM tasks WHERE ticket_id = ? AND stage = 'build'", (ticket_id,)
            ).fetchone()[0]
            self.set_ticket(ticket_id, state="build", note=None)
            self.log(f"changes requested: {feedback[:300]}", ticket=ticket_id)
            self.new_task(
                ticket_id,
                "build",
                (done or 0) + 1,
                feedback=f"The reviewer read the result and asks for these changes:\n\n{feedback}",
            )
            return "Sent back to build."
        raise ValueError(f"{ticket_id} is not waiting on you for changes (state: {t['state']}).")

    def reject(self, ticket_id: str, reason: str) -> None:
        t = self.ticket(ticket_id)
        if t is None or t["state"] not in ("gate1", "gate2", "needs_human"):
            raise ValueError(f"{ticket_id} is not at a gate")
        self.set_ticket(ticket_id, state="rejected", note=reason)
        self.log(f"rejected: {reason}", ticket=ticket_id)
        self.linear_note(ticket_id, f"Rejected: {reason}")
        self.cleanup_ticket(ticket_id)

    # ----- launching -----

    def launch(self, task: sqlite3.Row) -> None:
        t = self.ticket(task["ticket_id"])
        stage = task["stage"]
        if stage != "check" and t["agent"] == "claude" and not auth_var():
            raise LaunchBlocked(
                "no Claude credential: export CLAUDE_CODE_OAUTH_TOKEN (your Claude plan, from `claude setup-token`) "
                "or ANTHROPIC_API_KEY (billed per call: name the credit that pays for it)."
            )

        run_dir = Path(task["run_dir"])
        if run_dir.exists():
            shutil.rmtree(run_dir)
        repo_dir, task_dir, out_dir = run_dir / "repo", run_dir / "task", run_dir / "out"
        task_dir.mkdir(parents=True)
        out_dir.mkdir()

        start_sha = t["base_sha"] if stage in ("spec", "build") else t["head_sha"]
        gitops.clone(Path(t["repo"]), repo_dir, start_sha)

        meta = {
            "ticket": t["id"],
            "stage": stage,
            "attempt": task["attempt"],
            "profile": task["profile"],
            "title": t["title"],
        }
        (task_dir / "meta.json").write_text(json.dumps(meta, indent=2))
        spec_text = Path(t["spec_path"]).read_text() if t["spec_path"] else ""
        rc = self.repo_cfg(t)
        mcp = self.mcp_servers(stage) if t["agent"] == "claude" else {}
        common = {
            "TICKET_ID": t["id"],
            "TITLE": t["title"],
            "REPO_NOTES": prompts.repo_block(rc) + prompts.tools_block(list(mcp)),
        }
        if stage == "spec":
            prompt = prompts.render(
                "spec",
                **common,
                BRIEF=Path(t["brief_path"]).read_text(),
                FEEDBACK=prompts.feedback_block(task["feedback"]),
            )
        elif stage == "build":
            prompt = prompts.render(
                "build",
                **common,
                SPEC=spec_text,
                ATTEMPT=task["attempt"],
                MAX_ATTEMPTS=self.cfg["max_build_attempts"],
                FEEDBACK=prompts.feedback_block(task["feedback"]),
            )
        elif stage == "verify":
            prompt = prompts.render("verify", **common, SPEC=spec_text)
        else:  # check: the driver's own re-run of the Done-when commands
            prompt = None
            checks = specmod.parse(spec_text).done_when + (rc.checks if rc else [])
            (task_dir / "checks.txt").write_text("\n".join(checks) + "\n")
        if prompt is not None:
            (task_dir / "prompt.md").write_text(prompt)

        env = {"TASK_MAX_TURNS": str(self.cfg["max_turns"])}
        env.update(gitops.identity_env(gitops.identity(Path(t["repo"]))))  # commits carry the user's own identity
        services = rc.services_for(stage) if rc else []
        if rc:
            env.update(rc.env)
            if rc.extra_domains:
                env["FACTORY_EXTRA_DOMAINS"] = ",".join(rc.extra_domains)
            if services:
                env["FACTORY_ALLOW_TCP"] = " ".join(f"{s.name}:{s.port}" for s in services)
            setup = [f"wait_for {s.name} {s.port}" for s in services] + rc.setup
            if setup:
                (task_dir / "setup.sh").write_text(SETUP_PRELUDE + "\n".join(setup) + "\n")
        pass_env: list[str] = []
        if stage != "check" and mcp:
            (task_dir / "mcp.json").write_text(json.dumps(mcp_config(mcp), indent=2))
            domains = [d for d in env.get("FACTORY_EXTRA_DOMAINS", "").split(",") if d]
            env["FACTORY_EXTRA_DOMAINS"] = ",".join(
                dict.fromkeys(domains + [urlparse(m["url"]).hostname for m in mcp.values()])
            )
            pass_env += [m["env"] for m in mcp.values()]  # by name: the token never reaches a command line
        if stage != "check":
            if t["agent"] == "fake":
                shutil.copy(FAKE_AGENT, task_dir / "agent.sh")
                os.chmod(task_dir / "agent.sh", 0o755)
                env["FACTORY_AGENT"] = "script"
            else:
                env["TASK_MODEL"] = STAGE_MODEL[stage]
                pass_env.append(auth_var())  # one credential, by name: the value never reaches a command line
                if pass_env[-1] == "CLAUDE_CODE_OAUTH_TOKEN":
                    env["FACTORY_AUTH"] = "plan"

        _open_perms(run_dir)
        network = None
        if services:
            network = self.ex.start_services(task["id"], services)
            self.wait_ready(task, services)
        try:
            name = self.ex.launch(
                task["id"],
                task["profile"],
                "check" if stage == "check" else "run",
                repo_dir,
                task_dir,
                out_dir,
                env,
                pass_env,
                image=t["image"],
                network=network,
            )
        except ExecutorError:
            self.ex.stop_services(task["id"])
            raise
        self.set_task(task["id"], state="running", container=name, started_at=db.now(), start_sha=start_sha)
        if env.get("FACTORY_AUTH") == "plan":
            self.add_note(task["id"], "plan_auth")
        extra = f" + {', '.join(s.name for s in services)}" if services else ""
        self.log(f"▶ started ({self.mem(task['profile'])}{extra})", ticket=t["id"], task=task["id"])
        if stage in ("spec", "build"):
            self.linear_note(t["id"], state="started")

    def wait_ready(self, task: sqlite3.Row, services: list[repos.Service], timeout: float = 120) -> None:
        """Block until every service's readiness command passes. Postgres takes a few seconds."""
        deadline = time.time() + timeout
        while waiting := self.ex.services_ready(task["id"], services):
            if time.time() > deadline:
                self.ex.stop_services(task["id"])
                raise ExecutorError(f"services not ready after {timeout:.0f}s: {', '.join(waiting)}")
            time.sleep(1)

    # ----- reaping and classifying -----

    def reap(self, task: sqlite3.Row) -> None:
        try:
            res = self.ex.poll(task["container"])
        except ExecutorError as e:
            self.set_task(task["id"], ended_at=db.now())
            return self.infra_failure(self.task(task["id"]), "lost", str(e))
        if res is None:
            return
        exit_code, oom = res
        run_dir = Path(task["run_dir"])
        out = run_dir / "out"
        self.ex.save_logs(task["container"], run_dir / "container.log")
        self.ex.remove(task["container"])
        self.ex.stop_services(task["id"])

        cost = turns = None
        try:
            r = json.loads((out / "result.json").read_text())
            cost, turns = r.get("total_cost_usd"), r.get("num_turns")
        except (OSError, ValueError, AttributeError):
            pass
        limit = self.limit(task["profile"])
        try:
            peak = int((out / "memory_peak").read_text().strip())
        except (OSError, ValueError):
            peak = limit if oom else None  # killed before it could record: it reached the limit
        self.set_task(
            task["id"],
            ended_at=db.now(),
            exit_code=exit_code,
            oom=int(oom),
            cost_usd=cost,
            turns=turns,
            peak_mem_bytes=peak,
            mem_limit_bytes=limit,
        )
        task = self.task(task["id"])
        finished = (out / "exit_code").exists()

        if oom and task["stage"] in AGENT_STAGES and finished and exit_code == 0:
            # A process inside was killed (often a test run), but the agent carried on and finished.
            # Keep the result: the driver's own checks and the verifier still judge it.
            self.add_note(task["id"], "oom_survived")
            self.log(
                "⚠️ a process was killed for memory, but the task finished: result kept, "
                "the next attempt of this stage starts on heavy",
                ticket=task["ticket_id"],
                task=task["id"],
            )
            oom = False
        if oom:
            self.infra_failure(
                task, "oom", f"out of memory on the {task['profile']} profile ({self.mem(task['profile'])})"
            )
        elif not finished:
            self.infra_failure(
                task, "startup", "container stopped before the task ran:\n" + _tail(run_dir / "container.log", 12)
            )
        else:
            getattr(self, f"on_{task['stage']}")(task, exit_code)

        # A clone is only worth keeping when it holds a failed attempt's code, for debugging.
        task = self.task(task["id"])
        if not (task["stage"] == "build" and task["failure_kind"] == "agent"):
            self.drop_clone(task)

    def pass_task(self, task: sqlite3.Row, detail: str | None = None) -> None:
        self.set_task(task["id"], state="passed", failure_detail=detail)
        self.log("✓ passed" + (f": {detail}" if detail else ""), ticket=task["ticket_id"], task=task["id"])

    def agent_failure(self, task: sqlite3.Row, detail: str, extra: str = "") -> None:
        tid = task["ticket_id"]
        self.set_task(task["id"], state="failed", failure_kind="agent", failure_detail=detail)
        self.log(f"✗ agent failure: {detail}", ticket=tid, task=task["id"])
        stage = task["stage"]
        if stage == "spec":
            if task["attempt"] < MAX_SPEC_ATTEMPTS:
                self.new_task(tid, "spec", task["attempt"] + 1, feedback=f"{detail}\n{extra}".strip())
            else:
                self.needs_human(tid, f"spec stage failed {task['attempt']} times; last: {detail}")
        elif stage == "build":
            self.retry_build(tid, f"{detail}\n{extra}".strip(), reason=detail)
        elif stage == "verify":
            runs = self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE ticket_id = ? AND stage = 'verify' AND attempt = ?"
                " AND failure_kind = 'agent'",
                (tid, task["attempt"]),
            ).fetchone()[0]
            if runs < MAX_VERIFY_RUNS:
                self.new_task(tid, "verify", task["attempt"])
            else:
                self.needs_human(tid, f"the verification agent failed {runs} times; last: {detail}")

    def infra_failure(self, task: sqlite3.Row, kind: str, detail: str) -> None:
        tid = task["ticket_id"]
        self.set_task(task["id"], state="failed", failure_kind=f"infra:{kind}", failure_detail=detail)
        self.log(f"✗ infrastructure: {detail.splitlines()[0]} (not counted as an attempt)", ticket=tid, task=task["id"])
        if kind == "oom":
            if task["profile"] == "standard":
                self.log("re-queueing on the heavy profile", ticket=tid, task=task["id"])
                self.new_task(
                    tid,
                    task["stage"],
                    task["attempt"],
                    profile="heavy",
                    feedback=task["feedback"],
                    infra_retries=task["infra_retries"],
                )
            else:  # the same task under the same limit would be killed again
                self.needs_human(
                    tid,
                    f"{task['id']} ran out of memory on the largest profile "
                    f"({self.mem(task['profile'])}); give it more memory or split the work",
                )
        elif task["infra_retries"] < MAX_INFRA_RETRIES:
            self.new_task(
                tid,
                task["stage"],
                task["attempt"],
                profile=task["profile"],
                feedback=task["feedback"],
                infra_retries=task["infra_retries"] + 1,
            )
        else:
            self.needs_human(tid, f"{task['id']}: repeated infrastructure failure ({kind})")

    def retry_build(self, ticket_id: str, feedback: str, reason: str) -> None:
        done = (
            self.conn.execute(
                "SELECT MAX(attempt) FROM tasks WHERE ticket_id = ? AND stage = 'build'", (ticket_id,)
            ).fetchone()[0]
            or 0
        )
        if done < self.cfg["max_build_attempts"]:
            self.set_ticket(ticket_id, state="build")
            self.new_task(ticket_id, "build", done + 1, feedback=feedback)
        else:
            self.needs_human(ticket_id, f"build failed after {done} attempts; last: {reason}")

    def needs_human(self, ticket_id: str, note: str) -> None:
        self.set_ticket(ticket_id, state="needs_human", note=note)
        self.linear_note(ticket_id, f"The factory stopped and needs a person: {note}")
        path = report.write(self.conn, ticket_id)
        self.log(f"🔴 needs a human: {note}. Report: {path}", ticket=ticket_id)

    # ----- stage handlers -----

    def on_spec(self, task: sqlite3.Row, code: int) -> None:
        out = Path(task["run_dir"]) / "out"
        if code != 0:
            return self.agent_failure(task, f"agent exited {code}", _tail(out / "stderr.log", 20))
        p = out / "spec.md"
        if not p.exists():
            return self.agent_failure(task, "no /out/spec.md was written")
        text = p.read_text()
        try:
            parsed = specmod.parse(text)
        except specmod.SpecError as e:
            return self.agent_failure(task, f"the spec does not parse: {e}")
        dest = RUNS / task["ticket_id"] / "spec.md"
        dest.write_text(text)
        self.pass_task(task, f"{len(parsed.criteria)} criteria, {len(parsed.done_when)} check(s)")
        self.set_ticket(task["ticket_id"], spec_path=str(dest), state="gate1")
        self.log(f"Gate 1 removed: spec at {dest} goes straight to build", ticket=task["ticket_id"])
        self.approve(task["ticket_id"])

    def on_build(self, task: sqlite3.Row, code: int) -> None:
        t = self.ticket(task["ticket_id"])
        run_dir = Path(task["run_dir"])
        out, repo_dir = run_dir / "out", run_dir / "repo"
        if code != 0:
            return self.agent_failure(task, f"agent exited {code}", _tail(out / "stderr.log", 20))
        try:
            report.load_agent_report(out / "report.json")
        except ValueError as e:
            return self.agent_failure(task, f"missing or invalid /out/report.json ({e})")

        auto_commit = False
        if gitops.dirty(repo_dir):
            gitops.commit_all(
                repo_dir, f"{t['id']}: changes the agent left uncommitted", gitops.identity(Path(t["repo"]))
            )
            auto_commit = True
        head = gitops.head(repo_dir)
        if head == t["base_sha"]:
            return self.agent_failure(task, "no changes were made")
        try:
            gitops.collect(Path(t["repo"]), repo_dir, t["branch"])
        except gitops.GitError as e:
            self.set_task(task["id"], state="failed", failure_kind="infra:collect", failure_detail=str(e))
            return self.needs_human(t["id"], f"could not bring the commits into your repo: {e}")

        if auto_commit:
            self.add_note(task["id"], "auto_commit")
        self.set_ticket(t["id"], head_sha=head)
        self.pass_task(task, f"head {head[:7]}" + (", auto-committed" if auto_commit else ""))
        self.new_task(t["id"], "check", task["attempt"])

    def on_check(self, task: sqlite3.Row, code: int) -> None:
        p = Path(task["run_dir"]) / "out" / "checks.json"
        try:
            checks = json.loads(p.read_text())
        except (OSError, ValueError) as e:
            return self.infra_failure(task, "checks", f"checks.json unreadable: {e}")
        failed = [c for c in checks if c["exit"] != 0]
        tid = task["ticket_id"]
        if not failed:
            self.pass_task(task, f"{len(checks)} command(s) exit 0")
            return self.new_task(tid, "verify", task["attempt"])
        detail = "; ".join(f"`{c['cmd']}` exit {c['exit']}" for c in failed)
        self.set_task(task["id"], state="failed", failure_kind="checks_failed", failure_detail=detail)
        self.log(f"✗ checks failed: {detail}", ticket=tid, task=task["id"])
        feedback = "The Done-when checks failed when the driver re-ran them:\n\n" + "\n\n".join(
            f"$ {c['cmd']}  (exit {c['exit']})\n{c['output'][-2000:]}" for c in failed
        )
        self.retry_build(tid, feedback, reason=f"checks failed: {detail}")

    def on_verify(self, task: sqlite3.Row, code: int) -> None:
        t = self.ticket(task["ticket_id"])
        out = Path(task["run_dir"]) / "out"
        if code != 0:
            return self.agent_failure(task, f"verification agent exited {code}", _tail(out / "stderr.log", 20))
        spec = specmod.parse(Path(t["spec_path"]).read_text())
        try:
            verdict = report.load_verdict(out / "verdict.json", len(spec.criteria))
        except ValueError as e:
            return self.agent_failure(task, f"missing or invalid /out/verdict.json ({e})")
        fails = [c for c in verdict["criteria"] if c["result"] == "fail"]
        blocked = [c for c in verdict["criteria"] if c["result"] == "blocked"]
        if fails:
            nums = ", ".join(str(c["n"]) for c in fails)
            self.set_task(task["id"], state="failed", failure_kind="verdict_failed", failure_detail=f"criteria {nums}")
            self.log(f"✗ verification failed criteria {nums}", ticket=t["id"], task=task["id"])
            feedback = "Independent verification found these acceptance criteria failing:\n\n" + "\n".join(
                f"- Criterion {c['n']}: {spec.criteria[c['n'] - 1]}\n  Evidence: {c['evidence']}" for c in fails
            )
            return self.retry_build(t["id"], feedback, reason=f"verification failed criteria {nums}")
        note = f"{len(spec.criteria) - len(blocked)}/{len(spec.criteria)} verified"
        if blocked:
            note += f", {len(blocked)} blocked"
        self.pass_task(task, note)
        self.set_ticket(t["id"], state="gate2")
        path = report.write(self.conn, t["id"])
        self.log(f"Gate 2 removed: report at {path}, ticket approved automatically", ticket=t["id"])
        self.approve(t["id"])

    # ----- the loop -----

    def does_not_fit(self, task: sqlite3.Row) -> None:
        need = self.reserve(task)
        self.set_task(
            task["id"],
            state="failed",
            failure_kind="infra:too_big",
            started_at=db.now(),
            ended_at=db.now(),
            failure_detail=f"needs {fmt_mem(need)}, budget {fmt_mem(self.budget)}",
        )
        self.needs_human(
            task["ticket_id"],
            f"{task['id']} needs {fmt_mem(need)} but the memory budget is "
            f"{fmt_mem(self.budget)}; give Docker more memory or set memory_budget",
        )

    def note_wait(self, waiting: tuple | None) -> None:
        """Say once, not every tick, that the head of the queue is waiting for memory."""
        if waiting and waiting[0] == "memory":
            task, used = waiting[1], waiting[2]
            if self._last_wait != task["id"]:
                self._last_wait = task["id"]
                self.log(
                    f"waiting for memory: needs {fmt_mem(self.reserve(task))}, "
                    f"{fmt_mem(self.budget - used)} free of {fmt_mem(self.budget)}",
                    ticket=task["ticket_id"],
                    task=task["id"],
                )
        else:
            self._last_wait = None

    def run(self, watch: bool = False) -> int:
        slots = self.cfg["max_concurrent"]
        self.log(f"driver up: {slots} slots, memory budget {fmt_mem(self.budget)}, image {self.cfg['image']}")
        blocked = None
        while True:
            for task in self.tasks_in("running"):
                self.reap(task)
            if blocked is None:
                launch, too_big, waiting = pick_launchable(
                    self.tasks_in("ready"),
                    self.tasks_in("running"),
                    self.reserve,
                    self.budget,
                    slots,
                )
                for task in too_big:
                    self.does_not_fit(task)
                for task in launch:
                    try:
                        self.launch(task)
                    except LaunchBlocked as e:
                        blocked = str(e)
                        self.log(f"⛔ not launching more tasks: {blocked}")
                        break
                    except (gitops.GitError, ExecutorError, specmod.SpecError, OSError) as e:
                        self.set_task(task["id"], started_at=db.now(), ended_at=db.now())
                        self.drop_clone(task)
                        self.infra_failure(self.task(task["id"]), "launch", str(e))
                self.note_wait(waiting)
            running = len(self.tasks_in("running"))
            ready = len(self.tasks_in("ready"))
            if running == 0 and (ready == 0 or blocked):
                gates = self.conn.execute("SELECT id FROM tickets WHERE state IN ('gate1', 'gate2')").fetchall()
                if watch and gates and not blocked:
                    time.sleep(3)
                    continue
                stuck = self.conn.execute("SELECT id FROM tickets WHERE state = 'needs_human'").fetchall()
                self.log(
                    f"idle. waiting on you: {', '.join(r['id'] for r in gates) or 'none'} · "
                    f"needs a human: {', '.join(r['id'] for r in stuck) or 'none'}"
                )
                return 2 if blocked else 0
            time.sleep(2)
