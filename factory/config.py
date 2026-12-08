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
}


def load() -> dict:
    with open(CODE_ROOT / "config" / "executors.json") as f:
        return {**DEFAULTS, **json.load(f)}
