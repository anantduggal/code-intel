"""The git settings that code-intel needs, for every git that a command or the MCP server starts.

git prints for people, as each has set it up, and code-intel reads what it prints. The settings go through git's own
``GIT_CONFIG_COUNT`` variables (git-config(1)), which count above every file, so no single call has to remember them.
All other settings stay the user's: which files to ignore, which credentials to use.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

SETTINGS = {
    "log.showSignature": "false",  # ``git log`` and ``git show`` print the check of a signed commit into their --format
}


@contextmanager
def for_reading() -> Iterator[None]:
    """Until it ends, git runs with :data:`SETTINGS`, after the settings that the environment already gives it."""
    given = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    ours = {"GIT_CONFIG_COUNT": str(given + len(SETTINGS))}
    for n, (key, value) in enumerate(SETTINGS.items(), given):
        ours |= {f"GIT_CONFIG_KEY_{n}": key, f"GIT_CONFIG_VALUE_{n}": value}
    before = {name: os.environ.get(name) for name in ours}
    os.environ.update(ours)
    try:
        yield
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
