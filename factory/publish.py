"""After a ticket is approved: push its branch, open a (non-draft) PR, and put it in the merge queue.

Runs on the host with the user's own git and `gh` credentials, never inside a worker. Every step is
best-effort: a failure is reported and the ticket stays `approved` with its branch in the repo.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import gitops


class PublishError(RuntimeError):
    pass


def _run(cmd: list[str], cwd: Path | str) -> str:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=300)
    except FileNotFoundError:
        raise PublishError(f"`{cmd[0]}` is not installed") from None
    except subprocess.TimeoutExpired:
        raise PublishError(f"`{' '.join(cmd[:3])}` timed out") from None
    if p.returncode:
        raise PublishError(f"{' '.join(cmd[:4])}: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout.strip()


def base_branch(base_ref: str) -> str:
    """'origin/staging' -> 'staging' (the branch the PR targets)."""
    return base_ref.split("/", 1)[1] if base_ref.startswith("origin/") else base_ref


def pr_title(ticket_id: str, title: str) -> str:
    return title if ticket_id.lower() in title.lower() else f"{title} ({ticket_id})"


def publish(repo: str, branch: str, base_ref: str, ticket_id: str, title: str, body_file: Path, enqueue: bool) -> dict:
    """Returns {"url", "queued", "created"} (created: this call opened it). Raises PublishError on failure."""
    repo_path = Path(repo)
    if not gitops.has_remote(repo_path):
        raise PublishError("the repo has no `origin` remote to push to")
    _run(["git", "push", "-u", "origin", branch], repo_path)
    existing = subprocess.run(
        ["gh", "pr", "view", branch, "--json", "url", "-q", ".url"], cwd=repo_path, capture_output=True, text=True
    ).stdout.strip()
    created = not existing
    url = (
        existing
        or _run(
            [
                "gh",
                "pr",
                "create",
                "--head",
                branch,
                "--base",
                base_branch(base_ref),
                "--title",
                pr_title(ticket_id, title),
                "--body-file",
                str(body_file),
            ],
            repo_path,
        ).splitlines()[-1]
    )
    queued = False
    if enqueue:
        # In a repo with a merge queue this adds the PR to it; otherwise it turns on auto-merge. Either way
        # GitHub waits for the required checks, so nothing merges that CI has not passed.
        _run(["gh", "pr", "merge", url, "--auto", "--squash"], repo_path)
        queued = True
    return {"url": url, "queued": queued, "created": created}
