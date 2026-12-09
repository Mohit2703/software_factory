import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, db, linear
from factory.driver import Driver

ISSUE = linear.Issue(
    "uuid-1", "ENG-7", "Fleet nav fix", "Hide dead links.", "mohit/eng-7-fleet-nav-fix", "https://linear.app/x/ENG-7"
)


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestClient(unittest.TestCase):
    def test_which_ids_are_linear_issues(self):
        for ok in ("ENG-1234", "AB-1", "GTM2-77"):
            self.assertTrue(linear.is_issue_id(ok), ok)
        for no in ("T-1", "ok-1", "eng-12", "ENG-", "ENG-1a", "A-1", "NOPE"):
            self.assertFalse(linear.is_issue_id(no), no)

    def test_fetch_sends_the_key_unprefixed_and_parses(self):
        seen = {}

        def fake(req, timeout):
            seen["auth"] = req.headers["Authorization"]
            seen["vars"] = json.loads(req.data)["variables"]
            data = {
                "issue": {
                    "id": "u",
                    "identifier": "ENG-7",
                    "title": "T",
                    "description": None,
                    "branchName": "b",
                    "url": "https://l/7",
                }
            }
            return Resp(json.dumps({"data": data}).encode())

        with mock.patch.object(linear, "token", return_value="lin_api_k"), mock.patch("urllib.request.urlopen", fake):
            i = linear.fetch("ENG-7")
        self.assertEqual(seen, {"auth": "lin_api_k", "vars": {"id": "ENG-7"}})
        self.assertEqual((i.title, i.description, i.branch), ("T", "", "b"))

    def test_missing_issue_and_api_errors_are_linear_errors(self):
        with mock.patch.object(linear, "token", return_value="k"):
            with mock.patch("urllib.request.urlopen", lambda r, timeout: Resp(b'{"data": {"issue": null}}')):
                with self.assertRaisesRegex(linear.LinearError, "no Linear issue"):
                    linear.fetch("ENG-9")
            with mock.patch(
                "urllib.request.urlopen",
                lambda r, timeout: Resp(b'{"errors": [{"message": "Entity not found: Issue"}]}'),
            ):
                with self.assertRaisesRegex(linear.LinearError, "no Linear issue"):
                    linear.fetch("ENG-9")


