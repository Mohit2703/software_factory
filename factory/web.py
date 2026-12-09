"""`factory web`: one page for memory, executors, task status, and handing tickets to the driver.

Standard library only. It reads the same SQLite database the driver writes and acts through the same
Driver methods the CLI uses, so the page can never do something the CLI cannot.

It can start work, so it is guarded: localhost by default, requests whose Host header is not this
server are refused (DNS rebinding), and every POST needs a per-run token only the served page has.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, db, linear, report
from . import spec as specmod
from .config import CODE_ROOT, RUNS, STATE_ROOT
from .driver import PR_URL, Driver
from .executor import ExecutorError
from .gitops import GitError
from .monitor import Monitor, driver_processes, self_rss
from .resources import parse_mem, pick_launchable
from .spec import SpecError

PAGE = Path(__file__).resolve().parent / "webui" / "index.html"
DRIVER_LOG = STATE_ROOT / "state" / "driver.log"
CSP = "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
MAX_BODY = 1_000_000
MAX_TEXT = 200_000
_DEVNULL = open(os.devnull, "w")  # noqa: SIM115 - Driver prints its log lines; the page reads them from the db

# Errors a person can act on: shown as written. Anything else becomes a generic message.
FRIENDLY = (ValueError, KeyError, GitError, SpecError, FileNotFoundError, ExecutorError)


def _read(path: str | Path | None) -> str | None:
    if not path:
        return None
    try:
        return Path(path).read_text(errors="replace")[:MAX_TEXT]
    except OSError:
        return None


def _driver(conn) -> Driver:
    return Driver(conn, config.load(), out=_DEVNULL)


class App:
    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(24)
        self.monitor = Monitor()
        self._spawn_lock = threading.Lock()

    # ----- reading -----

    def budget(self, cfg: dict, capacity: int | None) -> int | None:
        if cfg.get("memory_budget"):
            return parse_mem(cfg["memory_budget"])
        return None if capacity is None else capacity - parse_mem(cfg["memory_headroom"])

    def state(self) -> dict:
        cfg = config.load()
        snap = self.monitor.snapshot()
        conn = db.connect()
        try:
            drv = _driver(conn)
            budget = self.budget(cfg, snap["capacity"])
            running = drv.tasks_in("running")
            ready = drv.tasks_in("ready")
            live = snap["containers"]
            executors = []
            for t in running:
                worker = live.get(t["container"])
                services = [
                    {"name": n, "used": c["used"], "limit": c["limit"]}
                    for n, c in live.items()
                    if c["task"] == t["id"] and n != t["container"]
                ]
                executors.append(
                    {
                        "task": t["id"],
                        "ticket": t["ticket_id"],
                        "stage": t["stage"],
                        "profile": t["profile"],
                        "attempt": t["attempt"],
                        "container": t["container"],
                        "started_at": t["started_at"],
                        "reserved": _safe_reserve(drv, t),
                        "used": worker["used"] if worker else None,
                        "limit": worker["limit"] if worker else parse_mem(cfg["profiles"][t["profile"]]["memory"]),
                        "services": services,
                    }
                )
            waiting = None
            if budget is not None and ready:
                _, _, w = pick_launchable(
                    ready, running, lambda t: _safe_reserve(drv, t), budget, cfg["max_concurrent"]
                )
                if w:
                    waiting = "all slots busy" if w[0] == "slots" else "not enough free memory"
            queue = [
                {"task": t["id"], "ticket": t["ticket_id"], "stage": t["stage"], "profile": t["profile"]} for t in ready
            ]
            tickets = [
                self._ticket_row(conn, t, cfg) for t in conn.execute("SELECT * FROM tickets ORDER BY created_at DESC")
            ]
            drivers = driver_processes()
            return {
                "now": time.time(),
                "docker": {"error": snap["error"], "capacity": snap["capacity"], "sampled_at": snap["at"]},
                "memory": {
                    "budget": budget,
                    "reserved": sum(e["reserved"] for e in executors),
                    "in_use": sum(c["used"] for c in live.values()),
                },
                "slots": cfg["max_concurrent"],
                "drivers": drivers,
                "web_rss": self_rss(),
                "executors": executors,
                "queue": queue,
                "queue_waiting": waiting,
                "tickets": tickets,
                "driver_log": (_read(DRIVER_LOG) or "")[-3000:],
                "needs_driver": bool(ready) and not drivers,
            }
        finally:
            conn.close()

    def _ticket_row(self, conn, t, cfg: dict) -> dict:
        tasks = conn.execute(
            "SELECT * FROM tasks WHERE ticket_id = ? ORDER BY created_at, rowid", (t["id"],)
        ).fetchall()
        last = tasks[-1] if tasks else None
        return {
            "id": t["id"],
            "title": t["title"],
            "state": t["state"],
            "note": t["note"],
            "repo": t["repo"],
            "agent": t["agent"],
            "pr_url": t["pr_url"],
            "created_at": t["created_at"],
            "updated_at": t["updated_at"],
            "latest": {"id": last["id"], "stage": last["stage"], "state": last["state"]} if last else None,
            "attempt": max((x["attempt"] for x in tasks if x["stage"] == "build"), default=0),
            "max_attempts": cfg["max_build_attempts"],
            "cost": sum(x["cost_usd"] or 0 for x in tasks),
        }

    def ticket(self, ticket_id: str) -> dict:
        cfg = config.load()
        conn = db.connect()
        try:
            t = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if t is None:
                raise KeyError(f"No ticket {ticket_id}.")
            tasks = conn.execute(
                "SELECT * FROM tasks WHERE ticket_id = ? ORDER BY created_at, rowid", (ticket_id,)
            ).fetchall()
            events = conn.execute(
                "SELECT ts, task_id, msg FROM events WHERE ticket_id = ? ORDER BY ts, rowid", (ticket_id,)
            ).fetchall()
            row = self._ticket_row(conn, t, cfg)
            row.update(
                {
                    "branch": t["branch"],
                    "base_sha": t["base_sha"],
                    "head_sha": t["head_sha"],
                    "brief": _read(t["brief_path"]),
                    "spec": _read(t["spec_path"]),
                    "report": _read(RUNS / ticket_id / "report.md"),
                    "tasks": [
                        {
                            "id": x["id"],
                            "stage": x["stage"],
                            "state": x["state"],
                            "attempt": x["attempt"],
                            "profile": x["profile"],
                            "outcome": report.outcome(x),
                            "started_at": x["started_at"],
                            "ended_at": x["ended_at"],
                            "peak_mem": x["peak_mem_bytes"],
                            "mem_limit": x["mem_limit_bytes"],
                            "cost": x["cost_usd"],
                            "feedback": x["feedback"],
                        }
                        for x in tasks
                    ],
                    "events": [{"ts": e["ts"], "task": e["task_id"], "msg": e["msg"]} for e in events[-300:]],
                }
            )
            return row
        finally:
            conn.close()

    def logs(self, task_id: str) -> str:
        from .cli import _logs  # cli imports this module lazily, so import it lazily too

        conn = db.connect()
        try:
            return _logs(conn, task_id)
        finally:
            conn.close()

    # ----- acting -----

    def submit(self, body: dict) -> tuple[str, str]:
        """Returns (ticket id, message)."""
        ticket, repo, title = (str(body.get(k, "")).strip() for k in ("ticket", "repo", "title"))
        text = str(body.get("text", "")).strip()
        kind = body.get("kind", "brief")
        # A Linear issue id can stand in for the description: the driver takes it from the issue.
        from_linear = not text and kind == "brief" and linear.is_issue_id(ticket) and bool(linear.token())
        if not (repo and (text or from_linear)):
            raise ValueError(
                "Say which repo and describe the task."
                if not (linear.is_issue_id(ticket) and kind == "brief")
                else "Describe the task, or set the LINEAR_API_KEY the factory uses to read the Linear issue."
            )
        pr_url = str(body.get("pr_url", "")).strip()
        if pr_url and not PR_URL.match(pr_url):  # check first: don't queue a task and then fail on the link
            raise ValueError("That doesn't look like a PR link. Paste the full https:// address.")
        ticket = ticket or self.next_ticket_id()
        title = title or (
            " ".join(text.split("\n", 1)[0].split())[:80] if text and not linear.is_issue_id(ticket) else ""
        )
        agent = body.get("agent", "claude")
        if not (ticket and repo and (title or linear.is_issue_id(ticket)) and (text or from_linear)):
            raise ValueError("Fill in the ticket id, repo path, title and the brief.")
        if kind not in ("brief", "spec") or agent not in ("claude", "fake"):
            raise ValueError("Unknown option.")
        if len(text) > MAX_TEXT:
            raise ValueError("That brief is too long.")
        path = None
        if text:
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
                f.write(text + "\n")
            path = f.name
        try:
            conn = db.connect()
            try:
                ticket = _driver(conn).submit(
                    ticket,
                    str(Path(repo).expanduser()),
                    title or None,
                    (body.get("base") or "").strip() or None,
                    (body.get("branch") or "").strip() or None,
                    path if kind == "spec" else None,
                    path if kind == "brief" else None,
                    agent,
                )
            finally:
                conn.close()
        except specmod.SpecError:
            raise ValueError(
                "That isn't a finished spec: a spec needs 'Acceptance criteria' and 'Done when' sections. "
                'Choose "A description" instead and the agent will write the spec from it.'
            ) from None
        finally:
            if path:
                os.unlink(path)
        if pr_url:
            self.set_pr(ticket, pr_url)
        return ticket, self.ensure_driver(f"{ticket} is queued.")

    def next_ticket_id(self) -> str:
        """T-1, T-2, ... for tasks described without a ticket id."""
        conn = db.connect()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM tickets WHERE id GLOB 'T-[0-9]*'")]
        finally:
            conn.close()
        return f"T-{max((int(i[2:]) for i in ids if i[2:].isdigit()), default=0) + 1}"

    def approve(self, ticket_id: str) -> str:
        conn = db.connect()
        try:
            msg = _driver(conn).approve(ticket_id)
        finally:
            conn.close()
        return self.ensure_driver(msg.splitlines()[0])

    def set_pr(self, ticket_id: str, url: str) -> str:
        conn = db.connect()
        try:
            _driver(conn).set_pr(ticket_id, url)
        finally:
            conn.close()
        return "PR link saved." if url.strip() else "PR link removed."

    def reject(self, ticket_id: str, reason: str) -> str:
        if not reason.strip():
            raise ValueError("Say why, so the ticket's history makes sense later.")
        conn = db.connect()
        try:
            _driver(conn).reject(ticket_id, reason.strip())
        finally:
            conn.close()
        return "Rejected."

    def revise(self, ticket_id: str, feedback: str) -> str:
        conn = db.connect()
        try:
            msg = _driver(conn).revise(ticket_id, feedback)
        finally:
            conn.close()
        return self.ensure_driver(msg)

    def ensure_driver(self, message: str) -> str:
        """Make sure a driver is running to pick up the work, and say so."""
        started = self.start_driver()
        if started:
            # A driver that was about to exit as we queued work may miss it: look again shortly.
            threading.Timer(6.0, self.start_driver).start()
        return message + (" Driver started." if started else "")

    def start_driver(self) -> bool:
        """Start `factory run --watch` unless one is running. Two drivers would launch the same task twice."""
        with self._spawn_lock:
            if driver_processes():
                return False
            DRIVER_LOG.parent.mkdir(parents=True, exist_ok=True)
            log = open(DRIVER_LOG, "a")  # noqa: SIM115 - handed to the child
            log.write(f"\n--- driver started from the web page {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            log.flush()
            env = {**os.environ, "PYTHONPATH": str(CODE_ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
            proc = subprocess.Popen(
                [sys.executable, "-m", "factory", "run", "--watch"],
                cwd=CODE_ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            log.close()
            threading.Thread(target=proc.wait, daemon=True).start()  # reap it when it exits
            return True


def _safe_reserve(drv: Driver, task) -> int:
    try:
        return drv.reserve(task)
    except (OSError, KeyError, ValueError):  # a repo config that has since been removed
        return drv.limit(task["profile"])


def make_handler(app: App, host: str, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", f"{host}:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "factory-web"

        def log_message(self, fmt, *args):  # quiet: the page polls every couple of seconds
            pass

        def _send(self, code: int, payload, ctype: str = "application/json") -> None:
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            self.wfile.write(data)

        def _guard(self) -> bool:
            if self.headers.get("Host") not in allowed_hosts:
                self._send(403, {"error": "This page only answers on the address it was started on."})
                return False
            return True

        def _handle(self, fn) -> None:
            try:
                fn()
            except FRIENDLY as e:
                self._send(400, {"error": str(e).strip("'\"") or "That did not work."})
            except Exception:  # noqa: BLE001 - detail goes to the server log, not to the person clicking
                traceback.print_exc()
                self._send(500, {"error": "Something went wrong. Try again; the details are in the server log."})

        def do_GET(self):  # noqa: N802
            if not self._guard():
                return
            path = self.path.split("?")[0]

            def go():
                if path == "/":
                    self._send(200, PAGE.read_text().replace("__TOKEN__", app.token), "text/html")
                elif path == "/api/state":
                    self._send(200, app.state())
                elif path.startswith("/api/ticket/"):
                    self._send(200, app.ticket(path.rsplit("/", 1)[1]))
                elif path.startswith("/api/logs/"):
                    self._send(200, {"text": app.logs(path.rsplit("/", 1)[1])})
                else:
                    self._send(404, {"error": "Not found."})

            self._handle(go)

        def do_POST(self):  # noqa: N802
            if not self._guard():
                return
            if not secrets.compare_digest(self.headers.get("X-Factory-Token", ""), app.token):
                self._send(403, {"error": "This page is out of date. Reload it and try again."})
                return

            def go():
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    raise ValueError("That is too large to send.")
                body = json.loads(self.rfile.read(n) or b"{}")
                parts = self.path.split("?")[0].strip("/").split("/")
                action = parts[1] if len(parts) > 1 else ""
                tid = parts[2] if len(parts) > 2 else ""
                extra = {}
                if action == "submit":
                    extra["ticket"], msg = app.submit(body)
                elif action == "approve":
                    msg = app.approve(tid)
                elif action == "pr":
                    msg = app.set_pr(tid, str(body.get("url", "")))
                elif action == "reject":
                    msg = app.reject(tid, str(body.get("reason", "")))
                elif action == "revise":
                    msg = app.revise(tid, str(body.get("feedback", "")))
                elif action == "driver":
                    msg = "Driver started." if app.start_driver() else "A driver is already running."
                else:
                    self._send(404, {"error": "Not found."})
                    return
                self._send(200, {"message": msg, **extra})

            self._handle(go)

    return Handler


def serve(host: str, port: int) -> int:
    app = App()
    app.monitor.start()
    server = ThreadingHTTPServer((host, port), make_handler(app, host, port))
    print(f"factory web: http://{host}:{port}  (state: {STATE_ROOT})", flush=True)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: this page can start work and is reachable from the network", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.monitor.stop()
        server.server_close()
    return 0
