"""Tell the reviewers a PR is waiting: one Slack message that contains only the PR link.

Uses a Slack incoming webhook bound to the review channel, so it needs no OAuth scopes and posts
nothing else. The webhook URL is a secret: it comes from the SLACK_PR_REVIEW_WEBHOOK variable or from
an owner-only file at ~/.config/software-factory/slack-pr-review-webhook, never from the repo.
"""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

VAR = "SLACK_PR_REVIEW_WEBHOOK"
FILE = Path.home() / ".config" / "software-factory" / "slack-pr-review-webhook"


class NotifyError(RuntimeError):
    pass


def webhook_url() -> str | None:
    if os.environ.get(VAR):
        return os.environ[VAR].strip()
    if FILE.exists() and not FILE.stat().st_mode & 0o077:
        return FILE.read_text().strip() or None
    return None


def announce(pr_url: str) -> bool:
    """Post the bare PR link. False if no webhook is configured; raises NotifyError if Slack refuses it."""
    url = webhook_url()
    if not url:
        return False
    if not url.startswith("https://hooks.slack.com/"):
        raise NotifyError("the webhook is not a hooks.slack.com URL")
    req = urllib.request.Request(
        url, data=json.dumps({"text": pr_url}).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read().decode(errors="replace")
    except Exception as e:  # noqa: BLE001 - any network/HTTP failure is the same to the caller
        raise NotifyError(f"Slack did not accept the message ({type(e).__name__})") from None
    if body.strip() != "ok":
        raise NotifyError(f"Slack said: {body.strip()[:80]}")
    return True
