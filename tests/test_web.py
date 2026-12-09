import functools
import http.client
import io
import json
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from factory import config, db, web
from factory.driver import Driver
from factory.monitor import parse_docker_size, parse_drivers, parse_etime, parse_mem_usage


class TestParsers(unittest.TestCase):
    def test_docker_sizes(self):
        self.assertEqual(parse_docker_size("35.5MiB"), int(35.5 * 1024**2))
        self.assertEqual(parse_docker_size("2.5GiB"), int(2.5 * 1024**3))
        self.assertEqual(parse_docker_size("0B"), 0)
        self.assertEqual(parse_docker_size("1.5kB"), 1500)
        with self.assertRaises(ValueError):
            parse_docker_size("--")

    def test_mem_usage(self):
        self.assertEqual(parse_mem_usage("512MiB / 2.5GiB"), (512 * 1024**2, int(2.5 * 1024**3)))

    def test_etime(self):
        self.assertEqual(parse_etime("00:05"), 5)
        self.assertEqual(parse_etime("01:02:03"), 3723)
        self.assertEqual(parse_etime("2-01:00:00"), 2 * 86400 + 3600)

    def test_finds_only_driver_processes(self):
        ps = "\n".join(
            [
                "  100  20480 01:00:00 /usr/bin/python3 -m factory run --watch",
                "  101  10240 00:10 /bin/bash /Users/x/software_factory/bin/factory run",
                "  102   5000 00:10 python3 -m factory status",
                "  103   5000 00:10 vim factory run notes.txt",
                "  104   5000 00:10 python3 -m factory web",
                "  105  30000 00:10 python3 -m factory run",
            ]
        )
        found = parse_drivers(ps, exclude_pid=105)
        self.assertEqual([d["pid"] for d in found], [100, 101])
        self.assertEqual(found[0]["rss"], 20480 * 1024)
        self.assertEqual(found[0]["uptime"], 3600)


class WebCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        connect = functools.partial(db.connect, self.tmp / "f.db")
        for target in ("factory.web.db.connect",):
            p = mock.patch(target, connect)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch("factory.web.RUNS", self.tmp / "runs")
        p.start()
        self.addCleanup(p.stop)
        self.conn = connect()
        self.addCleanup(self.conn.close)
        self.drv = Driver(self.conn, config.load(), out=io.StringIO())

    def ticket(self, tid, state, spec_text=None):
        spec = None
        if spec_text is not None:
            spec = self.tmp / f"{tid}-spec.md"
            spec.write_text(spec_text)
        self.conn.execute(
            "INSERT INTO tickets (id, title, repo, base_ref, base_sha, branch, agent, spec_path, state,"
            " created_at, updated_at) VALUES (?, 'T', '/r', 'HEAD', 'abc1234', 'b', 'fake', ?, ?, 1, 1)",
            (tid, str(spec) if spec else None, state),
        )


class TestRevise(WebCase):
    def test_gate1_goes_back_to_spec_with_old_spec_and_feedback(self):
        self.ticket("A-1", "gate1", "OLD SPEC")
        self.drv.revise("A-1", "  add error handling ")
        self.assertEqual(self.drv.ticket("A-1")["state"], "spec")
        task = self.conn.execute("SELECT * FROM tasks WHERE ticket_id = 'A-1'").fetchone()
        self.assertEqual((task["stage"], task["state"], task["attempt"]), ("spec", "ready", 1))
        self.assertIn("OLD SPEC", task["feedback"])
        self.assertIn("add error handling", task["feedback"])

    def test_gate2_rebuilds_past_the_attempt_cap(self):
        self.ticket("A-2", "gate2", "SPEC")
        for n in (1, 2):
            self.conn.execute(
                "INSERT INTO tasks (id, ticket_id, stage, attempt, profile, state, run_dir, created_at)"
                f" VALUES ('A-2.build-{n}', 'A-2', 'build', {n}, 'standard', 'passed', '/x', {n})"
            )
        self.drv.revise("A-2", "rename the flag")
        new = self.conn.execute("SELECT * FROM tasks WHERE ticket_id='A-2' AND state='ready'").fetchone()
        self.assertEqual((new["stage"], new["attempt"]), ("build", 3))
        self.assertIn("rename the flag", new["feedback"])
        self.assertEqual(self.drv.ticket("A-2")["state"], "build")

    def test_refuses_when_not_waiting_on_you_or_no_feedback(self):
        self.ticket("A-3", "build", "SPEC")
        with self.assertRaises(ValueError):
            self.drv.revise("A-3", "x")
        self.ticket("A-4", "gate1", "SPEC")
        with self.assertRaises(ValueError):
            self.drv.revise("A-4", "   ")
        self.ticket("A-5", "needs_human")  # stuck before any spec existed
        with self.assertRaises(ValueError):
            self.drv.revise("A-5", "try again")


