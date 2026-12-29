"""Answer-first impact: what breaks if X changes, in the order an agent acts on it.

The traversal is ``impact._batch_bfs`` (reverse CALLS, confidence tiers); this module only decides what to say:

1. one line with the size of the change: symbols, files, tests;
2. the production code affected, most certain first (then the fewest hops), grouped by file, with names that the
   other tools accept back;
3. the tests to run, as files;
4. how complete the answer is: "no callers found" is not proof of safety, and a depth that was asked for leaves farther callers out.
"""

from __future__ import annotations

import functools
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import file_id, is_fixture, is_rust_test, is_test_case
from code_intel.constants import PYTHON_PROTOCOL_ENTRY
from code_intel.db import DEPENDENCY_LINKS, GraphStore, among
from code_intel.dispatch import StoredFits, called_through
from code_intel.mcp.code import Source
from code_intel.mcp.formatting import (
    ROOM_OF_LINES,
    EveryLine,
    counted,
    format_places,
    format_self_calls,
    lines_left,
    qualified_name_of,
    stable_key,
    stored_entry_source,
)
from code_intel.mcp.room import Place, Room
from code_intel.mcp.serving import DECORATORS, METADATA, ServingGraph
from code_intel.mcp.tools.impact import (
    _seed_members,
    _surest_and_nearest,
    callees_by_depth,
    self_calls,
    through_text,
    who_reaches,
)
from code_intel.mcp.tools.unexplained import OF_SETTINGS, unexplained, whole
from code_intel.models import is_aside
from pipeline.languages.of_file import suffix
from search.symbols import looks_like_test_path
from search.text_repr import resolve_source_path

#: Callees by depth: deepest walk, most listed, and lines of each callee's code shown.
MAX_CALLEE_DEPTH = 3
_CALLEES_SHOWN = 30
_CODE_LINES = 3
#: What an answer without a user says of the risk. No graph knows every call.
UNSEEN = "Risk unknown, not zero: calls through dynamic dispatch, callbacks, reflection, strings or code outside this index are not seen."
#: Of a row, the ones it uses on the way that are named.
_WAYS_SHOWN = 4


_TIER_WORDS = {"LIKELY AFFECTED": "likely affected", "MAY NEED TESTING": "may need testing"}


def _is_test(sym: dict[str, Any], symbols: Any) -> bool:
    entry = symbols.get(sym["id"]) if symbols is not None else None
    return entry.is_test if entry is not None else looks_like_test_path(sym["file_path"] or "")


def _makes_a_fixture(adapter: Any, decorators: str, file: str) -> bool:
    """Whether these decorators make a function of the file a fixture, which its imports say."""
    return is_fixture(decorators, lambda: found[METADATA] if (found := adapter.find_node(file)) is not None else None)


def _is_case(sym: dict[str, Any], adapter: Any, makes_a_fixture: Callable[[str, str], bool]) -> bool:
    """Whether what stands in test code is itself a test, by the rule of ``tests-for``: a helper, a fixture and a file that
    only imports the code are none."""
    info = NodeInfo(sym["id"], sym["name"], sym["kind"], sym["file_path"] or "", sym["start_line"], None, True)
    row = adapter.find_node(sym["id"]) if suffix(info.file_path) in ("", ".rs", ".py") else None
    if row is None or not row[DECORATORS]:
        return is_test_case(info, set())
    if info.file_path.endswith(".rs"):
        return is_test_case(info, {info.id} if is_rust_test(row[DECORATORS]) else set())
    fixture = makes_a_fixture(row[DECORATORS], file_id(info.file_path))
    return is_test_case(info, set(), {info.id} if fixture else ())


def _more_callers_beyond(adapter: Any, frontier: list[str], seen: set[str]) -> bool:
    """True when symbols at the depth limit have callers the traversal did not reach."""
    if not frontier:
        return False
    if isinstance(adapter, ServingGraph):
        return adapter.more_callers(frontier, seen)
    frontier = [*frontier, *called_through(frontier, StoredFits(adapter))]
    rows = adapter.query(
        f"SELECT DISTINCT a.id FROM {DEPENDENCY_LINKS} WHERE b.id {among('ids')} AND r.type = 'CALLS'",
        {"ids": frontier},
    )
    return any(r[0] not in seen for r in rows)


