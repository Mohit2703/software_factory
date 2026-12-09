"""Live memory readings for the web page: Docker containers (executors) and driver processes.

Sampled in a background thread so a slow `docker stats` never makes the page wait.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

from .config import STATE_ROOT
from .executor import ExecutorError, LocalDocker

_UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
}


def parse_docker_size(text: str) -> int:
    """'35.5MiB' -> bytes. Docker stats prints binary units for memory, but accept decimal ones too."""
    m = re.fullmatch(r"\s*([\d.]+)\s*([A-Za-z]+)\s*", text)
    if not m or m.group(2).lower() not in _UNITS:
        raise ValueError(f"not a size: {text!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()])


def parse_mem_usage(text: str) -> tuple[int, int]:
    """'35.5MiB / 2.5GiB' -> (used, limit) in bytes."""
    used, _, limit = text.partition("/")
    return parse_docker_size(used), parse_docker_size(limit)


def parse_etime(text: str) -> int:
    """ps elapsed time '[[dd-]hh:]mm:ss' -> seconds."""
    days, _, rest = text.rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    return secs + (int(days) * 86400 if days else 0)


def parse_drivers(ps_output: str, exclude_pid: int | None = None) -> list[dict]:
    """Driver processes (`python -m factory run`, or bin/factory run) from `ps -axo pid=,rss=,etime=,command=`."""
    found = []
    for line in ps_output.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, rss_kib, etime, command = int(parts[0]), int(parts[1]), parts[2], parts[3]
        words = command.split()
        for i, w in enumerate(words[:-1]):
            is_factory = (w == "factory" and i > 0 and words[i - 1] == "-m") or w.endswith("/bin/factory")
            if is_factory and words[i + 1] == "run":
                if pid != exclude_pid:
                    found.append(
                        {"pid": pid, "rss": rss_kib * 1024, "uptime": parse_etime(etime), "command": command[:160]}
                    )
                break
    return found


def driver_processes() -> list[dict]:
    p = subprocess.run(["ps", "-axo", "pid=,rss=,etime=,command="], capture_output=True, text=True)
    return parse_drivers(p.stdout, exclude_pid=os.getpid()) if p.returncode == 0 else []


def self_rss() -> int | None:
    p = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True)
    return int(p.stdout.strip()) * 1024 if p.returncode == 0 and p.stdout.strip().isdigit() else None


class Monitor:
    """Keeps the latest Docker memory readings; read them with .snapshot()."""

    def __init__(self, interval: float = 3.0):
        self.interval = interval
        self._lock = threading.Lock()
        self._data: dict = {"error": "starting", "capacity": None, "containers": {}, "at": None}
        self._ex = LocalDocker("", {})
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="monitor")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._data)

    def _loop(self) -> None:
        capacity, capacity_at = None, 0.0
        while not self._stop.is_set():
            try:
                if capacity is None or time.time() - capacity_at > 60:
                    capacity, capacity_at = self._ex.capacity(), time.time()
                data = {"error": None, "capacity": capacity, "containers": self._read(), "at": time.time()}
            except (ExecutorError, OSError, ValueError) as e:
                capacity = None
                data = {"error": str(e), "capacity": None, "containers": {}, "at": time.time()}
            with self._lock:
                self._data = data
            self._stop.wait(self.interval)

    def _read(self) -> dict[str, dict]:
        """name -> {used, limit, task}, for this state root's running factory containers."""
        mine = [c for c in self._ex.containers() if c["running"] and c["state"] == str(STATE_ROOT)]
        if not mine:
            return {}
        p = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{json .}}", *[c["name"] for c in mine]],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if p.returncode:
            raise ExecutorError(f"docker stats failed: {p.stderr.strip()}")
        task_of = {c["name"]: c["task"] for c in mine}
        out = {}
        for line in p.stdout.splitlines():
            row = json.loads(line)
            try:
                used, limit = parse_mem_usage(row["MemUsage"])
            except (KeyError, ValueError):
                continue  # a container that just exited has no reading
            out[row["Name"]] = {"used": used, "limit": limit, "task": task_of.get(row["Name"])}
        return out
