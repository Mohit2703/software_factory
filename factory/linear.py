"""Linear, from the host: look a ticket up (or create it), and keep it up to date as the factory works.

The ticket id is a Linear issue when it looks like one (ENG-1234). Then the factory takes the title,
the description (as the brief) and the issue's own branch name from Linear, writes `Closes ENG-1234`
in the PR body so Linear's GitHub integration closes it on merge, and comments the PR link on the issue.
This runs in the driver, with the user's Linear key (LINEAR_API_KEY, or an owner-only file at
~/.config/software-factory/linear-token); workers get Linear only through `mcp_servers`.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path

API = "https://api.linear.app/graphql"
FILE = Path.home() / ".config" / "software-factory" / "linear-token"
ISSUE_ID = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d+$")  # ENG-1234; not T-1 (generated ids), not ok-1


class LinearError(RuntimeError):
    pass


@dataclass
class Issue:
    uuid: str
    identifier: str
    title: str
    description: str
    branch: str
    url: str


def is_issue_id(ticket_id: str) -> bool:
    return bool(ISSUE_ID.match(ticket_id))


def token() -> str | None:
    if os.environ.get("LINEAR_API_KEY"):
        return os.environ["LINEAR_API_KEY"].strip()
    if FILE.exists() and not FILE.stat().st_mode & 0o077:
        return FILE.read_text().strip() or None
    return None


def _call(query: str, variables: dict) -> dict:
    key = token()
    if not key:
        raise LinearError("no Linear key (set LINEAR_API_KEY)")
    req = urllib.request.Request(
        API,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json", "Authorization": key},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            out = json.load(r)
    except Exception as e:  # noqa: BLE001 - network, HTTP and JSON failures all mean "Linear didn't answer"
        raise LinearError(f"Linear did not answer ({type(e).__name__})") from None
    if out.get("errors"):
        msg = str(out["errors"][0].get("message", "Linear refused the request"))
        if "not found" in msg.lower():
            raise LinearError("no Linear issue with that id")
        raise LinearError("Linear refused the request")
    return out["data"]


def fetch(identifier: str) -> Issue:
    data = _call(
        "query($id: String!) { issue(id: $id) { id identifier title description branchName url } }",
        {"id": identifier},
    )
    i = data.get("issue")
    if not i:
        raise LinearError(f"no Linear issue {identifier}")
    return Issue(i["id"], i["identifier"], i["title"], i.get("description") or "", i["branchName"], i["url"])


def comment(identifier: str, body: str) -> None:
    issue = fetch(identifier)
    data = _call(
        "mutation($i: String!, $b: String!) { commentCreate(input: {issueId: $i, body: $b}) { success } }",
        {"i": issue.uuid, "b": body},
    )
    if not data["commentCreate"]["success"]:
        raise LinearError("Linear did not save the comment")


def brief_text(issue: Issue) -> str:
    return f"{issue.title}\n\n{issue.description}\n\nLinear issue: {issue.url}\n".replace("\n\n\n", "\n\n")


_ISSUE_FIELDS = "id identifier title description branchName url"


def _issue(i: dict) -> Issue:
    return Issue(i["id"], i["identifier"], i["title"], i.get("description") or "", i["branchName"], i["url"])


def create_issue(team_key: str, title: str, description: str) -> Issue:
    """A new issue in the team (by key, e.g. ENG), assigned to the key's owner. Returns it with its real id."""
    data = _call(
        "query($k: String!) { teams(filter: {key: {eq: $k}}) { nodes { id } } viewer { id } }",
        {"k": team_key},
    )
    teams = data["teams"]["nodes"]
    if not teams:
        raise LinearError(f"no Linear team with key {team_key}")
    out = _call(
        "mutation($t: String!, $ti: String!, $d: String!, $a: String) { issueCreate(input: "
        "{teamId: $t, title: $ti, description: $d, assigneeId: $a}) { success issue { " + _ISSUE_FIELDS + " } } }",
        {"t": teams[0]["id"], "ti": title, "d": description, "a": data["viewer"]["id"]},
    )["issueCreate"]
    if not out["success"]:
        raise LinearError("Linear did not create the issue")
    return _issue(out["issue"])


def team_states(identifier: str) -> dict[str, str]:
    """{state name (lowercase): state id} for the team the issue belongs to."""
    data = _call("query($id: String!) { issue(id: $id) { team { states { nodes { id name } } } } }", {"id": identifier})
    if not data.get("issue"):
        raise LinearError(f"no Linear issue {identifier}")
    return {n["name"].lower(): n["id"] for n in data["issue"]["team"]["states"]["nodes"]}


def set_state(identifier: str, state_name: str) -> None:
    states = team_states(identifier)
    sid = states.get(state_name.lower())
    if not sid:
        raise LinearError(f"the team has no status called {state_name!r} (it has: {', '.join(sorted(states))})")
    issue = fetch(identifier)
    out = _call(
        "mutation($i: String!, $s: String!) { issueUpdate(id: $i, input: {stateId: $s}) { success } }",
        {"i": issue.uuid, "s": sid},
    )
    if not out["issueUpdate"]["success"]:
        raise LinearError("Linear did not change the status")
