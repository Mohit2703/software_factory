"""Memory accounting. Docker limits are ceilings, not reservations, so the scheduler does the
reserving: a task launches only if its limit fits in what the running tasks leave free."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import TypeVar

T = TypeVar("T")
_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def parse_mem(value: str | int) -> int:
    """Docker-style sizes: '2560m', '4g', '512k', or plain bytes. Units are binary (m = MiB)."""
    if isinstance(value, int):
        return value
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([bkmg]?)b?\s*", str(value).lower())
    if not m:
        raise ValueError(f"not a memory size: {value!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2)])


def fmt_mem(n: int | None) -> str:
    if n is None:
        return "—"
    if n >= 1024**3:
        return f"{n / 1024**3:.1f} GiB"
    if n >= 1024**2:
        return f"{n / 1024**2:.0f} MiB"
    return f"{n / 1024:.0f} KiB"  # run folders after a fake-agent run are this small


def pick_launchable(
    ready: Sequence[T], running: Sequence[T], limit_of: Callable[[T], int], budget: int, slots: int
) -> tuple[list[T], list[T], tuple | None]:
    """Strict FIFO. Launch from the head of the queue while tasks fit; stop at the first that
    doesn't, so a big task is never starved by a stream of small ones behind it.

    Returns (to_launch, too_big, waiting). too_big tasks can never fit the budget and are taken
    out of the queue so they don't block it. waiting is None, ("slots",) or ("memory", task, used).
    """
    used = sum(limit_of(t) for t in running)
    count = len(running)
    launch: list[T] = []
    too_big: list[T] = []
    for task in ready:
        need = limit_of(task)
        if need > budget:
            too_big.append(task)
            continue
        if count >= slots:
            return launch, too_big, ("slots",)
        if used + need > budget:
            return launch, too_big, ("memory", task, used)
        launch.append(task)
        used += need
        count += 1
    return launch, too_big, None
