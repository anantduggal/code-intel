"""Answer-first impact: what breaks if X changes, in the order an agent acts on it.

The traversal is ``impact._batch_bfs`` (reverse CALLS, confidence tiers); this module only decides what to say:

1. one line with the size of the change: symbols, files, tests;
2. the production code affected, most certain first (then the fewest hops), grouped by file, with names that the
   other tools accept back;
3. the tests to run, as files;
4. how complete the answer is: "no callers found" is not proof of safety, and a depth that was asked for makes it a lower bound.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import file_id, is_fixture, is_rust_test, is_test_case
from code_intel.db import LINKS, among
from code_intel.dispatch import StoredFits, called_through
from code_intel.mcp.formatting import format_places, qualified_name_of, stable_key
from code_intel.mcp.serving import DECORATORS, METADATA, ServingGraph
from code_intel.mcp.tools.impact import (
    _TIER_ORDER,
    _batch_bfs,
    _seed_members,
    callees_by_depth,
    name_places,
    surest_first,
    through_text,
)
from search.symbols import looks_like_test_path
from search.text_repr import resolve_source_path

#: Production symbols and test files listed by default; include=["all"] lists every symbol and test.
_DEFAULT_SHOWN = 15
_DEFAULT_TEST_FILES = 10
#: Callees by depth: deepest walk, most listed, and lines of each callee's code shown.
MAX_CALLEE_DEPTH = 3
_CALLEES_SHOWN = 30
_CODE_LINES = 3
#: What an answer without a user says of the risk. No graph knows every call.
UNSEEN = "Risk unknown, not zero: calls through dynamic dispatch, callbacks, reflection, strings or code outside this index are not seen."


def _n(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


_TIER_WORDS = {"WILL BREAK": "will break", "LIKELY AFFECTED": "likely affected", "MAY NEED TESTING": "may need testing"}


def _is_test(sym: dict[str, Any], symbols: Any) -> bool:
    entry = symbols.get(sym["id"]) if symbols is not None else None
    return entry.is_test if entry is not None else looks_like_test_path(sym["file_path"] or "")


def _is_case(sym: dict[str, Any], adapter: Any) -> bool:
    """Whether what stands in test code is itself a test, by the rule of ``tests-for``: a helper, a fixture and a file that
    only imports the code are none."""
    info = NodeInfo(sym["id"], sym["name"], sym["kind"], sym["file_path"] or "", sym["start_line"], None, True)
    row = adapter.find_node(sym["id"]) if info.file_path.endswith((".rs", ".py")) else None
    if row is None or not row[DECORATORS]:
        return is_test_case(info, set())
    if info.file_path.endswith(".rs"):
        return is_test_case(info, {info.id} if is_rust_test(row[DECORATORS]) else set())
    file = file_id(info.file_path)
    fixture = is_fixture(row[DECORATORS], lambda: found[METADATA] if (found := adapter.find_node(file)) is not None else None)
    return is_test_case(info, set(), {info.id} if fixture else ())


def _more_callers_beyond(adapter: Any, frontier: list[str], seen: set[str]) -> bool:
    """True when symbols at the depth limit have callers the traversal did not reach."""
    if not frontier:
        return False
    if isinstance(adapter, ServingGraph):
        return adapter.more_callers(frontier, seen)
    frontier = [*frontier, *called_through(frontier, StoredFits(adapter))]
    rows = adapter.query(
        f"SELECT DISTINCT a.id FROM {LINKS} WHERE b.id {among('ids')} AND r.type = 'CALLS'",
        {"ids": frontier},
    )
    return any(r[0] not in seen for r in rows)


def _by_file(symbols: list[dict[str, Any]], cases: set[str] | None = None) -> list[str]:
    """The symbols, each with its line and how sure it is affected, under their files, in the order given. Of test code,
    with the tests in it (*cases*), what is no test says so, and a file is only the heading."""
    by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in symbols:
        by_file[s["file_path"]].append(s)
    lines: list[str] = []
    for path, syms in by_file.items():
        lines.append(f"{path}")
        for s in syms:
            if cases is not None and s["kind"] == "File":
                continue
            direct = "direct caller" if s["via"] == "CALLS" else "uses it directly"
            how = direct if s["depth"] == 1 else f"{s['depth']} hops"
            how += f" at {places}" if (places := format_places(s.get("called_at", []))) else ""
            how += f", {through_text(s['through'])}" if "through" in s else ""
            line = f":{s['start_line']}" if s["start_line"] is not None else ""
            helper = ", no test itself" if cases is not None and s["id"] not in cases else ""
            lines.append(f"- `{qualified_name_of(s['id'], s['name'])}`{line} -- {_TIER_WORDS[s['tier']]} ({how}{helper})")
    return lines


def format_impact_answer(
    node_id: str,
    adapter: Any,
    max_depth: int | None = None,
    staleness_header: str = "",
    symbols: Any = None,
    include: list[str] | None = None,
) -> str:
    row = adapter.find_node(node_id)
    if row is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    target = qualified_name_of(node_id, row[1])
    loc = f"{row[3]}:{row[4]}" if row[4] is not None else row[3]

    tiers = _batch_bfs(adapter, node_id, max_depth)
    name_places(adapter, tiers)
    affected = [dict(s, tier=t) for t in _TIER_ORDER for s in tiers[t]]
    prod = [s for s in affected if not _is_test(s, symbols)]
    tests = [s for s in affected if _is_test(s, symbols)]
    cases = [s for s in tests if _is_case(s, adapter)]
    prod.sort(key=surest_first)
    nearest: dict[str, tuple] = {}  # test file -> its closest test's key: the files to run, nearest first
    for s in tests:
        key = stable_key(s)
        if s["file_path"] not in nearest or key < nearest[s["file_path"]]:
            nearest[s["file_path"]] = key
    test_files = sorted(nearest, key=lambda f: (nearest[f][:2], f))
    order = {f: n for n, f in enumerate(test_files)}
    files = {s["file_path"] for s in prod}

    parts: list[str] = [staleness_header] if staleness_header else []
    if not affected:
        parts.append(f"## Changing `{target}` [{loc}]: no callers found\n")
        parts.append(f"{UNSEEN} Check with `grep -rn` before assuming it is safe.")
        return "\n".join(parts)

    held = f"{_n(len(cases), 'test')} in {_n(len({s['file_path'] for s in cases}), 'file')}"
    if not cases:
        held = f"test code in {_n(len(test_files), 'file')}" if test_files else "no tests"
    parts.append(f"## Changing `{target}` [{loc}] affects {_n(len(prod), 'symbol')} in {_n(len(files), 'file')}" + f", and {held}\n")

    everything = include is not None and "all" in include
    shown = prod if everything else prod[:_DEFAULT_SHOWN]
    parts += _by_file(shown)
    depth = f", max_depth={max_depth}" if max_depth is not None else ""
    all_of_it = f'`impact(symbol="{node_id}"{depth}, include=["all"])`'
    if len(prod) > len(shown):
        parts.append(f"… {_n(len(prod) - len(shown), 'more production symbol')}: {all_of_it}")

    if test_files:
        listed = test_files if everything else test_files[:_DEFAULT_TEST_FILES]
        parts.append(f"\nTests to run ({_n(len(test_files), 'file')}): {', '.join(listed)}")
        if everything:
            parts += _by_file(sorted(tests, key=lambda s: (order[s["file_path"]], stable_key(s))), {s["id"] for s in cases})
        else:
            left = [_n(len(test_files) - len(listed), "more test file")] if len(test_files) > len(listed) else []
            left += [f"{_n(len(cases), 'test')} by file and line"] if cases else []
            parts += [f"… {', and '.join(left)}: {all_of_it}"] if left else []

    if max_depth is None:
        return "\n".join(parts)
    # Code that builds the object is "direct" but was found one hop further, so at 2 hops its callers were not searched.
    last = (1, 2) if max_depth == 2 else (max_depth,)
    deepest = [s["id"] for s in affected if s["depth"] in last]
    searched = {node_id, *_seed_members(adapter, node_id), *(s["id"] for s in affected)}
    if _more_callers_beyond(adapter, deepest, searched):
        parts.append(
            f"\nLower bound: the search stopped at {max_depth} hops and there are callers beyond; "
            f'`impact(symbol="{node_id}")` searches to the end.'
        )
    return "\n".join(parts)


def _code_lines(roots: dict[str, Path], file_path: str, start_line: int | None, cache: dict[str, list[str]]) -> list[str]:
    """The first :data:`_CODE_LINES` lines of a definition, from the source the graph was built from (the longest
    source-root prefix of its path); none when the file is not on disk."""
    if start_line is None or not roots:
        return []
    if file_path not in cache:
        path = resolve_source_path(file_path, roots)
        try:
            cache[file_path] = path.read_text(errors="replace").splitlines() if path is not None else []
        except OSError:
            cache[file_path] = []
    return [line.rstrip() for line in cache[file_path][start_line - 1 : start_line - 1 + _CODE_LINES]]


def format_callees(
    node_id: str,
    adapter: Any,
    max_depth: int = 2,
    staleness_header: str = "",
    roots: dict[str, Path] | None = None,
) -> str:
    """What X calls, and what those call, up to *max_depth* (1 to :data:`MAX_CALLEE_DEPTH`) calls away, nearest
    first, each with file:line and the first lines of its code: the downstream half of a change's reach."""
    row = adapter.find_node(node_id)
    if row is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    target = qualified_name_of(node_id, row[1])
    loc = f"{row[3]}:{row[4]}" if row[4] is not None else row[3]
    depth = max(1, min(int(max_depth), MAX_CALLEE_DEPTH))
    found = callees_by_depth(adapter, node_id, depth)
    parts: list[str] = [staleness_header] if staleness_header else []
    if not found:
        parts.append(f"## `{target}` [{loc}] calls nothing in this index\n")
        parts.append("Calls through dynamic dispatch, callbacks, strings or code outside this index are not seen.")
        return "\n".join(parts)
    per_depth = ", ".join(f"{sum(c['depth'] == d for c in found)} at depth {d}" for d in range(1, depth + 1))
    possible = sum(c["possible"] for c in found)
    more = f" and may run {possible} more" if possible else ""
    parts.append(f"## `{target}` [{loc}] calls {_n(len(found) - possible, 'symbol')}{more} within {depth} calls ({per_depth})\n")
    cache: dict[str, list[str]] = {}
    for c in found[:_CALLEES_SHOWN]:
        line = f":{c['start_line']}" if c["start_line"] is not None else ""
        doubt = f" (possible{', ' + through_text(c['through']) if 'through' in c else ''})" if c["possible"] else ""
        parts.append(f"- depth {c['depth']}: `{qualified_name_of(c['id'], c['name'])}` {c['file_path']}{line}{doubt}")
        parts += [f"    | {code}" for code in _code_lines(roots or {}, c["file_path"] or "", c["start_line"], cache)]
    if len(found) > _CALLEES_SHOWN:
        parts.append(f"\n+{len(found) - _CALLEES_SHOWN} more callees: a smaller max_depth, or impact on one of them.")
    return "\n".join(parts)
