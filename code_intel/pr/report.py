"""One report for a diff: what changed, what it can break, and what to check before merging.

It is the single source for ``code-intel diff-impact``, ``code-intel prepush`` and the pull-request comment, so the
three always agree. Input: a graph built at the diff's new side, plus the diff itself. Output: a JSON-ready dict.

Sections:
- ``changed``: the Function / Method / Class whose lines the diff touches (see ``review.touched``); ``text`` when only
  its docstring, comments or layout changed: listed, and its tests are, but nothing depends on it
- ``tiers``: everything that depends on them (impact BFS), each symbol once at its most severe tier, with ``why`` it will break or may not fit, and
  whether it is ``unread``: it may be a break, and nobody can tell from the text
- ``outside_callers``: direct dependents the diff did not touch -- the code a reviewer has not seen
- ``importers``: files that import changed code, or what uses it, and do nothing with it outside of functions but hand it on
  (``export default price``); one that uses it there, or whose import breaks, stands in the tiers instead
- ``dead_code``: changed symbols the graph finds unreachable (``new`` when the diff added them)
- ``hubs``: changed symbols with many callers, and the tests that reach them (``tests_for``, any signal)
- ``tests``: test files to run: tests with a direct path to the change (``tests_for``), then test files the diff edits
- ``test_commands``: how to run them (``run``), each language by its own runner; ``notes``: by the command what its reader has to know;
  ``by_hand``: those of a language that has none here;
  ``left_out``: how many the commands do not run, since they are more than :data:`TESTS_IN_COMMANDS`
- ``removed``: definitions the diff deletes that the graph no longer has or that code still uses: where that code breaks
  (``referenced_by``), where another definition of the name answers now (``rebound``; the symbols around both are in the
  tiers too, ``via`` REMOVED), and where the code does not settle it (``unclear``)
- ``fields``: the fields of a class, and the constants and variables of a file, that changed: who sets and who reads them
- ``notes``: what of the diff the sections above do not cover: a file that could not be read, code at module level
"""

from __future__ import annotations

import json
import time
from functools import cache, partial
from pathlib import Path
from typing import Any

from code_intel.advanced.graphview import MemoryView, as_view
from code_intel.advanced.resolve import NodeInfo, node_infos
from code_intel.advanced.tests_for import (
    Leads,
    ReadText,
    SelectedTest,
    Selector,
    Source,
    commands_for_files,
    imports_of,
    is_test_file,
    runnable_test_file,
)
from code_intel.cli_graph.queries import (
    TIER_KEYS,
    _slim,
    sort_affected,
)
from code_intel.db import GraphStore, among
from code_intel.mcp.formatting import because
from code_intel.mcp.tools.impact import _TIER_ORDER, _TIER_WILL_BREAK, _is_test_path
from code_intel.pr.change_impact import Change, dependents, read_change
from code_intel.pr.diff import (
    FileDiff,
    line_in_diff,
    read_diff,
)
from code_intel.pr.python_tests import PythonCollection
from code_intel.review.snapshot import tracked_at, working_files
from code_intel.review.sources import WORKTREE, read_listed, read_text
from pipeline.languages import all_extensions
from pipeline.languages.of_file import suffix

#: A changed symbol with at least this many direct callers is a hub.
HUB_MIN_CALLERS = 8
#: Symbols listed per section in rendered output (JSON keeps everything).
DISPLAY_LIMIT = 15
#: Test files that the commands run.
TESTS_IN_COMMANDS = 25


