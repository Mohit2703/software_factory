"""LocalDocker executor. Other backends (remote Docker host, CI, sandbox) implement the same four calls."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .config import STATE_ROOT

SECURITY = [
    "--cap-drop=ALL",
    "--cap-add=NET_ADMIN",
    "--cap-add=NET_RAW",
    "--cap-add=SETUID",
    "--cap-add=SETGID",
    "--cap-add=SETPCAP",
    "--security-opt=no-new-privileges",
]


class ExecutorError(RuntimeError):
    pass


class LocalDocker:
    def __init__(self, image: str, profiles: dict):
        self.image = image
        self.profiles = profiles

    def capacity(self) -> int:
        """Total memory of the Docker host (on a Mac, the Docker VM), in bytes."""
        p = subprocess.run(["docker", "info", "--format", "{{.MemTotal}}"], capture_output=True, text=True)
        out = p.stdout.strip()
        if p.returncode or not out.isdigit():
            raise ExecutorError(f"cannot read Docker's memory: {(p.stderr or out).strip()}")
        return int(out)

    def _limits(self, profile: str) -> list[str]:
        p = self.profiles[profile]
        # memory == memory-swap: over the limit means killed (exit 137), never thrashing.
        return [
            f"--cpus={p['cpus']}",
            f"--memory={p['memory']}",
            f"--memory-swap={p['memory']}",
            f"--pids-limit={p['pids']}",
        ]

    def launch(
        self,
        task_id: str,
        profile: str,
        mode: str,
        workspace: Path,
        task_dir: Path,
        out_dir: Path,
        env: dict[str, str],
        pass_env: list[str],
    ) -> str:
        name = "factory-" + re.sub(r"[^A-Za-z0-9_.-]", "-", task_id)
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "factory=1",
            "--label",
            f"factory.state={STATE_ROOT}",  # so prune never touches another state root's containers
            *SECURITY,
            *self._limits(profile),
            "-v",
            f"{workspace}:/workspace",
            "-v",
            f"{task_dir}:/task:ro",
            "-v",
            f"{out_dir}:/out",
        ]
        for k, v in env.items():
            cmd += ["-e", f"{k}={v}"]
        for k in pass_env:  # by name only: the value never appears on a command line
            cmd += ["-e", k]
        cmd += [self.image, mode]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode:
            raise ExecutorError(f"docker run failed: {p.stderr.strip()}")
        return name

    def poll(self, name: str) -> tuple[int, bool] | None:
        """None while running; (exit_code, oom_killed) once it has stopped."""
        p = subprocess.run(["docker", "inspect", "--format", "{{json .State}}", name], capture_output=True, text=True)
        if p.returncode:
            raise ExecutorError(f"container {name} is gone: {p.stderr.strip()}")
        state = json.loads(p.stdout)
        if state.get("Running") or state.get("Status") in ("created", "restarting"):
            return None
        return int(state.get("ExitCode", -1)), bool(state.get("OOMKilled"))

    def save_logs(self, name: str, path: Path) -> None:
        with open(path, "w") as f:
            subprocess.run(["docker", "logs", name], stdout=f, stderr=subprocess.STDOUT)

    def remove(self, name: str) -> None:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)

    def containers(self) -> list[dict]:
        """Every factory container on this Docker host: name, running, and which state root launched it."""
        p = subprocess.run(
            ["docker", "ps", "-a", "--filter", "label=factory=1", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
        )
        if p.returncode:
            raise ExecutorError(f"cannot list containers: {p.stderr.strip()}")
        out = []
        for line in p.stdout.splitlines():
            c = json.loads(line)
            labels = dict(kv.split("=", 1) for kv in c.get("Labels", "").split(",") if "=" in kv)
            out.append({"name": c["Names"], "running": c["State"] == "running", "state": labels.get("factory.state")})
        return out
