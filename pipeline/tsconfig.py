"""Read tsconfig files: JSON with comments, and the options a file inherits through ``extends``."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from pipeline import repo_files

logger = logging.getLogger(__name__)


def strip_jsonc(raw: str) -> str:
    """JSONC to JSON: drop ``//`` and ``/* */`` comments, then trailing commas, never inside a string (a
    ``"$schema": "https://..."`` line is not a comment)."""
    return _scan_jsonc(_scan_jsonc(raw, comments=True), comments=False)


def _scan_jsonc(raw: str, comments: bool) -> str:
    out: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == '"':
            j = i + 1
            while j < n and raw[j] != '"':
                j += 2 if raw[j] == "\\" else 1
            out.append(raw[i : j + 1])
            i = j + 1
        elif comments and raw.startswith("//", i):
            j = raw.find("\n", i)
            i = n if j < 0 else j
        elif comments and raw.startswith("/*", i):
            j = raw.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif not comments and ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if not (j < n and raw[j] in "}]"):
                out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def read_tsconfig(root: Path, tsconfig_file: Path, depth: int = 0) -> dict | None:
    """A tsconfig as a dict, with ``extends`` (relative paths, one or a list) merged under it: compilerOptions
    keys of the file win over its bases'."""
    try:
        raw = repo_files.read_text(root, tsconfig_file)
    except OSError:
        return None
    try:
        data = json.loads(strip_jsonc(raw))
    except json.JSONDecodeError:
        logger.warning("Failed to parse tsconfig at %s", tsconfig_file)
        return None
    if not isinstance(data, dict):
        return None
    bases = data.get("extends")
    if bases and depth < 8:
        merged: dict = {}
        for base in [bases] if isinstance(bases, str) else list(bases):
            if not isinstance(base, str) or not base.startswith("."):
                continue  # a package (e.g. "@tsconfig/node18") is not read from node_modules
            path = Path(os.path.normpath(tsconfig_file.parent / base))  # links kept: one may lead out
            if path.is_dir():
                path = path / "tsconfig.json"
            elif not path.suffix:
                path = path.with_suffix(".json")
            parent = read_tsconfig(root, path, depth + 1)
            if parent:
                merged.update(parent.get("compilerOptions", {}))
        merged.update(data.get("compilerOptions", {}))
        data = {**data, "compilerOptions": merged}
    return data
