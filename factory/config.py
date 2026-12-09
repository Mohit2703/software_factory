from __future__ import annotations

import json
import os
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
STATE_ROOT = Path(os.environ.get("FACTORY_STATE") or CODE_ROOT).resolve()
RUNS = STATE_ROOT / "runs"
DB_PATH = STATE_ROOT / "state" / "factory.db"
TEMPLATES = Path(__file__).resolve().parent / "templates"
FAKE_AGENT = CODE_ROOT / "tests" / "fake_agent.sh"
GIT_EXCLUDES = CODE_ROOT / "docker" / "worker" / "gitignore"

DEFAULTS = {
    "max_concurrent": 2,
    "max_build_attempts": 2,
    "max_turns": 60,
    "memory_headroom": "1g",
    "memory_budget": None,
    # MCP servers workers may use: {name: {"url", "env" (host variable holding a bearer token), "stages"}}.
    # Off unless listed; a server whose variable is unset on the host is skipped.
    "mcp_servers": {},
    "open_pr": False,  # after approval: push the branch and open a PR (needs git + gh credentials)
    "linear": False,  # a ticket id like ENG-1234 is a Linear issue: take its brief/branch, link the PR, comment
    "linear_create": False,  # no Linear issue given: create one (in linear_team) and use its id for the ticket
    "linear_team": None,  # team key for new issues, e.g. "ENG"
    # Linear status names for: work started, PR opened. A name the team does not have is skipped with a log line.
    "linear_states": {"started": "In Progress", "review": "In Review", "canceled": "Canceled"},
    "notify_slack": False,  # after opening a PR, post its bare link to the review channel (see notify.py)
    "enqueue_pr": False,  # and add it to the merge queue / turn on auto-merge
}


def load() -> dict:
    with open(CODE_ROOT / "config" / "executors.json") as f:
        return {**DEFAULTS, **json.load(f)}
