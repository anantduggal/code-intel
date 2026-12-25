"""Git without the settings of whoever runs the tests."""

from __future__ import annotations

from pathlib import Path

#: The file for ``GIT_CONFIG_GLOBAL``. A test that needs settings of its own there includes it: ``own_settings(...)``.
GIT_SETTINGS = str(Path(__file__).with_name("gitconfig"))


def own_settings(text: str) -> str:
    """A settings file with *text* beside what all tests have."""
    return f"[include]\n\tpath = {GIT_SETTINGS}\n{text}"