def _by_file(symbols: list[dict[str, Any]], at: dict[str, str], cases: set[str] | None = None) -> list[tuple[str, list[Place]]]:
    """The symbols, each with its line and how sure it is affected, in the order given: a text for each, and its place. The first of a
    file stands under the file's name. *at*: the lines of the direct users, :class:`EveryLine`. Of test code, with the tests in it (*cases*), what
    is no test says so, and a file whose own lines are not in *at* is only that name."""
    blocks: list[tuple[str, list[Place]]] = []
    under = None
    for s in symbols:
        path = s["file_path"]
        lines = [path] if path != under else []
        under = path
        if cases is None or s["kind"] != "File" or at.get(s["id"]):
            is_sure = s["tier"] not in _TIER_WORDS
            calls = s["via"] == "CALLS" and s["kind"] != "File"  # a file has the line of its import, too
            direct = ("calls it directly" if is_sure else "direct caller") if calls else "uses it directly"
            how = direct if s["depth"] == 1 else f"{s['depth']} hops{_via(s)}"
            how += f" at {places}" if (places := at.get(s["id"]) or format_places(s.get("called_at", []))) else ""
            how += f", {through_text(s['through'])}" if "through" in s else ""
            line = f":{s['start_line']}" if s["start_line"] is not None else ""
            how += ", possible" if s.get("possible") else ""
            helper = ", no test itself" if cases is not None and s["id"] not in cases and s["kind"] != "File" else ""
            said = f"{how}{helper}" if is_sure else f"{_TIER_WORDS[s['tier']]} ({how}{helper})"
            lines.append(f"- `{qualified_name_of(s['id'], s['name'])}`{line} -- {said}")
        if lines:
            blocks.append(("\n".join(lines), [(path, s["start_line"] or 1)]))
    return blocks


