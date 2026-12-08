"""Git operations run by the driver on the host. Workers never touch the user's repo."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .config import GIT_EXCLUDES

WORK_BRANCH = "factory-work"
DRIVER_IDENTITY = ["-c", "user.name=factory-driver", "-c", "user.email=factory-driver@localhost"]


class GitError(RuntimeError):
    pass


def git(*args: str, cwd: Path | str | None = None) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode:
        raise GitError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()}")
    return p.stdout.strip()


def resolve(repo: Path, ref: str) -> str:
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repo)


def branch_exists(repo: Path, branch: str) -> bool:
    p = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo)
    return p.returncode == 0


def clone(repo: Path, dest: Path, sha: str) -> None:
    """A full, independent clone. --no-hardlinks so nothing in it shares an inode with the user's repo."""
    git("clone", "--quiet", "--no-checkout", "--no-hardlinks", str(repo), str(dest))
    git("checkout", "--quiet", "-B", WORK_BRANCH, sha, cwd=dest)
    git("remote", "remove", "origin", cwd=dest)  # nothing to push to, by design


def dirty(dest: Path) -> bool:
    return bool(git("-c", f"core.excludesFile={GIT_EXCLUDES}", "status", "--porcelain", cwd=dest))


def commit_all(dest: Path, message: str) -> None:
    git("-c", f"core.excludesFile={GIT_EXCLUDES}", "add", "-A", cwd=dest)
    git(*DRIVER_IDENTITY, "commit", "--quiet", "--no-verify", "-m", message, cwd=dest)


def head(dest: Path) -> str:
    return git("rev-parse", "HEAD", cwd=dest)


def collect(repo: Path, dest: Path, branch: str) -> None:
    """Bring the worker's commits into the user's repo on the ticket branch. The driver owns that branch."""
    git("fetch", "--quiet", str(dest), f"+HEAD:refs/heads/{branch}", cwd=repo)


def diff_names(repo: Path, base: str, head_sha: str) -> list[str]:
    out = git("diff", "--name-only", base, head_sha, cwd=repo)
    return [line for line in out.splitlines() if line]


def diff_stat(repo: Path, base: str, head_sha: str) -> str:
    p = subprocess.run(["git", "diff", "--stat=100", base, head_sha], cwd=repo, capture_output=True, text=True)
    if p.returncode:
        raise GitError(f"git diff --stat: {p.stderr.strip()}")
    return p.stdout.rstrip()  # keep the leading space git uses to align the first line
