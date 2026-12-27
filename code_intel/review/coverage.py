"""Did the graphs see the change? A changed source file that the graphs lack is code no graph check can read.

The review still runs: such a file is reviewed from its diff and its text alone, with no graph context for it, and
every other file keeps its graph context. The review says which files and why, in ``not_in_graph`` (a visible line
per side and cause) and in ``stats["not_in_graph"]`` (one entry per file), so a review with no findings there never
reads as one that checked them. A file can be walked (it has a File node) and still never be parsed, so what decides
is which language plug-ins parsed the snapshot, and whether the parser read the file. The ways a changed source file
goes unread:

- its language's grammar is not installed (the plug-in is unavailable);
- its language is not parsed in this repository (not run at the root, or disabled in .code-intel.toml);
- Python: the parser drops a file with a syntax error CPython reports too (a real error, or syntax newer than this
  Python); a file only the grammar rejects is read (:mod:`pipeline.py_recover`);
- a path rule (an exclude pattern, a build/ or vendor/ folder, the Python parser's generated-code paths) leaves the
  file out: a deliberate choice, so a note only.

An explicit range with no changes is not a change to review: base and head are the same tree, which in a replay or CI
job means a wrong base or head (for example the base branch after the change was merged into it). That alone is a
problem (:attr:`code_intel.review.model.Report.problems`): the review stops before any graph or model work.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.review.snapshot import parsed_languages
from pipeline.languages.of_file import language_of_text, suffix
from pipeline.parser import GENERATED, UNPARSABLE, parse_tree, skip_reason
from pipeline.py_recover import recover

if TYPE_CHECKING:
    from collections.abc import Callable

    from code_intel.review.checks import Index
    from code_intel.review.linemap import Diff
    from code_intel.review.snapshot import Snapshot
    from pipeline.languages.base import LanguagePlugin

#: What the note on files that no graph has says of them. Where a model reads them that is not so.
UNREAD, READ_BY_A_MODEL = "so not reviewed", "so no graph check covers them"


@dataclass(frozen=True)
class Coverage:
    """Use the same parse result for symbol suppression and the visible coverage lines. *not_in_graph*: one line per
    side and cause the graphs should have read (reviewed from the diff and text alone); *notes*: the files a path rule
    leaves out; *files*: one entry per unread file, ``{path, side, why, deliberate}``."""

    unread_base: set[str]
    unread_head: set[str]
    not_in_graph: list[str]
    notes: list[str]
    files: list[dict[str, object]] = field(default_factory=list)


def coverage(diff: Diff, base: Index, head: Index) -> Coverage:
    """Report each unread source once by side and cause, preserving the first example for each cause."""
    languages = _languages()
    gaps: dict[tuple[str, str, bool], list[str]] = defaultdict(list)
    unread: dict[str, set[str]] = {"base": set(), "head": set()}
    files: list[dict[str, object]] = []
    for side, index, paths in (("head", head, [f.new_path for f in diff.files]), ("base", base, [f.old_path for f in diff.files])):
        for path, why, unseen in _unread(index, [p for p in paths if p], languages):
            unread[side].add(path)
            gaps[(side, why, unseen)].append(path)
            files.append({"path": path, "side": side, "why": why, "deliberate": not unseen})
    messages: dict[bool, list[str]] = {True: [], False: []}
    for (side, why, unseen), paths in sorted(gaps.items()):
        messages[unseen].append(_line(side, why, paths) if unseen else _left_out(side, why, paths))
    return Coverage(unread["base"], unread["head"], messages[True], messages[False], files)


def _unread(index: Index, paths: list[str], languages: dict[str, LanguagePlugin]) -> list[tuple[str, str, bool]]:
    """(path, why, unseen) for each source file of *paths* present in *snap* that its graph did not parse; *unseen*:
    the graph should have read it (False: a path rule left it out on purpose)."""
    snap = index.snap
    parsed, present = parsed_languages(snap), set(snap.files)
    by_id = {plugin.id: plugin for plugin in languages.values()}
    out = []
    for path in paths:
        plugin = languages.get(PurePosixPath(path).suffix.lower()) or by_id.get(snap.language(path) or "")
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
        source = snap.source(path)
        reason = skip_reason(path, parse_tree(source))
    except OSError:
        return None
    if reason == UNPARSABLE:
        return _unparsable(source), True
    return None if reason is None else _PYTHON_SKIPS[reason]


def _unparsable(source: bytes) -> str:
    """The true cause, in the file's own words: CPython's error, or the grammar's limit (:mod:`pipeline.py_recover`)."""
    return f"the Python parser could not read it: {recover(source).cause}"


