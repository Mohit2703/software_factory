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
