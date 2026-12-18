"""Did the review see the change? A changed source file that the graphs lack is code no check can read.

A review that missed one is incomplete, and must say so: it must never pass as a clean change with no findings.
A file can be walked (it has a File node) and still never be parsed, so what decides is which language plug-ins
parsed the snapshot, and whether the parser read the file. The ways a changed source file goes unread:

- its language's grammar is not installed (the plug-in is unavailable): the review is INCOMPLETE;
- its language is not parsed in this repository (not run at the root, or disabled in .code-intel.toml): INCOMPLETE;
- Python: the parser drops a file with any syntax error (a real error, or syntax newer than the grammar): INCOMPLETE;
- a path rule (an exclude pattern, a build/ or vendor/ folder, the Python parser's generated-code paths) leaves the
  file out: a deliberate choice, so a note, not a failure.

An explicit range with no changes is INCOMPLETE too: base and head are the same tree, which in a replay or CI job
means a wrong base or head (for example the base branch after the change was merged into it), not a clean change.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.review.snapshot import parsed_languages
from pipeline.parser import GENERATED, UNPARSABLE, parse_tree, skip_reason
from pipeline.py_recover import recover

if TYPE_CHECKING:
    from code_intel.review.checks import Index
    from code_intel.review.linemap import Diff
    from code_intel.review.snapshot import Snapshot
    from pipeline.languages.base import LanguagePlugin


@dataclass(frozen=True)
class Coverage:
    """Use the same parse result for symbol suppression and the visible coverage warnings."""

    unread_base: set[str]
    unread_head: set[str]
    problems: list[str]
    notes: list[str]


def coverage(diff: Diff, base: Index, head: Index) -> Coverage:
    """Report each unread source once by side and cause, preserving the first example for each cause."""
    languages = _languages()
    gaps: dict[tuple[str, str, bool], list[str]] = defaultdict(list)
    unread: dict[str, set[str]] = {"base": set(), "head": set()}
    for side, index, paths in (("head", head, [f.new_path for f in diff.files]), ("base", base, [f.old_path for f in diff.files])):
        for path, why, fatal in _unread(index, [p for p in paths if p], languages):
            unread[side].add(path)
            gaps[(side, why, fatal)].append(path)
    messages: dict[bool, list[str]] = {True: [], False: []}
    for (side, why, fatal), files in sorted(gaps.items()):
        messages[fatal].append(_line(side, why, files))
    return Coverage(unread["base"], unread["head"], messages[True], messages[False])


def _unread(index: Index, paths: list[str], languages: dict[str, LanguagePlugin]) -> list[tuple[str, str, bool]]:
    """(path, why, fatal) for each source file of *paths* present in *snap* that its graph did not parse."""
    snap = index.snap
    parsed, present = parsed_languages(snap), set(snap.files)
    out = []
    for path in paths:
        plugin = languages.get(PurePosixPath(path).suffix.lower())
        if plugin is None or path not in present:
            continue  # not source code, or not on this side
        unread = _why(plugin, parsed) if plugin.id not in parsed or path not in index.walked else _file_unread(snap, path, plugin)
        if unread is not None:
            out.append((path, *unread))
    return out


def _file_unread(snap: Snapshot, path: str, plugin: LanguagePlugin) -> tuple[str, bool] | None:
    """Why the parser of *plugin*'s language, which ran, still left *path* out (None: it read the file)."""
    if plugin.id != "python":
        return None  # only the Python parser drops single files today
    try:
        source = (snap.root / path).read_bytes()
    except OSError:
        return None
    reason = skip_reason(path, parse_tree(source))
    if reason == UNPARSABLE:  # the true cause, in the file's own words: CPython's error, or the grammar's limit
        return f"the Python parser could not read it: {recover(source).cause}", True
    return None if reason is None else _PYTHON_SKIPS[reason]


_PYTHON_SKIPS = {  # the Python parser's skip_reason -> (why, fatal); UNPARSABLE is worded per file
    GENERATED: ("the Python parser skips generated code by path (alembic/versions/, *_pb2.py)", False),
}


def empty_range(spec: str) -> str:
    return (
        f"the range {spec} has no changes: base and head hold the same tree (a wrong base or head? a base branch "
        "that already contains the change?)"
    )


def _why(plugin: LanguagePlugin, parsed: frozenset[str]) -> tuple[str, bool]:
    """Why a changed file of *plugin*'s language went unread, and whether that makes the review incomplete."""
    if not plugin.available():
        return f"the {plugin.id} grammar is not installed", True
    if plugin.id not in parsed:
        return f"{plugin.id} is not parsed in this repository (not run at its root, or disabled in .code-intel.toml)", True
    return f"a path rule leaves them out of the {plugin.id} index (an exclude pattern, or a build/vendor folder)", False


def _line(side: str, why: str, paths: list[str]) -> str:
    return f"{len(paths)} changed source file(s) not in the {side} graph, so not reviewed: {why} (e.g. {paths[0]})"


def _languages() -> dict[str, LanguagePlugin]:
    """Every source extension a language plug-in reads, installed or not, mapped to its plug-in."""
    from pipeline.languages import discover

    return {ext.lower(): i.plugin for i in discover() if i.plugin is not None for ext in i.plugin.extensions}
