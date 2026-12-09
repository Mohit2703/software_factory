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


def container_name(task_id: str) -> str:
    return "factory-" + re.sub(r"[^A-Za-z0-9_.-]", "-", task_id)


def _labels(task_id: str) -> list[str]:
    # factory.state: prune never touches another state root's containers.
    # factory.task: a task's worker, services and network are found and removed together.
    return [
        "--label",
        "factory=1",
        "--label",
        f"factory.state={STATE_ROOT}",
        "--label",
        f"factory.task={task_id}",
    ]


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
        image: str | None = None,
        network: str | None = None,
    ) -> str:
        name = container_name(task_id)
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            *_labels(task_id),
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
        if network:
            cmd += ["--network", network]
        cmd += [image or self.image, mode]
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

    def start_services(self, task_id: str, services: list) -> str:
        """A private network for the task with its service containers on it, reachable by service name.

        Returns the network name. On any failure everything started so far is removed.
        """
        net = container_name(task_id) + "-net"
        self.stop_services(task_id)
        p = subprocess.run(["docker", "network", "create", *_labels(task_id), net], capture_output=True, text=True)
        if p.returncode:
            raise ExecutorError(f"docker network create failed: {p.stderr.strip()}")
        for svc in services:
            cmd = [
                "docker",
                "run",
                "-d",
                "--name",
                f"{container_name(task_id)}-{svc.name}",
                *_labels(task_id),
                "--network",
                net,
                "--network-alias",
                svc.name,
                f"--memory={svc.memory}",
                f"--memory-swap={svc.memory}",
            ]
            for k, v in svc.env.items():
                cmd += ["-e", f"{k}={v}"]
            p = subprocess.run([*cmd, svc.image], capture_output=True, text=True)
            if p.returncode:
                self.stop_services(task_id)
                raise ExecutorError(f"service {svc.name} ({svc.image}) did not start: {p.stderr.strip()}")
        return net

    def services_ready(self, task_id: str, services: list) -> list[str]:
        """Names of services whose readiness command does not pass yet."""
        waiting = []
        for svc in services:
            if svc.ready:
                p = subprocess.run(
                    ["docker", "exec", f"{container_name(task_id)}-{svc.name}", *svc.ready], capture_output=True
                )
                if p.returncode:
                    waiting.append(svc.name)
        return waiting

    def stop_services(self, task_id: str) -> None:
        """Remove the task's service containers and network (the worker is removed by remove())."""
        p = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=factory.task={task_id}"], capture_output=True, text=True
        )
        worker = container_name(task_id)
        ids = [i for i in p.stdout.split() if i]
        for cid in ids:
            name = (
                subprocess.run(["docker", "inspect", "--format", "{{.Name}}", cid], capture_output=True, text=True)
                .stdout.strip()
                .lstrip("/")
            )
            if name != worker:
                subprocess.run(["docker", "rm", "-f", cid], capture_output=True)
        subprocess.run(["docker", "network", "rm", worker + "-net"], capture_output=True)

    def networks(self) -> list[dict]:
        p = subprocess.run(
            ["docker", "network", "ls", "--filter", "label=factory=1", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
        )
        if p.returncode:
            raise ExecutorError(f"cannot list networks: {p.stderr.strip()}")
        out = []
        for line in p.stdout.splitlines():
            n = json.loads(line)
            labels = dict(kv.split("=", 1) for kv in n.get("Labels", "").split(",") if "=" in kv)
            out.append({"name": n["Name"], "state": labels.get("factory.state"), "task": labels.get("factory.task")})
        return out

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
            out.append(
                {
                    "name": c["Names"],
                    "running": c["State"] == "running",
                    "state": labels.get("factory.state"),
                    "task": labels.get("factory.task"),
                }
            )
        return out
