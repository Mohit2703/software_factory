import unittest

from factory import spec

GOOD = """# T
## Acceptance criteria
1. first thing
   continued here
2. second thing
## Done when
```sh
# a comment
pytest -q

ruff check .
```
"""


class TestSpecParse(unittest.TestCase):
    def test_parses_criteria_and_commands(self):
        s = spec.parse(GOOD)
        self.assertEqual(s.criteria, ["first thing continued here", "second thing"])
        self.assertEqual(s.done_when, ["pytest -q", "ruff check ."])

    def test_rejects_missing_criteria_section(self):
        with self.assertRaisesRegex(spec.SpecError, "Acceptance criteria"):
            spec.parse("## Done when\n```sh\nx\n```\n")

    def test_rejects_misnumbered_criteria(self):
        with self.assertRaisesRegex(spec.SpecError, "numbered"):
            spec.parse("## Acceptance criteria\n1. a\n3. b\n## Done when\n```sh\nx\n```\n")

    def test_rejects_done_when_without_code_block(self):
        with self.assertRaisesRegex(spec.SpecError, "fenced"):
            spec.parse("## Acceptance criteria\n1. a\n## Done when\npytest\n")

    def test_rejects_empty_code_block(self):
        with self.assertRaisesRegex(spec.SpecError, "no commands"):
            spec.parse("## Acceptance criteria\n1. a\n## Done when\n```sh\n# only a comment\n```\n")


if __name__ == "__main__":
    unittest.main()
