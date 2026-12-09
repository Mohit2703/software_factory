import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, db, prompts
from factory.driver import Driver, mcp_config

LINEAR = {"url": "https://mcp.linear.app/mcp", "env": "TEST_LINEAR_KEY", "stages": ["spec", "build"]}


class TestMcp(unittest.TestCase):
    def drv(self, servers):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = db.connect(Path(tmp.name) / "f.db")
        self.addCleanup(conn.close)
        return Driver(conn, {**config.load(), "mcp_servers": servers}, out=io.StringIO())

    def test_only_listed_stages_with_a_token_on_the_host(self):
        d = self.drv({"linear": LINEAR})
        with mock.patch.dict(os.environ, {"TEST_LINEAR_KEY": "k"}):
            self.assertEqual(list(d.mcp_servers("build")), ["linear"])
            self.assertEqual(d.mcp_servers("verify"), {})  # the independent verifier gets no tools
            self.assertEqual(d.mcp_servers("check"), {})
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("TEST_LINEAR_KEY", None)
            self.assertEqual(d.mcp_servers("build"), {})  # no token: skipped, not half-configured

    def test_nothing_configured_means_nothing_granted(self):
        self.assertEqual(self.drv({}).mcp_servers("build"), {})

    def test_config_file_holds_a_reference_never_the_token(self):
        text = str(mcp_config({"linear": LINEAR}))
        self.assertIn("${TEST_LINEAR_KEY}", text)
        self.assertIn("https://mcp.linear.app/mcp", text)

    def test_prompt_names_the_servers(self):
        self.assertIn("linear", prompts.tools_block(["linear"]))
        self.assertEqual(prompts.tools_block([]), "")


class TestTokenFile(unittest.TestCase):
    def test_token_file_is_used_only_when_private(self):
        d = Path(tempfile.mkdtemp())
        f = d / "demo-token"
        f.write_text("tok\n")
        var = "TEST_DEMO_TOKEN_X"
        from factory import driver

        with mock.patch.object(driver, "TOKEN_FILE", d / "claude-oauth-token"):
            os.environ.pop(var, None)
            f.chmod(0o644)
            driver._load_tool_token("demo", var)
            self.assertNotIn(var, os.environ)  # readable by others: refused
            f.chmod(0o600)
            driver._load_tool_token("demo", var)
            self.assertEqual(os.environ.pop(var), "tok")
