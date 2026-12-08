#!/usr/bin/env bash
# Deterministic stand-in for Claude, for testing the driver end to end without model calls.
# Runs inside the worker container. Behaviour is chosen by the ticket id prefix:
#   ok          correct code + tests
#   verifyfail  attempt 1 passes its own weak test but breaks criterion 2; attempt 2 correct
#   fail        always wrong (a + b); the driver's checks fail every time
#   oom         on the standard profile, allocates past the memory limit; on heavy, correct
#   claims      correct code, but no test, nothing committed, and a report that overclaims
#   oomheavy    allocates past even the heavy limit: must stop at a human, not retry
#   oomsurvive  a child process is killed for memory, the agent carries on and finishes
set -euo pipefail
meta=/task/meta.json
ticket=$(jq -r .ticket "$meta"); stage=$(jq -r .stage "$meta")
attempt=$(jq -r .attempt "$meta"); profile=$(jq -r .profile "$meta")
scenario=${ticket%%-*}

done_json() { jq -n --arg r "$1" '{total_cost_usd: 0, num_turns: 0, is_error: false, result: $r}'; }

mul_correct() { printf '\n\ndef mul(a, b):\n    return a * b\n' >> calc.py; }
mul_plus()    { printf '\n\ndef mul(a, b):\n    return a + b\n' >> calc.py; }
mul_zerobug() { printf '\n\ndef mul(a, b):\n    if b == 0:\n        return 1\n    return a * b\n' >> calc.py; }
test_full() {
  cat > test_mul.py <<'PY'
import unittest

from calc import mul


class TestMul(unittest.TestCase):
    def test_product(self):
        self.assertEqual(mul(3, 4), 12)

    def test_zero(self):
        self.assertEqual(mul(5, 0), 0)
PY
}
test_weak() {
  cat > test_mul.py <<'PY'
import unittest

from calc import mul


class TestMul(unittest.TestCase):
    def test_product(self):
        self.assertEqual(mul(3, 4), 12)
PY
}
agent_report() {  # $1 files (JSON array)  $2 tests_added  $3 approach
  jq -n --argjson files "$1" --argjson tests "$2" --arg approach "$3" '{
    approach: $approach,
    decisions: ["Kept mul next to add in calc.py so the module stays flat"],
    deviations: [], not_done: [],
    risks: ["No type checks: mul(\"a\", 3) repeats the string instead of failing"],
    files_changed: $files, tests_added: $tests}' > /out/report.json
}
commit() { git add -A && git commit -qm "$1"; }

case "$stage" in
  spec)
    cat > /out/spec.md <<'MD'
# Add mul to calc

## Intent
calc.py can add but not multiply. Add `mul(a, b)` beside `add`.

## Non-goals
- No division, no input validation.

## Acceptance criteria
1. `mul(a, b)` returns the product of a and b.
2. `mul(a, 0)` returns 0 for any a.

## Done when
```sh
python3 -m unittest -q
```
MD
    done_json "wrote the spec" ;;

  build)
    case "$scenario" in
      ok)
        mul_correct; test_full; commit "Add mul with tests"
        agent_report '["calc.py","test_mul.py"]' true "Added mul to calc.py with a test per criterion." ;;
      verifyfail)
        if [[ "$attempt" -eq 1 ]]; then mul_zerobug; test_weak; else mul_correct; test_full; fi
        commit "Add mul (attempt $attempt)"
        agent_report '["calc.py","test_mul.py"]' true "Added mul to calc.py with tests." ;;
      fail)
        mul_plus; test_full; commit "Add mul"
        agent_report '["calc.py","test_mul.py"]' true "Added mul to calc.py with tests." ;;
      oom)
        if [[ "$profile" == "standard" ]]; then python3 -c "x = b'a' * (3 * 1024 ** 3)"; fi
        mul_correct; test_full; commit "Add mul with tests"
        agent_report '["calc.py","test_mul.py"]' true "Added mul to calc.py with a test per criterion." ;;
      claims)
        mul_correct   # no test, and nothing committed
        agent_report '["calc.py","test_mul.py"]' true "Added mul to calc.py and covered it with tests." ;;
      oomheavy)
        python3 -c "x = b'a' * (5 * 1024 ** 3)" ;;
      oomsurvive)
        if [[ "$profile" == "standard" ]]; then
          python3 -c "x = b'a' * (3 * 1024 ** 3)" || echo "a test process was killed; carrying on" >&2
        fi
        mul_correct; test_full; commit "Add mul with tests"
        agent_report '["calc.py","test_mul.py"]' true "Added mul to calc.py with a test per criterion." ;;
    esac
    done_json "build attempt $attempt" ;;

  verify)
    sleep 2   # long enough for verify tasks to compete for memory
    mkdir -p /out/evidence
    python3 - <<'PY'
import json
from calc import mul

def check(n, expr, expected):
    got = eval(expr, {"mul": mul})
    line = f"{expr} = {got!r} (expected {expected!r})"
    with open(f"/out/evidence/criterion-{n}.txt", "w") as f:
        f.write(line + "\n")
    return {"n": n, "result": "pass" if got == expected else "fail",
            "evidence": f"ran {line}; see criterion-{n}.txt"}

criteria = [check(1, "mul(3, 4)", 12), check(2, "mul(5, 0)", 0)]
json.dump({"criteria": criteria, "summary": "Called mul directly for each criterion."},
          open("/out/verdict.json", "w"), indent=2)
PY
    done_json "verified" ;;
esac
