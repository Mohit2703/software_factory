"""Repo configs: matching a clone to its config, validation, and image tags that follow the lockfiles."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import repos


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class RepoConfigs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dir = root / "repos"
        self.dir.mkdir()
        patcher = mock.patch.object(repos, "REPOS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = root / "clone"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "remote", "add", "origin", "git@github.com:Acme/Widget.git")
        (self.repo / "uv.lock").write_text("v1\n")
        (self.repo / "app.py").write_text("x = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "one")
        (self.dir / "widget.Dockerfile").write_text("ARG BASE\nFROM ${BASE}\n")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name="widget", **cfg):
        base = {
            "match": ["https://github.com/acme/widget"],
            "dockerfile": "widget.Dockerfile",
            "lockfiles": ["uv.lock"],
        }
        (self.dir / f"{name}.json").write_text(json.dumps({**base, **cfg}))

    def test_matches_ssh_origin_against_https_config(self):
        self.write()
        self.assertEqual(repos.find(self.repo).name, "widget")

    def test_no_match_no_config(self):
        self.write(match=["github.com/acme/other"])
        self.assertIsNone(repos.find(self.repo))

    def test_two_matches_is_an_error(self):
        self.write("a")
        self.write("b")
        with self.assertRaises(repos.RepoConfigError):
            repos.find(self.repo)

    def test_unknown_key_rejected(self):
        self.write(servics=[])
        with self.assertRaisesRegex(repos.RepoConfigError, "unknown keys"):
            repos.load("widget")

    def test_dockerfile_needs_lockfiles(self):
        self.write(lockfiles=[])
        with self.assertRaisesRegex(repos.RepoConfigError, "lockfiles"):
            repos.load("widget")

    def test_services_only_for_listed_stages(self):
        svc = {"name": "postgres", "image": "postgres:16", "port": 5432, "memory": "512m"}
        self.write(services=[svc], service_stages=["check"])
        rc = repos.load("widget")
        self.assertEqual([s.name for s in rc.services_for("check")], ["postgres"])
        self.assertEqual(rc.services_for("build"), [])

    def test_tag_follows_lockfiles_not_code(self):
        self.write()
        rc = repos.load("widget")
        first = repos.image_tag(rc, self.repo, git(self.repo, "rev-parse", "HEAD"), "base:1")
        (self.repo / "app.py").write_text("x = 2\n")
        git(self.repo, "commit", "-qam", "code only")
        self.assertEqual(repos.image_tag(rc, self.repo, git(self.repo, "rev-parse", "HEAD"), "base:1"), first)
        (self.repo / "uv.lock").write_text("v2\n")
        git(self.repo, "commit", "-qam", "dependency change")
        second = repos.image_tag(rc, self.repo, git(self.repo, "rev-parse", "HEAD"), "base:1")
        self.assertNotEqual(second, first)
        self.assertTrue(second.startswith("factory-widget:"))
        self.assertNotEqual(repos.image_tag(rc, self.repo, git(self.repo, "rev-parse", "HEAD"), "base:2"), second)

    def test_secret_from_unset_env_is_an_error(self):
        with mock.patch.dict("os.environ", {}, clear=True), self.assertRaisesRegex(repos.RepoConfigError, "not set"):
            repos._secret_value("npm_token", {"env": "NPM_TOKEN"})


if __name__ == "__main__":
    unittest.main()
