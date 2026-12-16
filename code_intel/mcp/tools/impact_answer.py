"""Answer-first impact: what breaks if X changes, in the order an agent acts on it.

The traversal is ``impact._batch_bfs`` (reverse CALLS, confidence tiers); this module only decides what to say:

1. one line with the size of the change: symbols, files, tests;
2. the production code affected, most certain first (tier, then hops), grouped by file, with names that the
   other tools accept back;
3. the tests to run, as files;
4. how complete the answer is: "no callers found" is not proof of safety, and a depth cut makes it a lower bound.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from code_intel.mcp.formatting import qualified_name_of, stable_key
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import _TIER_ORDER, _batch_bfs
from search.symbols import looks_like_test_path

#: Production symbols listed by default (all of them, up to ``_MAX_ALL``, with include=["all"]).
_DEFAULT_SHOWN = 15
_MAX_ALL = 200
_MAX_TEST_FILES = 10

def _n(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


_TIER_WORDS = {"WILL BREAK": "will break", "LIKELY AFFECTED": "likely affected", "MAY NEED TESTING": "may need testing"}


def _is_test(sym: dict[str, Any], symbols: Any) -> bool:
    entry = symbols.get(sym["id"]) if symbols is not None else None
    return entry.is_test if entry is not None else looks_like_test_path(sym["file_path"] or "")


def _more_callers_beyond(adapter: Any, frontier: list[str], seen: set[str]) -> bool:
    """True when symbols at the depth limit have callers the traversal did not reach."""
    if not frontier:
        return False
    if isinstance(adapter, ServingGraph):
        return adapter.more_callers(frontier, seen)
    rows = adapter.query(
        "MATCH (c:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE t.id IN $ids AND r.type = 'CALLS' RETURN DISTINCT c.id",
        {"ids": frontier},
    )
    return any(r[0] not in seen for r in rows)


def format_impact_answer(
    node_id: str,
    adapter: Any,
    max_depth: int = 3,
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
    affected = [dict(s, tier=t) for t in _TIER_ORDER for s in tiers[t]]
    prod = [s for s in affected if not _is_test(s, symbols)]
    tests = [s for s in affected if _is_test(s, symbols)]
    prod.sort(key=lambda s: (_TIER_ORDER.index(s["tier"]), *stable_key(s)))
    nearest: dict[str, tuple] = {}  # test file -> its closest test's key: the files to run, nearest first
    for s in tests:
        key = stable_key(s)
        if s["file_path"] not in nearest or key < nearest[s["file_path"]]:
            nearest[s["file_path"]] = key
    test_files = sorted(nearest, key=lambda f: (nearest[f][:2], f))
    files = {s["file_path"] for s in prod}

    parts: list[str] = [staleness_header] if staleness_header else []
    if not affected:
        parts.append(f"## Changing `{target}` [{loc}]: no callers found\n")
        parts.append(
            "Risk unknown, not zero: calls through dynamic dispatch, callbacks, reflection, strings or code outside "
            "this index are not seen. Check with `grep -rn` before assuming it is safe."
        )
        return "\n".join(parts)

    parts.append(
        f"## Changing `{target}` [{loc}] affects {_n(len(prod), 'symbol')} in {_n(len(files), 'file')}"
        + (f", and {_n(len(tests), 'test')} in {_n(len(test_files), 'file')}" if tests else ", and no tests")
        + "\n"
    )

    limit = _MAX_ALL if include and "all" in include else _DEFAULT_SHOWN
    shown = prod[:limit]
    by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in shown:
        by_file[s["file_path"]].append(s)
    for path, syms in by_file.items():  # files in the order of their most certain symbol
        parts.append(f"{path}")
        for s in syms:
            how = "direct caller" if s["depth"] == 1 else f"{s['depth']} hops"
            line = f":{s['start_line']}" if s["start_line"] is not None else ""
            parts.append(f"- `{qualified_name_of(s['id'], s['name'])}`{line} -- {_TIER_WORDS[s['tier']]} ({how})")
    if len(prod) > len(shown):
        parts.append(f"\n+{len(prod) - len(shown)} more production symbols: include=[\"all\"] lists them.")

    if test_files:
        listed = ", ".join(test_files[:_MAX_TEST_FILES])
        more = f" (+{len(test_files) - _MAX_TEST_FILES} more)" if len(test_files) > _MAX_TEST_FILES else ""
        parts.append(f"\nTests to run ({_n(len(test_files), 'file')}): {listed}{more}")

    deepest = [s["id"] for s in affected if s["depth"] == max_depth]
    if _more_callers_beyond(adapter, deepest, {s["id"] for s in affected} | {node_id}):
        parts.append(f"\nLower bound: the search stopped at {max_depth} hops and there are callers beyond; "
                     f"max_depth={max_depth + 2} goes further.")
    return "\n".join(parts)