def _meta(adapter: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    if not ids:
        return {}
    rows = adapter.query(f"SELECT id, metadata FROM CodeNode WHERE id {among('ids')}", {"ids": ids})
    out: dict[str, dict[str, Any]] = {}
    for nid, meta in rows:
        try:
            out[nid] = json.loads(meta) if meta else {}
        except (TypeError, ValueError):
            out[nid] = {}
    return out


def _test_files(hits: list[SelectedTest]) -> list[str]:
    """The distinct files of ``hits``, in tests_for's rank order (closest first)."""
    return list(dict.fromkeys(h.node.file_path for h in hits))


def tests_to_run(selector: Selector, targets: list[NodeInfo], diffs: list[FileDiff]) -> tuple[list[str], list[SelectedTest]]:
    """Test files to run for ``targets``: those with a direct path to them, closest first, then test files the diff
    edits; and the tests in them that have such a path, but for the edited files: these run whole, since the edit can be in another test.

    The selection is ``tests_for``'s, the same as ``code-intel tests-for``. Only direct paths are kept (no hop
    through an object of a class, no name match): on click 8.3.2 → 8.3.3 they list 16 of the 17 test files that run
    the change, at precision 0.89. Every signal would list about half of click's suite. The selector reads
    fixtures' source from the repository, as ``code-intel tests-for`` does.
    """
    hits = [h for h in (selector.select(targets) if targets else []) if h.depth is not None and not h.may]
    listed, edited = _test_files(hits), _edited_tests(diffs, selector.source)
    return listed + [f for f in edited if f not in listed], [h for h in hits if h.node.file_path not in edited]


def tests_reaching(selector: Selector, target: NodeInfo) -> list[str]:
    """Test files that reach ``target`` by any of tests_for's signals, closest first; empty: no test reaches it."""
    return _test_files(selector.select([target]))


def _test_commands(tests: list[str], hits: list[SelectedTest], repo: Path, head: str, follow: Leads) -> dict[str, Any]:
    """The report's ``test_commands``. What tells how a project runs its tests is read where the diff ends, at the commit *head* or in the
    working tree, and where an import leads in the graph, which is of that side."""
    given = tests[:TESTS_IN_COMMANDS]
    if head == WORKTREE:
        run, by_hand = commands_for_files(given, hits, roots={"": repo}, follow=follow)
    else:
        source, listed = partial(read_text, repo, head), partial(tracked_at, repo, head)
        run, by_hand = commands_for_files(given, hits, read_text=source, listed=listed, follow=follow)
    notes = {command: note for command, note in run.items() if note}
    return {"run": [*run], "notes": notes, "by_hand": by_hand, "left_out": len(tests) - len(given)}


def _edited_tests(diffs: list[FileDiff], source: Source) -> list[str]:
    """Test files the diff adds or edits, sorted: code, and not what a test reads (``tests/data/orders.json``)."""
    code = all_extensions()
    paths = {d.path for d in diffs if d.path and d.status != "deleted" and suffix(d.path) in code}
    return sorted(path for path in paths if (_is_test_path(path) or is_test_file(path)) and not source.is_test_data(path))


def _selection_graph(adapter: Any) -> Any:
    """What the report's test selection walks: an in-memory view of the graph in the database that the adapter opened, or the
    adapter itself when it is no file.

    The selection takes a few hundred graph reads per changed symbol. From memory each is a dict lookup, not a query, and the
    tests are the same: the two views answer every read alike (test_advanced_tests_for)."""
    return MemoryView(adapter.read()) if isinstance(adapter, GraphStore) else adapter


def _test_source(repo: Path, head: str) -> ReadText:
    if head != WORKTREE:
        return cache(partial(read_text, repo, head))

    files = working_files(repo)

    @cache
    def text(path: str) -> str | None:
        data = read_listed(repo, path, files)
        return data.decode("utf-8", errors="replace") if data is not None else None

    return text


def build_report(
    adapter: Any,
    repo: str,
    spec: str | None = None,
    depth: int = 3,
) -> dict[str, Any]:
    """Build the report for the diff ``spec`` names in ``repo``."""
    t0 = time.perf_counter()
    diffs = read_diff(repo, spec)
    change = read_change(adapter, repo, spec)
    changed, removed = change.changed, change.removed
    tiers, outside, importers = _affected(adapter, change, diffs, depth)
    read_by = sorted({user for f in change.fields for user in f.get("used_by", ())} - {c["id"] for c in changed})
    infos = node_infos(adapter, [*(c["id"] for c in changed), *read_by])
    # One selection for the tests to run and every hub: each source file and test fact is read once, not per hub.
    view = as_view(_selection_graph(adapter))
    source = _test_source(Path(repo), change.head)
    collection = PythonCollection(view, source)
    selector = Selector(view, read_text=source, python_cases=collection.collected)
    # Tests, though, may read a docstring: click prints it as help.
    tests, hits = tests_to_run(selector, [infos[c["id"]] for c in changed] + [infos[user] for user in read_by], diffs)
    # A test without a name of its own (``test("base", () => ...)``) is its file to the graph.
    reading = [ref["file_path"] for f in change.fields if not f["class"] for ref in (*(f["read_at"] or ()), *(f["set_at"] or ()))]
    read_tests = (path for path in reading if (collection.discovers(path) if path.endswith(".py") else runnable_test_file(path, selector.source)))
    tests = list(dict.fromkeys([*tests, *read_tests]))
    tests = [path for path in tests if not path.endswith(".py") or collection.may_collect(path)]
    dead, hubs = _dead_and_hubs(adapter, changed, infos, selector)
    files = _files(diffs)
    return {
        "spec": spec or "HEAD (working tree)",
        "files": files,
        "changed": [{k: c.get(k) for k in _CHANGED_KEYS} for c in changed],
        "tiers": tiers,
        "counts": _counts(tiers, changed, outside, files, removed.listed, importers, dead, hubs),
        "outside_callers": outside,
        "importers": sorted(importers, key=lambda r: r["file_path"] or ""),
        "dead_code": dead,
        "hubs": hubs,
        "tests": tests,
        "test_commands": _test_commands(tests, hits, Path(repo), change.head, imports_of(selector.view)),
        "removed": removed.listed,
        "fields": change.fields,
        "notes": change.notes,
        "depth": depth,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


_CHANGED_KEYS = ("id", "name", "kind", "file_path", "start_line", "end_line", "change", "lines_changed", "callers", "dead_status", "is_test")
_SYMBOL_KEYS = ("id", "name", "kind", "file_path", "start_line")


def _files(diffs: list[FileDiff]) -> list[dict[str, Any]]:
    return [{"path": d.path or d.old_path, "status": d.status, "added": d.added_lines, "removed": d.removed_lines} for d in diffs]


def _affected(
    adapter: Any, change: Change, diffs: list[FileDiff], depth: int
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """What depends on the changed code or still uses what was removed, by tier; the direct callers outside the diff; the files
    that only import it (kept apart unless that import breaks). A changed symbol is a dependent only when it breaks."""
    merged = dependents(adapter, change, depth).merged
    code = {c["id"]: c["name"] for c in change.code}
    name_of = code | change.removed.names
    edited = {c["id"] for c in change.changed}
    tiers: dict[str, list[dict[str, Any]]] = {TIER_KEYS[t]: [] for t in _TIER_ORDER}
    outside: list[dict[str, Any]] = []
    importers: list[dict[str, Any]] = []
    for sid, entry in merged.items():
        if sid in code and entry["sym"]["via"] != "REMOVED" and TIER_KEYS[entry["tier"]] != "will_break":
            continue
        row = _row(entry, name_of, diffs, edited)
        if row["tier"] == "will_break" and change.judge is not None:
            sym = entry["sym"]
            sites = []
            for seed, reason in entry["why"].get(_TIER_WILL_BREAK, {}).items():
                common = {"symbol": seed, "target_name": name_of.get(seed, seed), "path": sym["file_path"], "side": "RIGHT"}
                occurrences = change.judge.breaking_occurrences(seed, sym)
                removed = change.removed.users.get(sid, {}).get("removed_at", {}).get(seed, ())
                sites.extend(
                    common | {"line": line, "column": None, "rule": "removed-still-referenced", "reason": reason, "where": where}
                    for line, where in removed
                )
                sites.extend(
                    common | {"line": line, "column": column, "rule": rule, "reason": said.why}
                    for (line, column, rule), said in occurrences.items()
                )
                if not occurrences and not removed:
                    sites.append(common | {"line": None, "column": None, "reason": reason, "rule": ""})
            row["broken_occurrences"] = sites
        if "apart" in entry["sym"] and row["tier"] != "will_break":
            importers.append(row)
            continue
        tiers[row["tier"]].append(row)
        if entry["sym"]["depth"] == 1 and not row["in_diff"]:
            outside.append(row)
    outside.sort(key=_outside_order)
    return {key: sort_affected(rows) for key, rows in tiers.items()}, outside, importers


def _row(entry: dict[str, Any], name_of: dict[str, Any], diffs: list[FileDiff], edited: set[str]) -> dict[str, Any]:
    """One dependent: the symbol, its tier, the changed symbols it reaches, and whether the diff touches it."""
    sym = entry["sym"]
    lines = [place[0] for place in sym.get("called_at", ())] if sym.get("kind") == "File" else []  # each is as far from the others as a caller is
    return {
        **_slim(sym),
        "tier": TIER_KEYS[entry["tier"]],
        "why": because(sym, name_of).removeprefix(": "),
        "unread": bool(entry.get("unread")) and entry["tier"] == "MAY NOT FIT",
        "reaches": sorted(name_of.get(r, r) for r in entry["roots"]),
        "in_diff": sym["id"] in edited or all(line_in_diff(diffs, sym["file_path"], line) for line in lines or [sym["start_line"]]),
    }


_TIER_RANK = {k: i for i, k in enumerate(TIER_KEYS.values())}


def _outside_order(r: dict[str, Any]) -> tuple[Any, ...]:
    """Callers outside the diff: code before tests, the worst tier first, then the most confident, then by place."""
    return (r["is_test"], _TIER_RANK[r["tier"]], -r["confidence"], r["file_path"] or "", r["start_line"] or 0)


def _dead_and_hubs(
    adapter: Any, changed: list[dict[str, Any]], infos: dict[str, NodeInfo], selector: Selector
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The changed symbols the graph calls dead, and the hubs (many callers) with the tests that reach them. Sets
    each changed symbol's dead_status."""
    meta = _meta(adapter, [c["id"] for c in changed])
    dead: list[dict[str, Any]] = []
    hubs: list[dict[str, Any]] = []
    for c in changed:
        m = meta.get(c["id"], {})
        c["dead_status"] = m.get("dead_status", "alive")
        if c["dead_status"] == "dead" and not c.get("is_test") and not _is_test_path(c["file_path"]):
            dead.append({**{k: c[k] for k in _SYMBOL_KEYS}, "new": c["change"] == "added", "reason": m.get("dead_reason", "")})
        if c["callers"] >= HUB_MIN_CALLERS and c["change"] != "text" and not c.get("is_test"):
            reached = tests_reaching(selector, infos[c["id"]])
            hubs.append({**{k: c[k] for k in _SYMBOL_KEYS}, "callers": c["callers"], "tests": reached[:5], "untested": not reached})
    hubs.sort(key=lambda h: (-h["callers"], h["file_path"]))
    return dead, hubs


def _counts(
    tiers: dict[str, list[dict[str, Any]]],
    changed: list[dict[str, Any]],
    outside: list[dict[str, Any]],
    files: list[dict[str, Any]],
    removed: list[dict[str, Any]],
    importers: list[dict[str, Any]],
    dead: list[dict[str, Any]],
    hubs: list[dict[str, Any]],
) -> dict[str, int]:
    counts = {k: len(v) for k, v in tiers.items()}
    return {
        **counts,
        "affected": sum(counts.values()),
        "changed": len(changed),
        "outside_callers": len(outside),
        "files": len(files),
        "removed": len(removed),
        "importing_files": len(importers),
        "removed_referenced": sum(1 for r in removed if r["referenced_by"]),
        "unclear_uses": sum(len(ref["lines"]) for r in removed for ref in r["unclear"]),
        "new_dead": sum(1 for d in dead if d["new"]),
        "untested_hubs": sum(1 for h in hubs if h["untested"]),
    }
