"""Discover guidance for the selected source path, without reading instructions."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

_NAME = re.compile(r"[A-Za-z0-9_.-]{1,80}")
_MAX_REFERENCES = 12


def scoped_guidance(file_path: str, roots: dict[str, Path]) -> list[str]:
    """Return nearest-first repository-relative references. Never follow symlinks."""
    prefix = max((p for p in roots if file_path.startswith(p)), key=len, default=None)
    if prefix is None:
        return []
    rel = PurePosixPath(file_path[len(prefix):])
    if rel.is_absolute() or not rel.name or ".." in rel.parts:
        return []
    root = roots[prefix]
    folders = [root]
    for part in rel.parent.parts:
        folder = folders[-1] / part
        if not _NAME.fullmatch(part) or folder.is_symlink() or not folder.is_dir():
            return []
        folders.append(folder)

    found: list[str] = []
    seen: set[str] = set()
    for folder in reversed(folders):
        guide = folder / "AGENTS.md"
        if not guide.is_symlink() and guide.is_file():
            found.append(prefix + guide.relative_to(root).as_posix())
        for vendor in (".agents", ".claude"):
            skills = folder / vendor / "skills"
            if skills.parent.is_symlink() or skills.is_symlink() or not skills.is_dir():
                continue
            try:
                candidates = sorted(skills.iterdir())
            except OSError:
                continue
            for path in candidates:
                if path.name in seen or not _NAME.fullmatch(path.name) or path.is_symlink():
                    continue
                skill = path / "SKILL.md"
                if not skill.is_symlink() and skill.is_file():
                    seen.add(path.name)
                    found.append(prefix + skill.relative_to(root).as_posix())
                if len(found) >= _MAX_REFERENCES:
                    return found[:_MAX_REFERENCES]
    return found[:_MAX_REFERENCES]