class TestServer(WebCase):
    def setUp(self):
        super().setUp()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.app = web.App()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), web.make_handler(self.app, "127.0.0.1", self.port))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, host=None, token=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host or f"127.0.0.1:{self.port}"}
        if token:
            headers["X-Factory-Token"] = self.app.token
        c.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = c.getresponse()
        data = r.read().decode()
        c.close()
        return r.status, data

    def test_page_carries_the_token_and_state_lists_tickets(self):
        self.ticket("A-1", "gate1", "SPEC")
        status, html = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.app.token, html)
        self.assertNotIn("__TOKEN__", html)
        status, body = self.call("GET", "/api/state")
        state = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual([t["id"] for t in state["tickets"]], ["A-1"])
        self.assertEqual(state["executors"], [])

    def test_ticket_detail_has_spec_and_tasks(self):
        self.ticket("A-1", "gate1", "SPEC TEXT")
        status, body = self.call("GET", "/api/ticket/A-1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["spec"], "SPEC TEXT")

    def test_foreign_host_is_refused(self):
        status, _ = self.call("GET", "/api/state", host="evil.example:80")
        self.assertEqual(status, 403)

    def test_post_needs_the_token(self):
        status, _ = self.call("POST", "/api/approve/A-1", {}, token=False)
        self.assertEqual(status, 403)

    def test_errors_are_plain_language(self):
        status, body = self.call("POST", "/api/approve/NOPE", {})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "no ticket NOPE")
        status, body = self.call("POST", "/api/reject/NOPE", {"reason": ""})
        self.assertEqual(status, 400)

    def test_task_without_ticket_id_or_title_gets_both(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "x",
            ],
            check=True,
        )
        body = {"repo": str(repo), "text": "Add a mul function\n\nWith tests.", "agent": "fake"}
        with mock.patch.object(web.App, "start_driver", return_value=False):
            _, first = self.call("POST", "/api/submit", body)
            _, second = self.call("POST", "/api/submit", {**body, "text": "Another one"})
        self.assertEqual(json.loads(first)["ticket"], "T-1")
        self.assertEqual(json.loads(second)["ticket"], "T-2")
        self.assertEqual(self.drv.ticket("T-1")["title"], "Add a mul function")
        status, body = self.call("POST", "/api/submit", {"repo": str(repo), "text": ""})
        self.assertEqual(status, 400)

    def test_empty_brief_with_a_linear_id_is_filled_in_from_linear(self):
        from factory import linear

        repo = self.tmp / "lrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        cmd = [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ]
        subprocess.run(cmd, check=True)
        issue = linear.Issue(
            "u", "ENG-7", "Fleet nav fix", "Hide dead links.", "mohit/eng-7-fleet-nav-fix", "https://l/7"
        )
        body = {"repo": str(repo), "ticket": "ENG-7", "text": "", "agent": "fake"}
        with (
            mock.patch.object(web.App, "start_driver", return_value=False),
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "fetch", return_value=issue),
        ):
            status, _ = self.call("POST", "/api/submit", body)
            self.assertEqual(status, 200)
            t = self.drv.ticket("ENG-7")
            self.assertEqual((t["title"], t["branch"]), ("Fleet nav fix", "mohit/eng-7-fleet-nav-fix"))
            self.assertIn("Hide dead links.", Path(t["brief_path"]).read_text())
            # an empty brief is still refused for a plain id, for a spec, and when there is no Linear key
            self.assertEqual(self.call("POST", "/api/submit", {**body, "ticket": "T-9"})[0], 400)
            self.assertEqual(self.call("POST", "/api/submit", {**body, "ticket": "ENG-8", "kind": "spec"})[0], 400)
        with mock.patch.object(linear, "token", return_value=None):
            self.assertEqual(self.call("POST", "/api/submit", {**body, "ticket": "ENG-9"})[0], 400)

    def test_a_note_that_is_not_a_spec_gets_a_plain_explanation(self):
        repo = self.tmp / "srepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        cmd = [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ]
        subprocess.run(cmd, check=True)
        body = {"repo": str(repo), "text": "refer to ENG-3477", "kind": "spec", "agent": "fake", "title": "t"}
        with mock.patch.object(web.App, "start_driver", return_value=False):
            status, out = self.call("POST", "/api/submit", body)
        self.assertEqual(status, 400)
        msg = json.loads(out)["error"]
        self.assertIn("Choose", msg)
        self.assertNotIn("##", msg.replace("'Acceptance criteria'", ""))  # no raw parser text

    def test_typed_note_and_linear_issue_are_combined_and_the_title_is_linears(self):
        from factory import linear

        repo = self.tmp / "crepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        cmd = [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ]
        subprocess.run(cmd, check=True)
        issue = linear.Issue("u", "ENG-7", "Fleet nav fix", "Hide dead links.", "mohit/eng-7-x", "https://l/7")
        body = {"repo": str(repo), "ticket": "ENG-7", "text": "refer to below linear issue", "agent": "fake"}
        with (
            mock.patch.object(web.App, "start_driver", return_value=False),
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "fetch", return_value=issue),
        ):
            self.assertEqual(self.call("POST", "/api/submit", body)[0], 200)
        t = self.drv.ticket("ENG-7")
        self.assertEqual(t["title"], "Fleet nav fix")
        brief = Path(t["brief_path"]).read_text()
        self.assertTrue(brief.startswith("refer to below linear issue"))
        self.assertIn("Hide dead links.", brief)

    def test_pr_link_is_set_shown_cleared_and_validated(self):
        self.ticket("A-1", "gate2", "SPEC")
        url = "https://github.com/org/repo/pull/7"
        self.assertEqual(self.call("POST", "/api/pr/A-1", {"url": url})[0], 200)
        self.assertEqual(json.loads(self.call("GET", "/api/ticket/A-1")[1])["pr_url"], url)
        self.assertEqual(json.loads(self.call("GET", "/api/state")[1])["tickets"][0]["pr_url"], url)
        for bad in ("javascript:alert(1)", "http://insecure/pr", "not a link", "https://a b"):
            self.assertEqual(self.call("POST", "/api/pr/A-1", {"url": bad})[0], 400, bad)
        self.assertEqual(self.call("POST", "/api/pr/A-1", {"url": ""})[0], 200)
        self.assertIsNone(self.drv.ticket("A-1")["pr_url"])
        self.assertEqual(self.call("POST", "/api/pr/NOPE", {"url": url})[0], 400)

    def test_submit_with_pr_link_and_a_bad_link_queues_nothing(self):
        repo = self.tmp / "repo2"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "x",
            ],
            check=True,
        )
        body = {"repo": str(repo), "text": "Do a thing", "agent": "fake"}
        with mock.patch.object(web.App, "start_driver", return_value=False):
            status, _ = self.call("POST", "/api/submit", {**body, "pr_url": "ftp://x"})
            self.assertEqual(status, 400)
            self.assertIsNone(self.drv.ticket("T-1"))
            url = "https://github.com/org/repo/pull/9"
            status, _ = self.call("POST", "/api/submit", {**body, "pr_url": url})
        self.assertEqual(status, 200)
        self.assertEqual(self.drv.ticket("T-1")["pr_url"], url)

    def test_revise_through_the_api(self):
        self.ticket("A-1", "gate1", "SPEC")
        with mock.patch.object(web.App, "start_driver", return_value=False):
            status, body = self.call("POST", "/api/revise/A-1", {"feedback": "tighter"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.drv.ticket("A-1")["state"], "spec")


if __name__ == "__main__":
    unittest.main()
