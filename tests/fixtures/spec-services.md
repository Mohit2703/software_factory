# Services fixture

## Acceptance criteria
1. `mul(a, b)` returns the product of a and b.
2. `mul(a, 0)` returns 0 for any a.

## Done when
```sh
python3 -m unittest -q test_mul
# The task's own service is reachable by name, through the firewall
exec 3<>/dev/tcp/$CACHE_HOST/6379 && printf 'PING\r\n' >&3 && timeout 3 head -c 7 <&3 | grep -q PONG
# ...and the internet still is not
! curl -sS -m 5 -o /dev/null https://example.com
```
