"""Completion reports. Measured facts and the agent's claims are kept apart, and the claims are
cross-checked against the facts, so the report is never just the agent grading its own homework."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import gitops
from . import spec as specmod
from .config import RUNS
from .resources import fmt_mem

AGENT_REPORT_FIELDS = {
    "approach": str,
    "decisions": list,
    "deviations": list,
    "not_done": list,
    "risks": list,
    "files_changed": list,
    "tests_added": bool,
}
RESULTS = {"pass", "fail", "blocked"}


# ---------- loaders (also used by the driver to accept or reject a stage) ----------


def load_agent_report(path: Path) -> dict:
    if not path.exists():
        raise ValueError("file not found")
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    for key, typ in AGENT_REPORT_FIELDS.items():
        if not isinstance(data.get(key), typ):
            raise ValueError(f"field {key!r} missing or not a {typ.__name__}")
    return data


def load_verdict(path: Path, n_criteria: int) -> dict:
    if not path.exists():
        raise ValueError("file not found")
    data = json.loads(path.read_text())
    criteria = data.get("criteria") if isinstance(data, dict) else None
    if not isinstance(criteria, list):
        raise ValueError("'criteria' missing or not a list")
    seen = set()
    for c in criteria:
        if not isinstance(c, dict) or not isinstance(c.get("n"), int):
            raise ValueError("each criterion needs an integer 'n'")
        if not 1 <= c["n"] <= n_criteria:
            raise ValueError(f"criterion {c['n']} is not in the spec (1..{n_criteria})")
        if c.get("result") not in RESULTS:
            raise ValueError(f"criterion {c['n']}: result must be one of {sorted(RESULTS)}")
        if not isinstance(c.get("evidence"), str):
            raise ValueError(f"criterion {c['n']}: 'evidence' must be a string")
        seen.add(c["n"])
    missing = sorted(set(range(1, n_criteria + 1)) - seen)
    if missing:
        raise ValueError(f"no verdict for criteria {missing}")
    return data


# ---------- cross-checks: claims against facts ----------


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    p = "/" + path
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
        or "/tests/" in p
        or "/test/" in p
        or "/__tests__/" in p
    )


def cross_checks(
    *,
    diff_files: list[str],
    agent: dict | None,
    verdict: dict | None,
    n_criteria: int,
    notes: list[str],
    checks: list[dict] | None,
) -> list[tuple[str, str]]:
    """Returns (level, text) pairs; level is ok, warn or fail."""
    out: list[tuple[str, str]] = []

    if checks is None:
        out.append(("fail", "the driver did not re-run the Done-when checks"))
    else:
        failed = [c for c in checks if c["exit"] != 0]
        if failed:
            out.append(("fail", f"{len(failed)} of {len(checks)} Done-when command(s) fail when re-run by the driver"))
        else:
            out.append(("ok", f"all {len(checks)} Done-when command(s) pass when re-run by the driver"))

    if agent is None:
        out.append(("warn", "no agent report to cross-check"))
    else:
        claimed, diff = set(agent["files_changed"]), set(diff_files)
        missing, unclaimed = sorted(claimed - diff), sorted(diff - claimed)
        if not missing and not unclaimed:
            out.append(("ok", f"files the agent reported match the diff ({len(diff)})"))
        if missing:
            out.append(("warn", "agent reported changing files that are not in the diff: " + ", ".join(missing)))
        if unclaimed:
            out.append(("warn", "the diff changes files the agent did not report: " + ", ".join(unclaimed)))
        tests = [f for f in diff_files if is_test_path(f)]
        if agent["tests_added"] and not tests:
            out.append(("warn", "agent says it added tests; the diff has no test files"))
        elif tests:
            out.append(("ok", "tests in the diff: " + ", ".join(tests)))
        else:
            out.append(("warn", "no tests added (the agent says so too)"))

    if verdict is None:
        out.append(("fail", "no verification verdict"))
    else:
        by_n = {c["n"]: c for c in verdict["criteria"]}
        results = {n: by_n.get(n, {}).get("result") for n in range(1, n_criteria + 1)}
        failed = [n for n, r in results.items() if r == "fail"]
        unverified = [n for n, r in results.items() if r not in ("pass", "fail")]
        if not failed and not unverified:
            out.append(("ok", f"all {n_criteria} acceptance criteria verified by an independent agent"))
        if failed:
            out.append(("fail", "criteria failing verification: " + ", ".join(map(str, failed))))
        if unverified:
            out.append(("warn", "criteria NOT VERIFIED: " + ", ".join(map(str, unverified))))

    if "auto_commit" in notes:
        out.append(("warn", "the agent left its changes uncommitted; the driver committed them"))
    return out


# ---------- formatting helpers ----------

ICON = {"ok": "✅", "warn": "⚠️", "fail": "❌"}


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def fmt_cost(cost: float | None) -> str:
    return "—" if cost is None else f"${cost:.2f}"


def on_plan(task) -> bool:
    """Ran on a Claude plan token: Claude Code still reports an API-equivalent cost, but nothing is billed."""
    return "plan_auth" in json.loads(task["notes"] or "[]")


def cell(text: str, limit: int = 160) -> str:
    text = " ".join(str(text).split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def task_notes(task: sqlite3.Row) -> list[str]:
    return json.loads(task["notes"] or "[]")


def fmt_peak(task: sqlite3.Row) -> str:
    peak, limit = task["peak_mem_bytes"], task["mem_limit_bytes"]
    if peak is None:
        return "—"
    return f"{fmt_mem(peak)} of {fmt_mem(limit)}" if limit else fmt_mem(peak)


def outcome(task: sqlite3.Row) -> str:
    state, kind, detail = task["state"], task["failure_kind"], task["failure_detail"] or ""
    survived = " ⚠️ survived an OOM kill" if "oom_survived" in task_notes(task) else ""
    if state == "passed":
        return "✓ passed" + (f" ({cell(detail, 60)})" if detail else "") + survived
    if state in ("ready", "running"):
        return state
    if kind and kind.startswith("infra:"):
        return f"✗ infra: {cell(detail.splitlines()[0] if detail else kind, 60)} (not counted)"
    label = {"agent": "agent failed", "checks_failed": "checks failed", "verdict_failed": "verification failed"}.get(
        kind or "", kind or "failed"
    )
    return f"✗ {label}: {cell(detail, 70)}" + survived


def _status_line(t: sqlite3.Row) -> str:
    state = t["state"]
    if state == "gate2":
        return "✅ verified, approving"
    if state == "approved":
        return "✅ approved (verified; no human gate)"
    if state == "merged":
        return "✅ merged"
    if state == "needs_human":
        return f"🔴 needs a human: {t['note']}"
    if state == "rejected":
        return f"⛔ rejected: {t['note']}"
    return f"⏳ in progress ({state})"


def _try(fn, *args):
    try:
        return fn(*args)
    except (ValueError, OSError):
        return None


# ---------- the per-ticket report ----------


def build(conn: sqlite3.Connection, ticket_id: str) -> str:
    t = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if t is None:
        raise KeyError(ticket_id)
    tasks = conn.execute("SELECT * FROM tasks WHERE ticket_id = ? ORDER BY created_at, rowid", (ticket_id,)).fetchall()
    tdir = RUNS / ticket_id

    spec = _try(lambda p: specmod.parse(Path(p).read_text()), t["spec_path"]) if t["spec_path"] else None
    n_criteria = len(spec.criteria) if spec else 0

    builds = [x for x in tasks if x["stage"] == "build"]
    final_attempt = max((x["attempt"] for x in builds), default=None)

    def last(stage: str, state: str | None = None):
        for x in reversed(tasks):
            if x["stage"] == stage and x["attempt"] == final_attempt and (state is None or x["state"] == state):
                return x
        return None

    build_t, check_t, verify_t = last("build", "passed"), last("check"), last("verify")
    out = lambda x: Path(x["run_dir"]) / "out"  # noqa: E731
    agent = _try(load_agent_report, out(build_t) / "report.json") if build_t else None
    notes = task_notes(build_t) if build_t else []
    checks = _try(lambda p: json.loads(p.read_text()), out(check_t) / "checks.json") if check_t else None
    verdict = _try(load_verdict, out(verify_t) / "verdict.json", n_criteria) if verify_t and spec else None

    repo, base, head = Path(t["repo"]), t["base_sha"], t["head_sha"]
    diff_files = _try(gitops.diff_names, repo, base, head) or [] if head else []
    diff_stat = _try(gitops.diff_stat, repo, base, head) if head else None

    L: list[str] = []
    L.append(f"# Ticket {t['id']}: {t['title']}")
    L.append("")
    if t["agent"] == "fake":
        L.append("> ⚠️ **Test run with the fake agent.** No model wrote or verified anything below.")
        L.append("")
    head_txt = f"`{head[:7]}`" if head else "—"
    L.append(f"**Status:** {_status_line(t)}  ")
    L.append(f"**Branch:** `{t['branch']}` · base `{base[:7]}` → head {head_txt}")
    L.append("")

    L.append("## Acceptance criteria")
    L.append("")
    if spec:
        by_n = {c["n"]: c for c in verdict["criteria"]} if verdict else {}
        L.append("| # | Criterion (from the approved spec) | Result | Evidence |")
        L.append("|---|---|---|---|")
        for i, text in enumerate(spec.criteria, 1):
            v = by_n.get(i)
            result = {"pass": "✅ pass", "fail": "❌ fail", "blocked": "⚠️ NOT VERIFIED (blocked)"}.get(
                v["result"] if v else "", "⚠️ NOT VERIFIED"
            )
            L.append(f"| {i} | {cell(text, 120)} | {result} | {cell(v['evidence']) if v else '—'} |")
        evidence_dir = out(verify_t) / "evidence" if verify_t else None
        if evidence_dir and evidence_dir.is_dir():
            files = sorted(p for p in evidence_dir.rglob("*") if p.is_file())
            if files:
                L.append("")
                L.append("Evidence files: " + ", ".join(f"[{p.name}]({p.relative_to(tdir)})" for p in files))
    else:
        L.append("_No approved spec yet._")
    L.append("")

    L.append("## What changed (measured)")
    L.append("")
    L.append("```text")
    L.append(diff_stat or "(no commits on the branch yet)")
    L.append("```")
    L.append("")

    L.append("## Checks (re-run by the driver, not reported by the agent)")
    L.append("")
    if checks:
        L.append("```text")
        for c in checks:
            mark = "✓" if c["exit"] == 0 else "✗"
            L.append(f"{mark} $ {c['cmd']}  → exit {c['exit']} ({c['seconds']:.1f}s)")
            tail = [ln for ln in c["output"].strip().splitlines() if ln.strip()][-3:]
            L.extend(f"    {ln}" for ln in tail)
        L.append("```")
    else:
        L.append("_Not run for the final attempt._")
    L.append("")

    L.append("## Agent's account (claims, cross-checked below)")
    L.append("")
    if agent:

        def items(xs):
            return "; ".join(xs) if xs else "none"

        L.append(f"- **Approach:** {agent['approach']}")
        L.append(f"- **Decisions:** {items(agent['decisions'])}")
        L.append(f"- **Deviations from spec:** {items(agent['deviations'])}")
        L.append(f"- **Not done:** {items(agent['not_done'])}")
        L.append(f"- **Risks:** {items(agent['risks'])}")
    else:
        L.append("_No accepted build, so no agent account._")
    L.append("")

    L.append("## Cross-checks")
    L.append("")
    for level, text in cross_checks(
        diff_files=diff_files, agent=agent, verdict=verdict, n_criteria=n_criteria, notes=notes, checks=checks
    ):
        L.append(f"- {ICON[level]} {text}")
    for x in tasks:
        if "oom_survived" in task_notes(x):
            L.append(
                f"- ⚠️ {x['id']}: a process inside was killed for memory, but the task finished; "
                "its result was kept and judged by the later stages"
            )
    L.append("- ⚠️ cross-model review: not run (not built yet)")
    L.append("")

    L.append("## Run log")
    L.append("")
    L.append("| Task | Outcome | Profile | Peak memory | Duration | Cost |")
    L.append("|---|---|---|---|---|---|")
    for x in tasks:
        dur = (x["ended_at"] - x["started_at"]) if x["started_at"] and x["ended_at"] else None
        L.append(
            f"| {x['id']} | {outcome(x)} | {x['profile']} | {fmt_peak(x)} | {fmt_duration(dur)} "
            f"| {fmt_cost(x['cost_usd'])}{' (plan)' if on_plan(x) else ''} |"
        )
    started = [x["started_at"] for x in tasks if x["started_at"]]
    ended = [x["ended_at"] for x in tasks if x["ended_at"]]
    wall = (max(ended) - min(started)) if started and ended else None
    costs = [x["cost_usd"] for x in tasks if x["cost_usd"] is not None]
    L.append("")
    L.append(
        f"Build attempts: {final_attempt or 0} · tasks: {len(tasks)} · wall time: {fmt_duration(wall)} · "
        f"model cost: {fmt_cost(sum(costs)) if costs else '—'} · agent: {t['agent']}"
    )
    if any(on_plan(x) for x in tasks):
        L.append("")
        L.append(
            "Costs marked (plan) are Claude Code's API-equivalent estimate. Those tasks ran on a Claude plan "
            "token: they count against the plan's usage limits and were not billed per call."
        )
    L.append("")
    return "\n".join(L)


def write(conn: sqlite3.Connection, ticket_id: str) -> Path:
    path = RUNS / ticket_id / "report.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build(conn, ticket_id))
    return path


# ---------- the multi-ticket digest ----------


def digest(conn: sqlite3.Connection) -> str:
    tickets = conn.execute("SELECT * FROM tickets ORDER BY created_at").fetchall()
    L = ["# Factory digest", ""]
    if not tickets:
        return "# Factory digest\n\nNo tickets."
    L.append("| Ticket | Title | State | Build attempts | Cost |")
    L.append("|---|---|---|---|---|")
    total = 0.0
    for t in tickets:
        row = conn.execute(
            "SELECT MAX(CASE WHEN stage = 'build' THEN attempt END) AS a, SUM(cost_usd) AS c "
            "FROM tasks WHERE ticket_id = ?",
            (t["id"],),
        ).fetchone()
        total += row["c"] or 0
        L.append(f"| {t['id']} | {cell(t['title'], 50)} | {t['state']} | {row['a'] or 0} | {fmt_cost(row['c'])} |")
    L.append("")
    waiting = [t for t in tickets if t["state"] in ("gate1", "gate2")]
    stuck = [t for t in tickets if t["state"] == "needs_human"]
    L.append(
        "**Waiting on you:** "
        + (
            ", ".join(
                f"{t['id']} ({'Gate 1: read the spec' if t['state'] == 'gate1' else 'Gate 2: read the report'})"
                for t in waiting
            )
            or "nothing"
        )
    )
    L.append("")
    L.append("**Needs a human:** " + ("; ".join(f"{t['id']}: {t['note']}" for t in stuck) or "nothing"))
    L.append("")
    L.append(f"**Total model cost:** {fmt_cost(total)}")
    return "\n".join(L)
