#!/usr/bin/env bash
# Creates a tiny Python repo for end-to-end tests: calc.add with one unittest.
set -euo pipefail
dest=${1:?usage: make_fixture_repo.sh DEST}
mkdir -p "$dest" && cd "$dest"
git init -q -b main
printf 'def add(a, b):\n    return a + b\n' > calc.py
cat > test_calc.py <<'PY'
import unittest

from calc import add


class TestAdd(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
PY
git add -A
git -c user.name=fixture -c user.email=fixture@localhost commit -qm "calc with add"