_PYTHON_SKIPS = {  # the Python parser's skip_reason -> (why, unseen); UNPARSABLE is worded per file (_unparsable)
    GENERATED: ("the Python parser skips generated code by path (alembic/versions/, *_pb2.py)", False),
}


def before_build(diff: Diff, read: Callable[[str, str], bytes | None]) -> list[str]:
    """What can be said before any graph is built, from the changed files alone: each one whose language's grammar is
    not installed, and each Python file the parser will drop, by side, with its cause. The graphs' :func:`coverage`
    is the full account; this is said up front, so nobody waits for the graphs to learn it. *read*: (side, path) to the
    file's bytes on that side, None when it has none."""
    languages = _languages()
    by_id = {plugin.id: plugin for plugin in languages.values()}
    out: list[str] = []
    for side, paths in (("head", [f.new_path for f in diff.files]), ("base", [f.old_path for f in diff.files])):
        for path in filter(None, paths):
            plugin = languages.get(PurePosixPath(path).suffix.lower())
            if plugin is None and not suffix(path):
                plugin = by_id.get(language_of_text(path, read(side, path) or b"") or "")
            if plugin is None:
                continue
            if not plugin.available():
                why = f"the {plugin.id} grammar is not installed"
            elif (
                plugin.id == "python" and (source := read(side, path)) is not None and (skip_reason(path, parse_tree(source)) == UNPARSABLE)
            ):
                why = _unparsable(source)
            else:
                continue
            out.append(f"{path} will not be in the {side} graph: {why}; the review reads it from its diff and text alone")
    return out


def empty_range(spec: str) -> str:
    return (
        f"the range {spec} has no changes: base and head hold the same tree (a wrong base or head? a base branch "
        "that already contains the change?)"
    )


def _why(plugin: LanguagePlugin, parsed: frozenset[str]) -> tuple[str, bool]:
    """Why a changed file of *plugin*'s language went unread, and whether the graph should have read it."""
    if not plugin.available():
        return f"the {plugin.id} grammar is not installed", True
    if plugin.id not in parsed:
        return f"{plugin.id} is not parsed in this repository (not run at its root, or disabled in .code-intel.toml)", True
    return f"a path rule leaves them out of the {plugin.id} index (an exclude pattern, or a build/vendor folder)", False


def _line(side: str, why: str, paths: list[str]) -> str:
    return (
        f"{len(paths)} changed source file(s) not in the {side} graph: {why} ({', '.join(paths[:5])}"
        f"{f' and {len(paths) - 5} more' if len(paths) > 5 else ''}). No graph check or graph context covers them: "
        "the review reads them from their diff and text alone"
    )


def _left_out(side: str, why: str, paths: list[str]) -> str:
    return f"{len(paths)} changed source file(s) not in the {side} graph, {UNREAD}: {why} (e.g. {paths[0]})"


def _languages() -> dict[str, LanguagePlugin]:
    """Every source extension a language plug-in reads, installed or not, mapped to its plug-in."""
    from pipeline.languages import discover

    return {ext.lower(): i.plugin for i in discover() if i.plugin is not None for ext in i.plugin.extensions}