def _together(symbols: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The symbols of each file together, the files in the order of their first one."""
    files = {path: n for n, path in enumerate(dict.fromkeys(s["file_path"] for s in symbols))}
    return sorted(symbols, key=lambda s: files[s["file_path"]])


def _via(row: dict[str, Any]) -> str:
    """Whom a row beyond the first step uses on the way, each with where it stands and the lines where it is used."""
    ways = []
    for on, places in row.get("next", ())[:_WAYS_SHOWN]:
        path, _, _ = on["id"].partition(":")
        line = f":{on['start_line']}" if on.get("start_line") is not None else ""
        at = format_places([place[:2] for place in places])
        ways.append(f"`{qualified_name_of(on['id'], on.get('name', ''))}` [{path}{line}]{f' at {at}' if at else ''}")
    left = len(row.get("next", ())) - len(ways)
    return f" via {', '.join(ways)}{f' and {left} more' if left > 0 else ''}" if ways else ""


def format_impact_answer(
    node_id: str,
    adapter: Any,
    max_depth: int | None = None,
    staleness_header: str = "",
    symbols: Any = None,
    include: list[str] | None = None,
    source: Source | None = None,
    store: GraphStore | None = None,
) -> str:
    """``source`` and ``store``: the files of the project, and where the graph is asked about their text. Without them the answer is what
    the graph alone knows, and never whole."""
    row = adapter.find_node(node_id)
    if row is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    target = qualified_name_of(node_id, row[1])
    loc = f"{row[3]}:{row[4]}" if row[4] is not None else row[3]
    entry = stored_entry_source(row[METADATA], row[3], row[4])

    affected, shape = who_reaches(node_id, adapter, max_depth)
    prod = [s for s in affected if not _is_test(s, symbols)]
    tests = [s for s in affected if _is_test(s, symbols)]
    makes_a_fixture = functools.cache(functools.partial(_makes_a_fixture, adapter))  # a file can have hundreds of tests, and as many imports
    cases = [s for s in tests if _is_case(s, adapter, makes_a_fixture)]
    prod.sort(key=_surest_and_nearest)
    nearest: dict[str, tuple] = {}  # test file -> its closest test's key: the files to run, nearest first
    for s in tests:
        key = stable_key(s)
        if s["file_path"] not in nearest or key < nearest[s["file_path"]]:
            nearest[s["file_path"]] = key
    test_files = sorted(nearest, key=lambda f: (nearest[f][:2], f))
    order = {f: n for n, f in enumerate(test_files)}
    files = {s["file_path"] for s in prod}

    parts: list[str] = [staleness_header] if staleness_header else []
    beside = unexplained(node_id, affected, max_depth, adapter, source, store)
    recursion = format_self_calls(row[3], self_calls(adapter, node_id))
    if not affected and not shape:
        users = "nobody found that sets or reads it" if is_aside(node_id) else "0 callers found" if recursion else "no callers found"
        parts.append(f"## Changing `{target}` [{loc}]: {users}\n")
        if entry.startswith(PYTHON_PROTOCOL_ENTRY):
            parts.append(entry)
        if recursion:
            parts.append(recursion)
        parts += beside.told()
        checked = f"No {'other ' if beside.inside_itself else ''}line of code{'' if beside.only_have_its_name else OF_SETTINGS} in the project names it, but for imports." if beside.whole else "Check with `grep -rn` before assuming it is safe."
        rest = (beside.lines_without_a_link, beside.lines_beside_the_code, beside.handed_on, beside.not_looked_at, beside.not_in_the_graph)
        is_told = any(rest) or beside.asked_by_text
        parts.append(f"{UNSEEN}{'' if is_told else f' {checked}'}")
        return "\n".join(parts)

    held = f"{counted(len(cases), 'test')} in {counted(len({s['file_path'] for s in cases}), 'file')}"
    if not cases:
        held = f"test code in {counted(len(test_files), 'file')}" if test_files else "no tests"
    possible = sum(s.get("possible", False) for s in prod)
    doubt = f", {possible} of them only possible" if possible else ""
    parts.append(f"## Changing `{target}` [{loc}] affects {counted(len(prod), 'symbol')} in {counted(len(files), 'file')}{doubt}, and {held}\n")
    if entry.startswith(PYTHON_PROTOCOL_ENTRY):
        parts.append(entry)

    if recursion:
        parts.append(recursion)
    tested = sorted(tests, key=lambda s: (order[s["file_path"]], stable_key(s)))
    are_cases = {s["id"] for s in cases}
    of_prod, of_tests = _by_file(_together(prod), {}), _by_file(tested, {}, are_cases)
    left = Room().left - _size(of_prod) - _size(of_tests)
    everything = (include is not None and "all" in include) or left >= 0
    if left < 0:  # with or without them it is not whole, or is to have everything
        left = 2 * ROOM_OF_LINES
    its = EveryLine.of((s for s in prod if s["depth"] == 1), min(left, ROOM_OF_LINES))
    if everything:  # the lines of the program have what its rows leave, and those of the tests what these leave: they push nothing out
        left += _size(of_prod) - _size(of_prod := _by_file(_together(prod), its.at))
    of_its_tests = _lines_of_tests(tested, min(left, ROOM_OF_LINES) if everything else 0)
    of_tests = _by_file(tested, of_its_tests.at, are_cases)
    shapes, of_shapes = _only_its_shape(shape)
    last = [*shapes, *lines_left(its.left + of_its_tests.left + of_shapes, node_id), *beside.told(), *_beyond(node_id, adapter, max_depth, affected)]
    if everything and affected:
        far = "to the end" if max_depth is None else f"up to {counted(max_depth, 'step')}"
        only_the_word = bool(beside.only_have_its_name or beside.only_have_a_users_name)
        head = whole(f" {far}, tests among it", affected, beside.asked_by_text, only_the_word) if beside.whole else f"All that the graph has {far}, tests among it"
        parts.append(f"{head}. Each row beyond the first step names whom it uses on the way (via).\n")
    if not everything:  # as much as an answer holds, the surest and nearest first, and the rest by file and line
        return "\n".join([*parts, *_in_room(_by_file(prod, its.at), of_tests, test_files), *last])
    parts += [block for block, _ in of_prod]
    if test_files:
        parts += [f"\nTests to run ({counted(len(test_files), 'file')}): {', '.join(test_files)}", *(block for block, _ in of_tests)]
    return "\n".join(parts + last)


def _size(blocks: list[tuple[str, list[Place]]]) -> int:
    return sum(len(block) + 1 for block, _ in blocks)


def _lines_of_tests(tested: list[dict[str, Any]], room: int) -> EveryLine:
    """The lines of the direct users in test code. A file that uses the symbol outside of any test, or in one without a name as in TypeScript, has
    a row for them, while there is ``room`` for it."""
    direct, left, its_row = list[dict[str, Any]](), Counter[str](), 80  # the characters of a row beside its name and its lines
    for s in tested:
        if s["depth"] != 1 or not s.get("called_at"):
            continue
        if s["kind"] == "File":
            if (row := its_row + len(s["name"]) + len(format_places(s["called_at"]))) > room:
                left[s["file_path"]] += len({place[0] for place in s["called_at"]})
                continue
            room -= row
        direct.append(s)
    its = EveryLine.of(direct, room)
    return EveryLine(its.at, its.left + left)


def _only_its_shape(rows: list[dict[str, Any]]) -> tuple[list[str], Counter[str]]:
    """Those that need the signature alone, by file, and how many of their lines had no room."""
    if not rows:
        return [], Counter()
    blocks: list[tuple[str, list[Place]]] = []
    under, lines = None, EveryLine.of({**row, "called_at": [place[:2] for place in row["called_at"]]} for row in rows)
    for row in rows:
        at = lines.at[row["id"]]
        path, line = row["file_path"], f":{row['start_line']}" if row["start_line"] is not None else ""
        heading = f"{path}\n" if path != under else ""
        under = path
        blocks.append((f"{heading}- `{qualified_name_of(row['id'], row['name'])}`{line}{f' at {at}' if at else ''}", [(path, row["start_line"] or 1)]))
    head = (
        f"\n{counted(len(rows), 'place')} only need{'s' if len(rows) == 1 else ''} its shape and run{'s' if len(rows) == 1 else ''} nothing: a value is "
        "taken as an interface there, or a type implements one. A changed signature breaks it:"
    )
    return [head, *Room().show(blocks, "impact")], lines.left


def impact_of_each(
    asked: str,
    ids: list[str],
    adapter: Any,
    max_depth: int | None,
    staleness_header: str,
    symbols: Any,
    include: list[str] | None,
    source: Source | None = None,
    store: GraphStore | None = None,
) -> str | None:
    """One answer for a name of several symbols, each under a heading of its own. None where all of them have no room in it: that is asked first
    of the graph alone, for the lines that no link explains take a search of the files and only make an answer longer."""
    told = list[str]()
    for files, graph in ((None, None), (source, store)):
        told, room = [f"`{asked}` names {len(ids)} symbols, each under a heading of its own."], Room().left
        for node_id in ids:
            told.append(format_impact_answer(node_id, adapter, max_depth, symbols=symbols, include=include, source=files, store=graph))
            room -= len(told[-1])
            if room < 0:
                return None
    return staleness_header + "\n\n".join(told)


def _in_room(of_prod: list[tuple[str, list[Place]]], of_tests: list[tuple[str, list[Place]]], test_files: list[str]) -> list[str]:
    """The production symbols and the tests as far as there is room, the nearest first, and the rest by file and line."""
    room = Room()
    parts = room.show(of_prod, "impact")
    if test_files:
        parts += [f"\nTests to run ({counted(len(test_files), 'file')}):", *room.show(of_tests, "impact")]
    return parts


def _beyond(node_id: str, adapter: Any, max_depth: int | None, affected: list[dict[str, Any]]) -> list[str]:
    """That there is more, where a depth was asked for and callers stand beyond it."""
    if max_depth is None:
        return []
    deepest = [s["id"] for s in affected if s["depth"] == max_depth]
    searched = {node_id, *_seed_members(adapter, node_id), *(s["id"] for s in affected)}
    if _more_callers_beyond(adapter, deepest, searched):
        return [f"\nUsers farther away than {counted(max_depth, 'step')} are left out, as asked."]
    return []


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
    *,
    include_self: bool = True,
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
    recursion = format_self_calls(row[3], self_calls(adapter, node_id)) if include_self else ""
    if not found:
        parts.append(f"## `{target}` [{loc}] calls no other symbol in this index\n" if recursion
                     else f"## `{target}` [{loc}] calls nothing in this index\n")
        if recursion:
            parts.append(recursion)
        parts.append("Calls through dynamic dispatch, callbacks, strings or code outside this index are not seen.")
        return "\n".join(parts)
    per_depth = ", ".join(f"{sum(c['depth'] == d for c in found)} at depth {d}" for d in range(1, depth + 1))
    possible = sum(c["possible"] for c in found)
    more = f" and may run {possible} more" if possible else ""
    parts.append(f"## `{target}` [{loc}] calls {counted(len(found) - possible, 'symbol')}{more} within {depth} calls ({per_depth})\n")
    if recursion:
        parts.append(recursion)
    cache: dict[str, list[str]] = {}
    for c in found[:_CALLEES_SHOWN]:
        line = f":{c['start_line']}" if c["start_line"] is not None else ""
        doubt = f" (possible{', ' + through_text(c['through']) if 'through' in c else ''})" if c["possible"] else ""
        parts.append(f"- depth {c['depth']}: `{qualified_name_of(c['id'], c['name'])}` {c['file_path']}{line}{doubt}")
        parts += [f"    | {code}" for code in _code_lines(roots or {}, c["file_path"] or "", c["start_line"], cache)]
    if len(found) > _CALLEES_SHOWN:
        parts.append(f"\n+{len(found) - _CALLEES_SHOWN} more callees: a smaller max_depth, or impact on one of them.")
    return "\n".join(parts)
