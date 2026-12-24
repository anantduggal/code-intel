"""Why a graph holds no function and no class: what its build had before it."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from code_intel.constants import NodeKind
from code_intel.db import GraphStore
from code_intel.freshness.revisions import graph_dir


def looked_at(store: GraphStore, repo: Path, state_dir: Path) -> dict[str, Any]:
    """What a build without a definition had before it: the project's files by ending, how many files of code it read and how many
    it skipped, and what git ignores, without the graph's own folder *state_dir*. The graph itself has no node for a file of text."""
    from pipeline.languages import load_plugins
    from pipeline.languages.of_file import language_of
    from pipeline.scan import Scanner

    def foreign(paths: Iterable[str]) -> list[str]:
        return [path for path in paths if not (repo / path).resolve().is_relative_to(state_dir.resolve())]

    scanner, ignored = Scanner(), list[str]()
    try:
        files, ignored = foreign(scanner.files(repo)), sorted(foreign(scanner.ignored(repo)))
    except (OSError, subprocess.CalledProcessError):  # no repository here (any more): what the graph has
        files = [path for (path,) in store.query("SELECT file_path FROM CodeNode WHERE kind = :kind", {"kind": NodeKind.FILE})]
    manifest = graph_dir(Path(store.path)) / "manifest.json"
    record = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    plugins = [plugin for plugin in load_plugins() if plugin.available()]
    off = set(record.get("languages_off") or ())
    program = language_of(repo, plugins)
    by_file = {path: {p.id for p in plugins if p.owns(path) or p.id == program(path)} for path in files}
    code = [path for path in files if by_file[path]]
    read = [path for path in code if path in (record.get("read_files") or {}) and by_file[path] - off]
    return {
        "files": len(files),
        "read": len(read),
        "skipped": len(code) - len(read),
        "endings": Counter(PurePosixPath(path).suffix or PurePosixPath(path).name for path in files).most_common(),
        "constants": store.query("SELECT count(*) FROM CodeNode WHERE kind = :kind", {"kind": NodeKind.CONSTANT})[0][0],
        "ignored": ignored,
        "languages": sorted(plugin.display_name or plugin.id for plugin in plugins if plugin.id not in off),
        "languages_off": sorted(plugin.display_name or plugin.id for plugin in plugins if plugin.id in off),
        "left_out": sum(sum(counts.values()) for counts in (record.get("excluded") or {}).values()),
    }
