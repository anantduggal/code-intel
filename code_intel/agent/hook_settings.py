"""Recognise an installed search hook without loading setup on every command."""

from __future__ import annotations

import json
from pathlib import Path

HOOK_SETTINGS = Path(".claude/settings.local.json")


def is_our_hook(h: object) -> bool:
    command = h.get("command", "") if isinstance(h, dict) else ""
    return isinstance(command, str) and "grep_hook.py" in command and "--index" in command


def old_hook(repository: Path) -> bool:
    """A Grep-only installation of ours. Unrelated or malformed settings must never block a command."""
    path = repository / HOOK_SETTINGS
    try:
        if not path.is_file():
            return False
        groups = json.loads(path.read_text())["hooks"]["PostToolUse"]
        ours = {g.get("matcher") for g in groups if any(is_our_hook(h) for h in g["hooks"])}
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return False
    return ours == {"Grep"}
