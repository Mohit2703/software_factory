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


def identity(repo: Path) -> tuple[str, str] | None:
    """The git author the user's own repo would commit as. Their commits, their name: GitHub (and Vercel,
    which refuses commits it cannot tie to a team member) only trust an identity linked to a real account."""
    out = []
    for key in ("user.name", "user.email"):
        p = subprocess.run(["git", "config", key], cwd=repo, capture_output=True, text=True)
        out.append(p.stdout.strip())
    return (out[0], out[1]) if all(out) else None


def identity_env(who: tuple[str, str] | None) -> dict[str, str]:
    if not who:
        return {}
    return {
        "GIT_AUTHOR_NAME": who[0],
        "GIT_AUTHOR_EMAIL": who[1],
        "GIT_COMMITTER_NAME": who[0],
        "GIT_COMMITTER_EMAIL": who[1],
    }


def commit_all(dest: Path, message: str, who: tuple[str, str] | None = None) -> None:
    git("-c", f"core.excludesFile={GIT_EXCLUDES}", "add", "-A", cwd=dest)
    ident = ["-c", f"user.name={who[0]}", "-c", f"user.email={who[1]}"] if who else DRIVER_IDENTITY
    git(*ident, "commit", "--quiet", "--no-verify", "-m", message, cwd=dest)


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


# ----- after the PR: used by `factory prune` -----


def has_remote(repo: Path, name: str = "origin") -> bool:
    return name in git("remote", cwd=repo).split()


def fetch(repo: Path, remote: str = "origin") -> None:
    git("fetch", "--quiet", "--prune", remote, cwd=repo)


def remote_head(repo: Path, remote: str = "origin") -> str | None:
    """origin/main (or whatever origin/HEAD points at), if the remote has told us."""
    p = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return p.stdout.strip() or None


def ref_sha(repo: Path, ref: str) -> str | None:
    p = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo, capture_output=True, text=True
    )
    return p.stdout.strip() or None


def is_ancestor(repo: Path, sha: str, target: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", sha, target], cwd=repo).returncode == 0


def squash_merged(repo: Path, sha: str, target: str) -> bool:
    """True if target already holds a commit with the same change as everything on sha since they split.

    GitHub's squash and rebase merges leave the branch tip out of target's history, so ancestry alone
    misses them. Build one commit with sha's tree on top of the merge base and ask `git cherry`
    whether target has an equivalent patch. The temporary commit is an unreferenced object; git gc
    removes it.
    """
    base = git("merge-base", target, sha, cwd=repo)
    tree = git("rev-parse", f"{sha}^{{tree}}", cwd=repo)
    if tree == git("rev-parse", f"{base}^{{tree}}", cwd=repo):
        return True  # nothing left that is not in target
    squashed = git(*DRIVER_IDENTITY, "commit-tree", tree, "-p", base, "-m", "factory prune probe", cwd=repo)
    return git("cherry", target, squashed, cwd=repo).startswith("-")


def rebase_merged(repo: Path, sha: str, target: str) -> bool:
    """True if every commit on sha since the split has an equivalent commit in target (a rebase merge)."""
    lines = git("cherry", target, sha, cwd=repo).splitlines()
    return bool(lines) and all(line.startswith("-") for line in lines)


def merged_into(repo: Path, sha: str, target: str) -> bool:
    """Merged by a merge commit, a squash, or a rebase."""
    return is_ancestor(repo, sha, target) or squash_merged(repo, sha, target) or rebase_merged(repo, sha, target)


def checked_out_branches(repo: Path) -> set[str]:
    out = git("worktree", "list", "--porcelain", cwd=repo)
    return {
        line.split(" ", 1)[1].removeprefix("refs/heads/") for line in out.splitlines() if line.startswith("branch ")
    }


def delete_branch(repo: Path, branch: str, expected_sha: str) -> None:
    """Delete only if the branch still points where we checked it; a commit added since keeps it."""
    git("update-ref", "-d", f"refs/heads/{branch}", expected_sha, cwd=repo)
