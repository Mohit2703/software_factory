from __future__ import annotations

from .config import TEMPLATES


def render(name: str, **values: object) -> str:
    text = (TEMPLATES / f"{name}.md").read_text()
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def feedback_block(feedback: str | None) -> str:
    if not feedback:
        return ""
    return (
        "## Your previous attempt failed\n\n"
        "This attempt starts again from the base commit; the previous attempt's work is gone. "
        "What went wrong:\n\n" + feedback.strip() + "\n"
    )


def tools_block(names: list[str]) -> str:
    if not names:
        return ""
    return (
        "## Tools beyond the code\n\n"
        f"These MCP servers are connected: {', '.join(names)}. Use them only when the brief asks for it "
        "(for example, to create tickets). Do not change or delete anything the brief did not mention. "
        "Record what you created (ids and links) in your report.\n"
    )


def repo_block(rc) -> str:
    """What the agent needs to know about this repository's sandbox, from its repo config."""
    if rc is None or not rc.prompt_notes:
        return ""
    return "## This repository\n\n" + rc.prompt_notes.strip() + "\n"
