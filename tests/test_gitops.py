"""Merge detection for `factory prune`, against real git repositories in a temp folder."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import gitops


def run(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class MergeDetection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        run(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("a\n")
        run(self.repo, "add", "a.txt")
        run(self.repo, "commit", "-qm", "base")
        run(self.repo, "checkout", "-qb", "factory/T")
        for i in (1, 2):
            (self.repo / f"f{i}.txt").write_text(f"{i}\n")
            run(self.repo, "add", f"f{i}.txt")
            run(self.repo, "commit", "-qm", f"work {i}")
        self.tip = run(self.repo, "rev-parse", "HEAD")
        run(self.repo, "checkout", "-q", "main")
        (self.repo / "other.txt").write_text("someone else's change\n")
        run(self.repo, "add", "other.txt")
        run(self.repo, "commit", "-qm", "unrelated work on main")

    def tearDown(self):
        self.tmp.cleanup()

    def merged(self):
        return gitops.merged_into(self.repo, self.tip, "main")

    def test_not_merged(self):
        self.assertFalse(self.merged())

    def test_merge_commit(self):
        run(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "factory/T")
        self.assertTrue(self.merged())

    def test_squash_merge(self):
        run(self.repo, "merge", "-q", "--squash", "factory/T")
        run(self.repo, "commit", "-qm", "squashed (#1)")
        self.assertTrue(self.merged())
        self.assertFalse(gitops.is_ancestor(self.repo, self.tip, "main"))  # ancestry alone would miss it

    def test_rebase_merge(self):
        run(self.repo, "cherry-pick", f"{self.tip}~1", self.tip)
        self.assertTrue(self.merged())

    def test_only_part_merged_is_not_merged(self):
        run(self.repo, "cherry-pick", f"{self.tip}~1")  # first commit only
        self.assertFalse(self.merged())

    def test_review_fixes_on_top_then_squashed(self):
        # The approved tip is older than what was merged: someone pushed fixes after Gate 2.
        run(self.repo, "checkout", "-q", "factory/T")
        (self.repo / "f1.txt").write_text("1, fixed in review\n")
        run(self.repo, "commit", "-qam", "review fix")
        pushed = run(self.repo, "rev-parse", "HEAD")
        run(self.repo, "checkout", "-q", "main")
        run(self.repo, "merge", "-q", "--squash", pushed)
        run(self.repo, "commit", "-qm", "squashed with fix (#1)")
        self.assertFalse(self.merged())  # the old tip alone does not match the squash
        self.assertTrue(gitops.is_ancestor(self.repo, self.tip, pushed))
        self.assertTrue(gitops.merged_into(self.repo, pushed, "main"))  # prune checks origin/<branch> this way

    def test_delete_branch_refuses_if_it_moved(self):
        run(self.repo, "branch", "-f", "factory/T", f"{self.tip}~1")
        with self.assertRaises(gitops.GitError):
            gitops.delete_branch(self.repo, "factory/T", self.tip)
        self.assertIsNotNone(gitops.ref_sha(self.repo, "refs/heads/factory/T"))

    def test_checked_out_branches(self):
        self.assertEqual(gitops.checked_out_branches(self.repo), {"main"})


if __name__ == "__main__":
    unittest.main()


class TestIdentity(unittest.TestCase):
    def test_reads_the_repos_own_author_and_exports_it(self):
        d = Path(tempfile.mkdtemp())
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        subprocess.run(["git", "config", "user.name", "Real Person"], cwd=d, check=True)
        subprocess.run(["git", "config", "user.email", "real@example.com"], cwd=d, check=True)
        who = gitops.identity(d)
        self.assertEqual(who, ("Real Person", "real@example.com"))
        env = gitops.identity_env(who)
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], "real@example.com")
        self.assertEqual(env["GIT_COMMITTER_EMAIL"], "real@example.com")
        self.assertEqual(gitops.identity_env(None), {})

    def test_driver_commit_uses_the_given_identity(self):
        d = Path(tempfile.mkdtemp())
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        (d / "a.txt").write_text("x")
        # a commit in progress (e.g. under a pre-commit hook) exports GIT_AUTHOR_*; they would mask the identity
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
        with mock.patch.dict(os.environ, env, clear=True):
            gitops.commit_all(d, "m", ("Real Person", "real@example.com"))
        out = subprocess.run(
            ["git", "log", "-1", "--format=%an <%ae> %cn <%ce>"], cwd=d, capture_output=True, text=True
        )
        self.assertEqual(out.stdout.strip(), "Real Person <real@example.com> Real Person <real@example.com>")
