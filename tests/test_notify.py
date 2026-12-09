import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, db, notify
from factory.driver import Driver

HOOK = "https://hooks.slack.com/services/T0/B0/xyz"


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestAnnounce(unittest.TestCase):
    def test_posts_only_the_link(self):
        sent = {}

        def fake(req, timeout):
            sent["body"] = json.loads(req.data)
            sent["url"] = req.full_url
            return FakeResp(b"ok")

        with mock.patch.dict(os.environ, {notify.VAR: HOOK}), mock.patch("urllib.request.urlopen", fake):
            self.assertTrue(notify.announce("https://github.com/o/r/pull/9"))
        self.assertEqual(sent["body"], {"text": "https://github.com/o/r/pull/9"})
        self.assertEqual(sent["url"], HOOK)

    def test_no_webhook_is_not_an_error(self):
        with mock.patch.dict(os.environ, clear=False), mock.patch.object(notify, "FILE", Path("/nonexistent")):
            os.environ.pop(notify.VAR, None)
            self.assertFalse(notify.announce("https://x/pull/1"))

    def test_refuses_a_non_slack_url_and_a_slack_error(self):
        with mock.patch.dict(os.environ, {notify.VAR: "https://evil.example/x"}):
            with self.assertRaises(notify.NotifyError):
                notify.announce("https://x/pull/1")
        with (
            mock.patch.dict(os.environ, {notify.VAR: HOOK}),
            mock.patch("urllib.request.urlopen", lambda r, timeout: FakeResp(b"no_service")),
        ):
            with self.assertRaisesRegex(notify.NotifyError, "no_service"):
                notify.announce("https://x/pull/1")

    def test_group_readable_webhook_file_is_ignored(self):
        f = Path(tempfile.mkdtemp()) / "hook"
        f.write_text(HOOK)
        with mock.patch.dict(os.environ, clear=False), mock.patch.object(notify, "FILE", f):
            os.environ.pop(notify.VAR, None)
            f.chmod(0o644)
            self.assertIsNone(notify.webhook_url())
            f.chmod(0o600)
            self.assertEqual(notify.webhook_url(), HOOK)


class TestDriverNotifies(unittest.TestCase):
    def run_publish(self, created, notify_slack=True, announce=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = db.connect(Path(tmp.name) / "f.db")
        self.addCleanup(conn.close)
        conn.execute(
            "INSERT INTO tickets (id, title, repo, base_ref, base_sha, branch, agent, state, created_at, updated_at)"
            " VALUES ('A-1', 'T', '/r', 'origin/staging', 'abc', 'b', 'claude', 'approved', 1, 1)"
        )
        d = Driver(conn, {**config.load(), "open_pr": True, "notify_slack": notify_slack}, out=io.StringIO())
        res = {"url": "https://github.com/o/r/pull/9", "queued": True, "created": created}
        with (
            mock.patch("factory.driver.publishmod.publish", return_value=res),
            mock.patch("factory.driver.notify.announce", announce or mock.Mock(return_value=True)) as ann,
        ):
            d.publish_ticket("A-1")
        return ann, d

    def test_announces_a_new_pr_once(self):
        ann, _ = self.run_publish(created=True)
        ann.assert_called_once_with("https://github.com/o/r/pull/9")

    def test_stays_quiet_for_a_reused_pr_or_when_off(self):
        ann, _ = self.run_publish(created=False)
        ann.assert_not_called()
        ann, _ = self.run_publish(created=True, notify_slack=False)
        ann.assert_not_called()

    def test_a_failed_notification_keeps_the_pr(self):
        ann, d = self.run_publish(created=True, announce=mock.Mock(side_effect=notify.NotifyError("boom")))
        self.assertEqual(d.ticket("A-1")["pr_url"], "https://github.com/o/r/pull/9")