class TestDriver(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()

        def run(*a):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.repo, check=True, capture_output=True
            )

        run("init", "-q")
        (self.repo / "a").write_text("x")
        run("add", "a")
        run("commit", "-qm", "c")
        self.conn = db.connect(self.tmp / "f.db")
        self.addCleanup(self.conn.close)
        p = mock.patch("factory.driver.RUNS", self.tmp / "runs")
        p.start()
        self.addCleanup(p.stop)

    def drv(self, **cfg):
        return Driver(self.conn, {**config.load(), "linear": True, **cfg}, out=io.StringIO())

    def test_submit_takes_title_branch_and_brief_from_the_issue(self):
        d = self.drv()
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "fetch", return_value=ISSUE),
        ):
            d.submit("ENG-7", str(self.repo), None, None, None, None, None, "fake", "none")
        t = d.ticket("ENG-7")
        self.assertEqual((t["title"], t["branch"]), ("Fleet nav fix", "mohit/eng-7-fleet-nav-fix"))
        brief = Path(t["brief_path"]).read_text()
        self.assertIn("Hide dead links.", brief)
        self.assertIn("https://linear.app/x/ENG-7", brief)

    def test_what_you_typed_wins_over_linear(self):
        d = self.drv()
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "fetch", return_value=ISSUE),
        ):
            d.submit("ENG-7", str(self.repo), "My title", None, "my/branch", None, None, "fake", "none")
        t = d.ticket("ENG-7")
        self.assertEqual((t["title"], t["branch"]), ("My title", "my/branch"))

    def test_a_plain_id_never_calls_linear(self):
        d = self.drv()
        with mock.patch.object(linear, "token", return_value="k"), mock.patch.object(linear, "fetch") as f:
            d.submit("T-1", str(self.repo), "t", None, None, None, "/dev/null", "fake", "none")
        f.assert_not_called()
        with self.assertRaisesRegex(ValueError, "title"):
            d.submit("T-2", str(self.repo), None, None, None, None, "/dev/null", "fake", "none")

    def test_unknown_issue_stops_the_submit_with_a_clear_message(self):
        d = self.drv()
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "fetch", side_effect=linear.LinearError("no Linear issue ENG-7")),
        ):
            with self.assertRaisesRegex(ValueError, "looks like a Linear issue"):
                d.submit("ENG-7", str(self.repo), None, None, None, None, None, "fake", "none")

    def publish(self, created=True, token="k"):
        self.conn.execute(
            "INSERT INTO tickets (id, title, repo, base_ref, base_sha, branch, agent, state, created_at, updated_at)"
            " VALUES ('ENG-7', 'Fleet nav fix', '/r', 'origin/staging', 'abc', 'b', 'claude', 'approved', 1, 1)"
        )
        (self.tmp / "runs" / "ENG-7").mkdir(parents=True)
        (self.tmp / "runs" / "ENG-7" / "report.md").write_text("REPORT")
        d = self.drv(open_pr=True, notify_slack=False)
        res = {"url": "https://github.com/o/r/pull/9", "queued": True, "created": created}
        with (
            mock.patch("factory.driver.publishmod.publish", return_value=res) as pub,
            mock.patch.object(linear, "token", return_value=token),
            mock.patch.object(linear, "comment") as com,
            mock.patch.object(linear, "set_state") as st,
        ):
            d.publish_ticket("ENG-7")
        self.states = st
        return pub, com

    def test_pr_body_closes_the_issue_and_the_pr_is_commented_on_it(self):
        pub, com = self.publish()
        body = pub.call_args.args[5]
        self.assertEqual(Path(body).read_text(), "Closes ENG-7\n\nREPORT")
        com.assert_called_once()
        self.assertEqual(com.call_args.args[0], "ENG-7")
        self.assertIn("https://github.com/o/r/pull/9", com.call_args.args[1])

    def test_no_second_comment_for_a_reused_pr_or_without_a_key(self):
        self.assertEqual(self.publish(created=False)[1].call_count, 0)

    def test_comment_failure_keeps_the_pr(self):
        self.conn.execute(
            "INSERT INTO tickets (id, title, repo, base_ref, base_sha, branch, agent, state, created_at, updated_at)"
            " VALUES ('ENG-8', 'T', '/r', 'origin/staging', 'abc', 'b', 'claude', 'approved', 1, 1)"
        )
        (self.tmp / "runs" / "ENG-8").mkdir(parents=True)
        (self.tmp / "runs" / "ENG-8" / "report.md").write_text("R")
        d = self.drv(open_pr=True, notify_slack=False)
        res = {"url": "https://github.com/o/r/pull/10", "queued": False, "created": True}
        with (
            mock.patch("factory.driver.publishmod.publish", return_value=res),
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "comment", side_effect=linear.LinearError("down")),
            mock.patch.object(linear, "set_state"),
        ):
            d.publish_ticket("ENG-8")
        self.assertEqual(d.ticket("ENG-8")["pr_url"], "https://github.com/o/r/pull/10")


