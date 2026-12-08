import json
import tempfile
import unittest
from pathlib import Path

from factory import report

AGENT = {
    "approach": "a",
    "decisions": [],
    "deviations": [],
    "not_done": [],
    "risks": [],
    "files_changed": ["calc.py", "test_mul.py"],
    "tests_added": True,
}
CHECKS_OK = [{"cmd": "pytest", "exit": 0, "output": "", "seconds": 1.0}]


def verdict(*results):
    return {"criteria": [{"n": i, "result": r, "evidence": "e"} for i, r in enumerate(results, 1)]}


def levels(items):
    return [lvl for lvl, _ in items]


class TestLoaders(unittest.TestCase):
    def write(self, data):
        d = tempfile.mkdtemp()
        p = Path(d) / "x.json"
        p.write_text(json.dumps(data))
        return p

    def test_agent_report_requires_every_field(self):
        bad = dict(AGENT)
        del bad["risks"]
        with self.assertRaisesRegex(ValueError, "risks"):
            report.load_agent_report(self.write(bad))

    def test_agent_report_missing_file(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            report.load_agent_report(Path("/nonexistent/report.json"))

    def test_verdict_must_cover_every_criterion(self):
        with self.assertRaisesRegex(ValueError, r"\[2\]"):
            report.load_verdict(self.write(verdict("pass")), 2)

    def test_verdict_rejects_unknown_result(self):
        with self.assertRaisesRegex(ValueError, "result"):
            report.load_verdict(self.write(verdict("maybe")), 1)

    def test_verdict_rejects_out_of_range_criterion(self):
        with self.assertRaisesRegex(ValueError, "not in the spec"):
            report.load_verdict(self.write({"criteria": [{"n": 3, "result": "pass", "evidence": ""}]}), 2)


class TestCrossChecks(unittest.TestCase):
    def run_checks(self, **kw):
        args = dict(
            diff_files=["calc.py", "test_mul.py"],
            agent=AGENT,
            verdict=verdict("pass", "pass"),
            n_criteria=2,
            notes=[],
            checks=CHECKS_OK,
        )
        args.update(kw)
        return report.cross_checks(**args)

    def test_all_good(self):
        self.assertEqual(set(levels(self.run_checks())), {"ok"})

    def test_claimed_tests_but_none_in_diff(self):
        texts = [t for lvl, t in self.run_checks(diff_files=["calc.py"]) if lvl == "warn"]
        self.assertTrue(any("not in the diff: test_mul.py" in t for t in texts))
        self.assertTrue(any("no test files" in t for t in texts))

    def test_unreported_file_flagged(self):
        texts = [t for _, t in self.run_checks(diff_files=["calc.py", "test_mul.py", "secrets.py"])]
        self.assertTrue(any("did not report: secrets.py" in t for t in texts))

    def test_blocked_criterion_is_not_verified(self):
        texts = [t for lvl, t in self.run_checks(verdict=verdict("pass", "blocked")) if lvl == "warn"]
        self.assertIn("criteria NOT VERIFIED: 2", texts)

    def test_missing_verdict_is_a_failure_not_a_pass(self):
        self.assertIn("fail", levels(self.run_checks(verdict=None)))

    def test_failing_driver_check_is_a_failure(self):
        bad = [{"cmd": "pytest", "exit": 1, "output": "", "seconds": 1.0}]
        self.assertIn("fail", levels(self.run_checks(checks=bad)))

    def test_auto_commit_flagged(self):
        texts = [t for lvl, t in self.run_checks(notes=["auto_commit"]) if lvl == "warn"]
        self.assertTrue(any("uncommitted" in t for t in texts))


class TestTestPaths(unittest.TestCase):
    def test_recognises_common_layouts(self):
        for p in ["test_x.py", "x_test.py", "a/tests/b.py", "web/x.test.ts", "web/x.spec.tsx", "src/__tests__/y.js"]:
            self.assertTrue(report.is_test_path(p), p)
        for p in ["calc.py", "contest.py", "latest/x.py"]:
            self.assertFalse(report.is_test_path(p), p)


if __name__ == "__main__":
    unittest.main()
