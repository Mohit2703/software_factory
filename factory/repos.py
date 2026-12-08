"""Per-repo configuration: config/repos/<name>.json (+ the Dockerfile it names).

A repo config gives a repository its own worker image (dependencies installed from its
lockfiles at build time), setup commands, environment, service containers (Postgres and so on),
prompt notes and extra checks. A repo without one runs on the generic worker image.

The image tag is a hash of the lockfiles at the ticket's base commit, the Dockerfile and the
base image, so a dependency change on the base branch asks for a new image instead of quietly
running on stale dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import gitops
from .config import CODE_ROOT

REPOS_DIR = Path(os.environ.get("FACTORY_REPOS_DIR") or CODE_ROOT / "config" / "repos")  # tests point this elsewhere


class RepoConfigError(ValueError):
    pass


@dataclass
class Service:
    name: str
    image: str
    port: int
    memory: str
    env: dict[str, str] = field(default_factory=dict)
    ready: list[str] | None = None


@dataclass
class RepoConfig:
    name: str
    match: list[str]
    dockerfile: Path | None = None
    lockfiles: list[str] = field(default_factory=list)
    build_secrets: dict[str, dict] = field(default_factory=dict)
    base: str | None = None
    setup: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    extra_domains: list[str] = field(default_factory=list)
    services: list[Service] = field(default_factory=list)
    service_stages: list[str] = field(default_factory=list)
    prompt_notes: str = ""
    checks: list[str] = field(default_factory=list)
    notes: str = ""  # for people: why the config is the way it is

    def services_for(self, stage: str) -> list[Service]:
        return self.services if stage in self.service_stages else []


KNOWN = {f for f in RepoConfig.__dataclass_fields__ if f != "name"}


def load(name: str) -> RepoConfig:
    path = REPOS_DIR / f"{name}.json"
    if not path.exists():
        raise RepoConfigError(f"no repo config {path}")
    raw = json.loads(path.read_text())
    unknown = set(raw) - KNOWN
    if unknown:
        raise RepoConfigError(f"{path.name}: unknown keys {sorted(unknown)}")
    if not raw.get("match"):
        raise RepoConfigError(f"{path.name}: 'match' is required")
    services = [Service(**s) for s in raw.pop("services", [])]
    names = [s.name for s in services]
    if len(set(names)) != len(names):
        raise RepoConfigError(f"{path.name}: service names must be unique")
    dockerfile = raw.pop("dockerfile", None)
    cfg = RepoConfig(name=name, services=services, dockerfile=REPOS_DIR / dockerfile if dockerfile else None, **raw)
    if cfg.dockerfile and not cfg.dockerfile.exists():
        raise RepoConfigError(f"{path.name}: dockerfile {cfg.dockerfile} not found")
    if cfg.dockerfile and not cfg.lockfiles:
        raise RepoConfigError(f"{path.name}: a dockerfile needs 'lockfiles' (they decide the image tag)")
    return cfg


def all_names() -> list[str]:
    return sorted(p.stem for p in REPOS_DIR.glob("*.json")) if REPOS_DIR.exists() else []


def _normalise(url: str) -> str:
    url = url.strip().removesuffix(".git").lower()
    for prefix in ("https://", "http://", "ssh://", "git@"):
        url = url.removeprefix(prefix)
    return url.replace("github.com:", "github.com/")


def find(repo: Path) -> RepoConfig | None:
    """The config whose 'match' names this repo's origin URL; None if it has no origin or no config."""
    if not gitops.has_remote(repo):
        return None
    origin = _normalise(gitops.git("remote", "get-url", "origin", cwd=repo))
    hits = [n for n in all_names() if any(_normalise(m) == origin for m in load(n).match)]
    if len(hits) > 1:
        raise RepoConfigError(f"several repo configs match {origin}: {hits}")
    return load(hits[0]) if hits else None


def _show(repo: Path, sha: str, path: str) -> bytes | None:
    p = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=repo, capture_output=True)
    return p.stdout if p.returncode == 0 else None


def image_tag(cfg: RepoConfig, repo: Path, sha: str, base_image: str) -> str | None:
    """factory-<name>:<hash of lockfiles at sha + Dockerfile + base image>; None without a dockerfile."""
    if cfg.dockerfile is None:
        return None
    h = hashlib.sha256()
    h.update(base_image.encode() + b"\0" + cfg.dockerfile.read_bytes() + b"\0")
    for path in cfg.lockfiles:
        content = _show(repo, sha, path)
        h.update(path.encode() + b"\0" + (b"<missing>" if content is None else content) + b"\0")
    return f"factory-{cfg.name.lower()}:{h.hexdigest()[:12]}"


def image_exists(tag: str) -> bool:
    return subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0


def _secret_value(sid: str, spec: dict) -> str:
    if "env" in spec:
        value = os.environ.get(spec["env"], "")
        if not value:
            raise RepoConfigError(f"build secret {sid}: environment variable {spec['env']} is not set")
        return value
    if "command" in spec:
        p = subprocess.run(spec["command"], capture_output=True, text=True)
        if p.returncode or not p.stdout.strip():
            raise RepoConfigError(f"build secret {sid}: `{' '.join(spec['command'])}` failed: {p.stderr.strip()}")
        return p.stdout.strip()
    raise RepoConfigError(f"build secret {sid}: give 'env' or 'command'")


def build_image(cfg: RepoConfig, repo: Path, ref: str, base_image: str) -> str:
    """Build the repo image from the lockfiles at ref. Secrets reach docker by env var name only."""
    if cfg.dockerfile is None:
        raise RepoConfigError(f"repo config {cfg.name} has no dockerfile")
    sha = gitops.resolve(repo, ref)
    tag = image_tag(cfg, repo, sha, base_image)
    env = dict(os.environ)
    secret_args: list[str] = []
    for sid, spec in cfg.build_secrets.items():
        var = f"FACTORY_BUILD_SECRET_{sid.upper()}"
        env[var] = _secret_value(sid, spec)
        secret_args += ["--secret", f"id={sid},env={var}"]
    with tempfile.TemporaryDirectory(prefix="factory-image-") as ctx:
        deps = Path(ctx) / "deps"
        for path in cfg.lockfiles:
            content = _show(repo, sha, path)
            if content is None:
                raise RepoConfigError(f"{path} does not exist at {ref} ({sha[:7]})")
            (deps / path).parent.mkdir(parents=True, exist_ok=True)
            (deps / path).write_bytes(content)
        shutil.copy(cfg.dockerfile, Path(ctx) / "Dockerfile")
        cmd = [
            "docker",
            "build",
            "--build-arg",
            f"BASE={base_image}",
            *secret_args,
            "--label",
            "factory=1",
            "--label",
            f"factory.repo={cfg.name}",
            "--label",
            f"factory.lock_sha={sha}",
            "-t",
            tag,
            ctx,
        ]
        if subprocess.run(cmd, env=env).returncode:
            raise RepoConfigError(f"docker build of {tag} failed (see the output above)")
    return tag
