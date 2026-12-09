import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, db, publish
from factory.driver import Driver


class TestPublishHelpers(unittest.TestCase):
    def test_base_branch_drops_the_remote(self):
        self.assertEqual(publish.base_branch("origin/staging"), "staging")
        self.assertEqual(publish.base_branch("main"), "main")

    def test_title_gets_the_ticket_id_once(self):
        self.assertEqual(publish.pr_title("ENG-1", "Add mul"), "Add mul (ENG-1)")
        self.assertEqual(publish.pr_title("ENG-1", "feat: add mul (ENG-1)"), "feat: add mul (ENG-1)")

    def test_no_origin_is_a_clean_error(self):
        with mock.patch("factory.publish.gitops.has_remote", return_value=False):
            with self.assertRaisesRegex(publish.PublishError, "no `origin`"):
                publish.publish("/r", "b", "origin/staging", "T-1", "t", Path("r.md"), True)

    def test_pushes_opens_and_queues_in_order(self):
        calls = []

        def run(cmd, cwd):
            calls.append(cmd[:3])
            return "https://github.com/o/r/pull/9"

        with (
            mock.patch("factory.publish.gitops.has_remote", return_value=True),
            mock.patch("factory.publish._run", side_effect=run),
            mock.patch("factory.publish.subprocess.run") as view,
        ):
            view.return_value.stdout = ""  # no PR exists yet
            out = publish.publish("/r", "factory/t-1", "origin/staging", "T-1", "t", Path("r.md"), True)
        self.assertEqual([c[:2] for c in calls], [["git", "push"], ["gh", "pr"], ["gh", "pr"]])
        self.assertEqual(calls[2][2], "merge")
        self.assertEqual(out, {"url": "https://github.com/o/r/pull/9", "queued": True, "created": True})

    def test_existing_pr_is_reused_not_duplicated(self):
        calls = []
        with (
            mock.patch("factory.publish.gitops.has_remote", return_value=True),
            mock.patch("factory.publish._run", side_effect=lambda cmd, cwd: calls.append(cmd) or ""),
            mock.patch("factory.publish.subprocess.run") as view,
        ):
            view.return_value.stdout = "https://github.com/o/r/pull/3\n"
            out = publish.publish("/r", "b", "origin/staging", "T-1", "t", Path("r.md"), False)
        self.assertFalse(any(c[:3] == ["gh", "pr", "create"] for c in calls))
        self.assertEqual(out, {"url": "https://github.com/o/r/pull/3", "queued": False, "created": False})


class TestApprovePublishes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.connect(Path(tmp.name) / "f.db")
        self.addCleanup(self.conn.close)

    def drv(self, **cfg):
        return Driver(self.conn, {**config.load(), **cfg}, out=io.StringIO())

    def ticket(self, agent="claude"):
        self.conn.execute(
            "INSERT INTO tickets (id, title, repo, base_ref, base_sha, branch, agent, state, created_at, updated_at)"
            " VALUES ('A-1', 'T', '/r', 'origin/staging', 'abc', 'factory/a-1', ?, 'gate2', 1, 1)",
            (agent,),
        )

    def approve(self, d):
        with mock.patch.object(d, "cleanup_ticket"):
            return d.approve("A-1")

    def test_off_means_manual_instructions_only(self):
        self.ticket()
        with mock.patch("factory.driver.publishmod.publish") as pub:
            msg = self.approve(self.drv(open_pr=False))
        pub.assert_not_called()
        self.assertIn("gh pr create", msg)

    def test_fake_agent_never_publishes(self):
        self.ticket("fake")
        with mock.patch("factory.driver.publishmod.publish") as pub:
            self.approve(self.drv(open_pr=True, enqueue_pr=True))
        pub.assert_not_called()

    def test_on_records_the_pr_link(self):
        self.ticket()
        d = self.drv(open_pr=True, enqueue_pr=True)
        with mock.patch(
            "factory.driver.publishmod.publish", return_value={"url": "https://x/pull/1", "queued": True}
        ) as pub:
            msg = self.approve(d)
        self.assertTrue(pub.call_args.kwargs["enqueue"])
        self.assertIn("merge queue", msg)
        self.assertEqual(d.ticket("A-1")["pr_url"], "https://x/pull/1")
        self.assertEqual(d.ticket("A-1")["state"], "approved")

    def test_failure_leaves_the_ticket_approved_with_a_way_forward(self):
        self.ticket()
        d = self.drv(open_pr=True)
        with mock.patch("factory.driver.publishmod.publish", side_effect=publish.PublishError("no auth")):
            msg = self.approve(d)
        self.assertEqual(d.ticket("A-1")["state"], "approved")
        self.assertIsNone(d.ticket("A-1")["pr_url"])
        self.assertIn("no auth", msg)
        self.assertIn("gh pr create", msg)