class TestUpdatesAndCreation(TestDriver):
    def add(self, tid, agent="claude", state="build"):
        self.conn.execute(
            "INSERT INTO tickets (id, title, repo, base_ref, base_sha, branch, agent, state, created_at, updated_at)"
            " VALUES (?, 'T', '/r', 'origin/staging', 'abc', 'b', ?, ?, 1, 1)",
            (tid, agent, state),
        )

    def test_review_status_and_a_summary_with_the_pr_link(self):
        self.add("ENG-7", state="approved")
        run = self.tmp / "runs" / "ENG-7"
        run.mkdir(parents=True)
        (run / "report.md").write_text("x\n 8 files changed, 201 insertions(+), 3 deletions(-)\n")
        self.conn.execute(
            "INSERT INTO tasks (id, ticket_id, stage, attempt, profile, state, run_dir, failure_detail, created_at)"
            " VALUES ('ENG-7.verify-1', 'ENG-7', 'verify', 1, 'heavy', 'passed', '/x', '9/9 verified', 1)"
        )
        self.conn.execute(
            "INSERT INTO tasks (id, ticket_id, stage, attempt, profile, state, run_dir, created_at)"
            " VALUES ('ENG-7.build-1', 'ENG-7', 'build', 1, 'standard', 'passed', '/x', 1)"
        )
        d = self.drv(open_pr=True, notify_slack=False)
        res = {"url": "https://github.com/o/r/pull/9", "queued": True, "created": True}
        with (
            mock.patch("factory.driver.publishmod.publish", return_value=res),
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "comment") as com,
            mock.patch.object(linear, "set_state") as st,
        ):
            d.publish_ticket("ENG-7")
        st.assert_called_once_with("ENG-7", "In Review")
        text = com.call_args.args[1]
        self.assertIn("https://github.com/o/r/pull/9", text)
        self.assertIn("verification 9/9 verified", text)
        self.assertIn("8 files changed, 201 insertions(+), 3 deletions(-)", text)
        self.assertIn("1 build attempt", text)

    def test_started_stuck_and_rejected_reach_linear(self):
        self.add("ENG-7")
        d = self.drv()
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "comment") as com,
            mock.patch.object(linear, "set_state") as st,
        ):
            d.linear_note("ENG-7", state="started")
            st.assert_called_with("ENG-7", "In Progress")
            d.needs_human("ENG-7", "build failed twice")
            self.assertIn("needs a person: build failed twice", com.call_args.args[1])
            d.set_ticket("ENG-7", state="needs_human")
            d.reject("ENG-7", "wrong approach")
            self.assertIn("Rejected: wrong approach", com.call_args.args[1])

    def test_fake_agent_and_plain_ids_never_reach_linear(self):
        self.add("ENG-8", agent="fake")
        self.add("A-1")
        d = self.drv()
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "comment") as com,
            mock.patch.object(linear, "set_state") as st,
        ):
            for tid in ("ENG-8", "A-1"):
                d.linear_note(tid, "hi", "started")
        com.assert_not_called()
        st.assert_not_called()

    def test_a_missing_status_name_is_logged_and_the_comment_still_goes(self):
        self.add("ENG-7")
        d = self.drv()
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "comment") as com,
            mock.patch.object(linear, "set_state", side_effect=linear.LinearError("no status")),
        ):
            d.linear_note("ENG-7", "hello", "review")
        com.assert_called_once()

    def brief(self, text="Add a mul function\n\nWith tests."):
        p = self.tmp / "b.md"
        p.write_text(text)
        return str(p)

    def test_no_linear_issue_given_creates_one_and_the_ticket_takes_its_id(self):
        d = self.drv(linear_create=True, linear_team="ENG")
        made = linear.Issue("u", "ENG-55", "Add a mul function", "d", "mohit/eng-55-add-a-mul-function", "https://l/55")
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "create_issue", return_value=made) as create,
        ):
            tid = d.submit(
                "T-3", str(self.repo), "Add a mul function", None, None, None, self.brief(), "claude", "none"
            )
        self.assertEqual(tid, "ENG-55")
        self.assertEqual(create.call_args.args[0], "ENG")
        self.assertIn("With tests.", create.call_args.args[2])
        t = d.ticket("ENG-55")
        self.assertEqual((t["branch"], t["title"]), ("mohit/eng-55-add-a-mul-function", "Add a mul function"))
        self.assertIsNone(d.ticket("T-3"))

    def test_nothing_is_created_for_the_fake_agent_when_off_or_for_a_given_issue(self):
        with mock.patch.object(linear, "token", return_value="k"), mock.patch.object(linear, "create_issue") as create:
            self.drv(linear_create=True, linear_team="ENG").submit(
                "T-4", str(self.repo), "t", None, None, None, self.brief(), "fake", "none"
            )
            self.drv(linear_create=False, linear_team="ENG").submit(
                "T-5", str(self.repo), "t", None, None, None, self.brief(), "claude", "none"
            )
        create.assert_not_called()

    def test_an_issue_that_cannot_be_queued_is_cancelled(self):
        d = self.drv(linear_create=True, linear_team="ENG")
        made = linear.Issue("u", "ENG-56", "t", "d", "mohit/eng-56", "https://l/56")
        with (
            mock.patch.object(linear, "token", return_value="k"),
            mock.patch.object(linear, "create_issue", return_value=made),
            mock.patch.object(linear, "comment") as com,
            mock.patch.object(linear, "set_state") as st,
        ):
            with self.assertRaises(OSError):  # the repo path is bad: the submit fails after the issue was created
                d.submit("T-6", "/no/such/repo", "t", None, None, None, self.brief(), "claude", "none")
        st.assert_called_once_with("ENG-56", "Canceled")
        self.assertIn("cancelled", com.call_args.args[1])
