from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
  id          TEXT PRIMARY KEY,
  title       TEXT NOT NULL,
  repo        TEXT NOT NULL,
  base_ref    TEXT NOT NULL,
  base_sha    TEXT NOT NULL,
  branch      TEXT NOT NULL,
  agent       TEXT NOT NULL,          -- claude | fake
  brief_path  TEXT,
  spec_path   TEXT,
  state       TEXT NOT NULL,          -- spec gate1 build gate2 approved merged rejected needs_human
  head_sha    TEXT,
  note        TEXT,
  created_at  REAL NOT NULL,
  updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id             TEXT PRIMARY KEY,    -- <ticket>.<stage>-<n>
  ticket_id      TEXT NOT NULL REFERENCES tickets(id),
  stage          TEXT NOT NULL,       -- spec build check verify
  attempt        INTEGER NOT NULL,    -- build attempt this task belongs to (spec: spec attempt)
  profile        TEXT NOT NULL,
  state          TEXT NOT NULL,       -- ready running passed failed
  run_dir        TEXT NOT NULL,
  container      TEXT,
  feedback       TEXT,
  start_sha      TEXT,
  notes          TEXT,                -- JSON list, e.g. ["auto_commit"]
  created_at     REAL NOT NULL,
  started_at     REAL,
  ended_at       REAL,
  exit_code      INTEGER,
  oom            INTEGER,
  failure_kind   TEXT,                -- agent checks_failed verdict_failed infra:<kind>
  failure_detail TEXT,
  cost_usd       REAL,
  turns          INTEGER,
  infra_retries  INTEGER NOT NULL DEFAULT 0,
  peak_mem_bytes INTEGER,             -- cgroup memory.peak at the end of the task
  mem_limit_bytes INTEGER
);
CREATE TABLE IF NOT EXISTS events (
  ts        REAL NOT NULL,
  ticket_id TEXT,
  task_id   TEXT,
  msg       TEXT NOT NULL
);
"""


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


MIGRATIONS = {
    "tasks": {"peak_mem_bytes": "INTEGER", "mem_limit_bytes": "INTEGER"},
    "tickets": {
        "merged_at": "REAL",  # set by `factory prune`
        "pruned_at": "REAL",
        "repo_config": "TEXT",  # config/repos/<name>.json, if the repo has one
        "image": "TEXT",  # the repo image, tagged by its lockfiles at base_sha
        "pr_url": "TEXT",  # the ticket's pull request, pasted by a person (the factory never opens PRs)
    },
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, columns in MIGRATIONS.items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, sql_type in columns.items():
            if column not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")


def now() -> float:
    return time.time()
