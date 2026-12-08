"""Parses the two machine-readable parts of a spec: acceptance criteria and Done-when commands."""

from __future__ import annotations

import re
from dataclasses import dataclass


class SpecError(ValueError):
    pass


@dataclass
class Spec:
    criteria: list[str]
    done_when: list[str]


_HEADING = re.compile(r"^##\s+(.+?)\s*$")
_ITEM = re.compile(r"^\s*(\d+)[.)]\s+(.+?)\s*$")


def _sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        m = _HEADING.match(line)
        if m:
            current = m.group(1).strip().lower()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return sections


def parse(text: str) -> Spec:
    sections = _sections(text)

    lines = sections.get("acceptance criteria")
    if lines is None:
        raise SpecError("no '## Acceptance criteria' section")
    criteria: list[str] = []
    for line in lines:
        m = _ITEM.match(line)
        if m:
            n = int(m.group(1))
            if n != len(criteria) + 1:
                raise SpecError(f"acceptance criteria must be numbered 1, 2, 3...; found {n} after {len(criteria)}")
            criteria.append(m.group(2))
        elif criteria and line.startswith("  ") and line.strip():
            criteria[-1] += " " + line.strip()
    if not criteria:
        raise SpecError("'## Acceptance criteria' has no numbered items")

    lines = sections.get("done when")
    if lines is None:
        raise SpecError("no '## Done when' section")
    commands: list[str] = []
    inside = seen = False
    for line in lines:
        if line.strip().startswith("```"):
            if inside:
                break
            inside = seen = True
            continue
        if inside:
            cmd = line.strip()
            if cmd and not cmd.startswith("#"):
                commands.append(cmd)
    if not seen:
        raise SpecError("'## Done when' has no fenced code block")
    if not commands:
        raise SpecError("'## Done when' code block has no commands")
    return Spec(criteria, commands)
