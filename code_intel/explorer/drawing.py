"""The explorer's drawing as JSON (bridge branch ``drawing``): what a project, or a part of it, is made of, what hangs on what,
and what one question marks in it: what can break, what a diff touches, what nothing uses.

There is one drawing for every size. Its rows are the functions and classes of the part while they fit, else its files, else
folders, so it is never empty while the part holds a definition. The room that files leave goes to the functions in them. Rows that
use others stand on top, what they rest on below.

Why a module and not queries from the page: the choice of rows and their order need every definition and link at once. The
answers to the questions are those of the tools an agent has: ``impact``, ``dead_code`` and ``diff_impact``.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import math
import textwrap
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from pathlib import Path, PurePosixPath
from typing import Any

from code_intel.advanced.trace import _CONSTRUCTS, _DISPATCH, _INTERFACE, _NESTED, _OVERRIDE
from code_intel.constants import ASIDE_EDGES, ASIDE_KINDS, RUNS, SCOPE_KINDS, EdgeType, NodeKind
from code_intel.explorer.changes import changes_payload
from code_intel.explorer.looked_at import looked_at
from code_intel.explorer.project import ENTRIES, GROUPS_OF, NO_GROUP, SURE, USES, Mark, Project, Source, Symbol, Touch
from code_intel.gitref import BadRef, check_ref
from code_intel.graph import Place
from code_intel.mcp.formatting import format_places
from code_intel.mcp.tools.detect_changes import _is_graph_file as is_graph_file
from code_intel.mcp.tools.impact import _batch_bfs, _public_api_note, name_places
from code_intel.mcp.tools.impact_answer import UNSEEN
from code_intel.review.linemap import WORKTREE, Diff
from code_intel.review.touched import range_diff

#: Rows of the first view: what stands on a window of 900 points without scrolling.
ROOM = 17
#: Rows of one drawing, the largest or most used first; more are one row, which opens to the next ones.
MOST_ROWS = 300
#: So few functions are shown with their code.
WITH_CODE = 4
CODE_LINES = 12
#: Characters of what is written into a field: more would push the lines off the row.
LONGEST_VALUE = 60
#: Names on one page of the list; the counts are always complete.
MOST_NAMES = 2000
#: What a person calls them.
_KINDS = {
    "function": frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK}),
    "class": frozenset({NodeKind.CLASS}),
    "type": SCOPE_KINDS - {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.CLASS},
}
#: How many steps away, by which link, how sure the way there is, and of a direct use where it stands in the text.
Reached = tuple[int, str, float, Sequence[Place]]

#: How one thing hangs on another, said of the one that does.
_VIA: dict[str, str] = {
    EdgeType.CALLS: "call it",
    EdgeType.RENDERS: "render it",
    EdgeType.USES_HOOK: "use it as a hook",
    EdgeType.REFERENCES: "refer to it",
    EdgeType.USES_TYPE: "use it as a type",
    EdgeType.EXTENDS: "extend it",
    EdgeType.IMPLEMENTS: "implement it",
    EdgeType.ROUTES_TO: "route to it",
    EdgeType.CALLS_ENDPOINT: "send a request to it",
    EdgeType.IMPORTS: "import it",
    EdgeType.READS: "read it",
    EdgeType.WRITES: "set it",
    # the trace tool's own words for a step
    _CONSTRUCTS: "run it when one is made",
    _NESTED: "hold it",
    _OVERRIDE: "lead to it",
    _DISPATCH: "call it",
    _INTERFACE: "call it",
}


#: What leads to a definition from outside, in a word.
_ENTRY: dict[str, str] = {
    NodeKind.ENDPOINT: "route",
    NodeKind.WORKFLOW: "workflow",
    NodeKind.ACTIVITY: "activity",
    NodeKind.RAYSERVE_DEPLOYMENT: "deployment",
}


def how(kind: str, sure: float, places: Sequence[Place] = ()) -> str:
    """ "calls it in line 5", or "may call it" where the graph is not sure."""
    verb, _, rest = _VIA.get(kind, "use it").partition(" ")
    return " ".join([f"{verb}s {rest}" if sure >= SURE else f"may {verb} {rest}", *in_lines(places)])


def in_lines(places: Sequence[Place]) -> list[str]:
    """ "in line 5", or "in lines 5, 8 (2 times)", in the words of every other answer; nothing where no place is known."""
    return [f"in line{'s' * (len({line for line, *_ in places}) > 1)} {format_places(places)}"] if places else []


def _how(kind: str, sure: float, places: Sequence[Place], touches: Iterable[Touch]) -> str:
    """How a user hangs on a thing, and what it does with its value: "sets it in line 5: 0; in line 9: n += 1; reads it in line 9". What
    is written there stands as the code has it, a value or a whole statement."""
    said = [] if kind in ASIDE_EDGES else [how(kind, sure, places)]
    for touch in touches:
        written = [(line, f": {textwrap.shorten(value, LONGEST_VALUE, placeholder=' …')}") for line, value in touch.values]
        bare = sorted(set(touch.lines) - {line for line, _ in written})
        each = [*(f"in line {line}{value}" for line, value in written), *in_lines([[line] for line in bare])]
        said.append(f"{how(touch.kind, touch.sure)} {'; '.join(each)}".rstrip())
    return "; ".join(said)


@dataclass(slots=True)
class Row:
    """One row: what it is called, what stands under its name, what a click opens and the definitions that it stands for. *rest*: it stands
    for what has no row of its own."""

    label: str
    sub: str
    open: dict[str, str]
    ids: list[str]
    rest: bool = False


def folder_rows(project: Project, ids: Collection[str], top: str, room: int = ROOM) -> dict[str, list[str]]:
    """*ids*, all of them under the folder *top* ("" or "a/b/"), in at most *room* parts: a folder ("a/b/"), a folder's own files
    ("a/b/.") or its small folders ("a/b/*").

    Begins with one part and opens the largest folder as long as there is room. Folders with less than 1 % of all share a part;
    where the first folder holds too many, all but its largest do.
    """
    by_file: dict[str, list[str]] = defaultdict(list)
    for i in ids:
        by_file[project.thing(i).file].append(i)

    def size(files: Iterable[str]) -> int:
        return sum(len(by_file[path]) for path in files)

    parts: dict[str, list[str]] = {top: sorted(by_file)}
    closed = set[str]()
    while folders := [part for part in parts if part not in closed and part[-1:] not in (".", "*")]:
        largest = max(folders, key=lambda part: (size(parts[part]), part))
        inside: dict[str, list[str]] = defaultdict(list)
        for path in parts[largest]:
            step, below, _ = path[len(largest) :].partition("/")
            inside[f"{largest}{step}/" if below else f"{largest}."].append(path)
        below = sorted((part for part in inside if part.endswith("/")), key=lambda part: (-size(inside[part]), part))
        places = room - (len(parts) - 1) - (len(inside) - len(below))
        small = [part for part in below if size(inside[part]) * 100 < len(ids)]
        small = small if len(small) > 1 else []
        if len(below) - len(small) + bool(small) > places:
            small = below[places - 1 :] if len(parts) == 1 else []
            if not small:
                closed.add(largest)
                continue
        if not below:  # a folder of files only stays what it is
            closed.add(largest)
            continue
        if small:
            inside[f"{largest}*"] = sorted(path for part in small for path in inside.pop(part))
        del parts[largest]
        parts |= inside
    return {part: [i for path in files for i in by_file[path]] for part, files in parts.items()}


def in_order(count: int, links: Counter[tuple[int, int]]) -> list[int]:
    """The rows 0 to *count* with users above what they use, so that as few links as possible lead up."""
    out, into = [Counter[int]() for _ in range(count)], [Counter[int]() for _ in range(count)]
    for (a, b), n in links.items():
        out[a][b] += n
        into[b][a] += n
    weight = [[sum(out[i].values()), sum(into[i].values())] for i in range(count)]

    def rank(i: int) -> tuple[bool, bool, int, int]:  # the smallest goes to the top: what nothing uses, then what uses more than it is used
        uses, used = weight[i]
        return not (uses and not used), not uses, used - uses, i

    # Both heaps keep what has changed or is placed until it comes up.
    best, end = [rank(i) for i in range(count)], [-i for i in range(count) if not weight[i][0]]
    heapify(best)
    heapify(end)
    first, last, placed = list[int](), list[int](), set[int]()
    while best:
        said = heappop(best)
        pick = said[-1]
        if pick in placed or said != rank(pick):
            continue
        while end and -end[0] in placed:
            heappop(end)
        if end and weight[pick][1]:
            heappush(best, said)
            pick = -heappop(end)
            last.append(pick)
        else:
            first.append(pick)
        placed.add(pick)
        for b, n in out[pick].items():
            weight[b][1] -= n
            heappush(best, rank(b))
        for a, n in into[pick].items():
            weight[a][0] -= n
            heappush(best, rank(a))
            if not weight[a][0]:
                heappush(end, -a)
    order = first + last[::-1]
    if count <= 2 * ROOM:  # few rows: move each one to its best place until none is better elsewhere
        better = True
        while better:
            better = False
            for row in list(order):
                rest = [i for i in order if i != row]
                cost = sum(into[row][i] for i in rest)  # at the top, whatever uses it lies below
                costs = [cost]
                for i in rest:
                    cost += out[row][i] - into[row][i]
                    costs.append(cost)
                if costs[order.index(row)] > min(costs):
                    place = costs.index(min(costs))
                    order, better = [*rest[:place], row, *rest[place:]], True
    return order


def _parted(project: Project, scope: dict[str, str], ids: Iterable[str]) -> dict[str, list[str]]:
    """*ids* by the parts of the drawing of *scope* (:func:`folder_rows`). All definitions there decide which parts there are, not only
    those of one kind: so a row and its page hold the same, whatever is kept or marked."""
    everything, top, _ = _in_scope(project, {key: value for key, value in scope.items() if key != "kind"})
    parts = folder_rows(project, everything, top)
    part_of = {project.thing(i).file: part for part, found in parts.items() for i in found}
    held: dict[str, list[str]] = {part: [] for part in parts}
    for i in ids:
        file = project.thing(i).file
        held.setdefault(part_of.get(file) or _part_for(file, parts, top), []).append(i)
    return {part: found for part, found in held.items() if found}


def _part_for(path: str, parts: Collection[str], top: str) -> str:
    """The part for a file that holds no definition of its own there."""
    folder = top
    while folder not in parts:
        step, below, _ = path[len(folder) :].partition("/")
        if not below:
            return f"{folder}."
        if not any(part.startswith(f"{folder}{step}/") for part in parts):
            return f"{folder}*" if f"{folder}*" in parts else f"{folder}{step}/"
        folder = f"{folder}{step}/"
    return folder


def _some(names: list[str], most: int = 2, width: int = 34) -> str:
    """The first names, as many as fit, and how many more there are."""
    shown = [name for k, name in enumerate(names[:most]) if not k or len(", ".join(names[: k + 1])) <= width]
    return ", ".join(shown) + (f" and {len(names) - len(shown):,} more" if len(names) > len(shown) else "")


def _in_scope(project: Project, scope: dict[str, str], marked: Iterable[Symbol] = ()) -> tuple[list[str], str, list[Symbol]]:
    """What the part that is asked for is made of, the folder that all of it is in ("" for the whole project), and its tests.

    Tests are a part of their own, unless the part holds nothing else. Of *marked* a group also holds what is no definition: the file of a
    constant or of code outside of functions may have all its functions in other groups.
    """
    place, wanted = scope.get("in", ""), _KINDS.get(scope.get("kind", ""))
    if place.endswith("*"):  # the small folders of the drawing without it
        around = {key: value for key, value in scope.items() if key != "in"}
        return _parted(project, around, _in_scope(project, around, marked)[0]).get(place, []), place[:-1], []
    top = place if place.endswith("/") or not place else place[: place.rfind("/") + 1]

    def inside(s: Symbol) -> bool:
        if place.endswith("/.") or place == ".":
            return s.file.startswith(top) and "/" not in s.file[len(top) :]
        return s.file == place or (place in ("", top) and s.file.startswith(top))

    found = [s for s in project.rows if inside(s)]
    if found and found[0].kind == NodeKind.FILE and found[0].file == place:  # a file without a function: what else is in it
        found += [s for s in project.symbols.values() if s.file == place and s.kind != "Import"]
    if group := scope.get("group"):
        found = [s for s in found if _in_group(project, s.id, group)]
        files = {s.file for s in found}
        found += [s for s in marked if s.kind not in SCOPE_KINDS and s.file not in files and inside(s) and _in_group(project, s.id, group)]
    tests = [s for s in found if s.test]
    if "tests" in scope or len(tests) == len(found):
        found, tests = tests, []
    if wanted:
        found, tests = ([s for s in part if s.kind in wanted] for part in (found, tests))
    return [s.id for s in found if not (s.test and tests)], top, tests


def _in_group(project: Project, symbol: str, group: str) -> bool:
    """If *symbol* is of this community, however small it is, or of none that is shown."""
    return project.group(symbol) == group if group == NO_GROUP else project.group_of.get(symbol) == group


def _known(project: Project, scope: dict[str, str]) -> tuple[dict[str, str], str]:
    """*scope* without what this graph does not hold, and what that is. A folder may be named without its slash."""
    place, group, gone = scope.get("in", ""), scope.get("group", NO_GROUP), ""
    if group != NO_GROUP and group not in project.groups:
        gone, scope = group, {key: value for key, value in scope.items() if key not in ("group", "skip")}
    paths = {f.file for f in project.files.values()}
    if place and place not in paths and not place.endswith((".", "/", "*")):
        place += "/"
    if place.endswith("*"):
        holds = bool(_in_scope(project, {key: value for key, value in scope.items() if key != "kind"})[0])
    else:
        folder = place.removesuffix(".")
        holds = place in paths or not folder or any(path.startswith(folder) for path in paths)
    if not holds:
        return {key: value for key, value in scope.items() if key not in ("in", "skip")}, scope["in"]
    return ({**scope, "in": place} if place else scope), gone


def _directly_in(
    project: Project,
    files: dict[str, list[str]],
    top: str,
    often: Callable[[Iterable[str]], list[str]],
    keep: dict[str, str],
) -> tuple[str, list[Row]]:
    """The files and folders directly in a folder that somebody opened. A folder with nothing but one folder in it is passed."""
    thing = project.thing
    inside: dict[str, list[str]] = defaultdict(list)
    if len(files) <= ROOM:
        inside = {path: [path] for path in files}
    while not inside:
        for path in files:
            step, below, _ = path[len(top) :].partition("/")
            inside[f"{top}{step}{'/' if below else ''}"].append(path)
        if len(inside) == 1 and next(iter(inside)).endswith("/"):
            top = next(iter(inside))
            inside = defaultdict(list)
    order = sorted(inside, key=lambda part: (-sum(len(files[path]) for path in inside[part]), part))
    rows = []
    for part in order:
        found = [i for path in inside[part] for i in files[path]]
        names = (
            [thing(i).name for i in often(found) if i in project.symbols] if part in files else [path[len(part) :] for path in inside[part]]
        )
        rows.append(Row(part[len(top) :], _some(names) or "no function, class or type", {**keep, "in": part}, found))
    return "file" if all(part in files for part in order) else "folder", rows


def _rows(project: Project, scope: dict[str, str], ids: list[str], top: str) -> tuple[str, list[Row]]:
    """What the rows of a part are ("function", "file" or "folder") and the rows, not in order yet."""
    thing, used = project.thing, project.callers
    files: dict[str, list[str]] = defaultdict(list)
    for i in ids:
        files[thing(i).file].append(i)
    keep = {key: scope[key] for key in ("tests", "group") if key in scope}

    def often(found: Iterable[str]) -> list[str]:
        return sorted(found, key=lambda i: (-len(used.get(i, ())), thing(i).line, i))

    if len(files) == 1 or len(ids) <= ROOM:
        found = [thing(i) for i in (often(ids) if len(ids) > MOST_ROWS else ids)]
        return "function", [_row(s, "" if scope.get("in") == s.file else top, alone=scope.get("in") == s.file) for s in found]
    if scope.get("in") or len(files) <= ROOM or not any("/" in path[len(top) :] for path in files):
        return _directly_in(project, files, top, often, keep)
    rows = []
    for part, found in _parted(project, scope, ids).items():
        names, weight = Counter[str](), Counter[str]()
        for i in found:
            path = thing(i).file
            below = path[len(part) - 1 :].partition("/")[0] if part.endswith("*") else path.rpartition("/")[2]
            names[below] += 1
            weight[below] += len(used.get(i, ()))
        folder = part.rstrip(".*").rstrip("/")[len(top) :] or PurePosixPath(top).name
        label = folder
        if part.endswith("*"):
            label = f"{len(names)} small folders" + (f" in {folder}" if folder else "")
        elif part.endswith("."):
            label = f"{folder}, files in it" if folder else "files at the top"
        rows.append(Row(label, _some(sorted(names, key=lambda name: (-weight[name], -names[name], name))), {**keep, "in": part}, found))
    return "folder", rows


def _opens(thing: Symbol) -> dict[str, str]:
    """Code outside of functions and an import are shown with their file."""
    return {"in": thing.file} if thing.kind in (NodeKind.FILE, "Import") else {"at": thing.id}


def _row(thing: Symbol, top: str, alone: bool) -> Row:
    """One definition, or a file for its code outside of functions. *alone*: all rows are of this file."""
    if thing.kind == NodeKind.FILE:
        return Row(thing.file.rpartition("/")[2] if alone else thing.file[len(top) :], "outside of functions", _opens(thing), [thing.id])
    return Row(thing.name, f"line {thing.line}" if alone else f"{thing.file[len(top) :]}, line {thing.line}", _opens(thing), [thing.id])


def _group_rows(project: Project, ids: list[str], tests: dict[str, str]) -> list[Row]:
    members: dict[str, list[str]] = defaultdict(list)
    for i in ids:
        members[project.group(i)].append(i)
    rows = []
    for group, found in sorted(members.items(), key=lambda item: (item[0] == NO_GROUP, -len(item[1]), item[0])):
        if group == NO_GROUP:
            rows.append(_ungrouped(found, tests))
            continue
        said = json.loads(project.groups[group]["metadata"] or "{}").get("top_symbols") or []
        top = ast.literal_eval(said) if isinstance(said, str) else said  # older graphs hold the text of a Python list
        rows.append(Row(project.groups[group]["name"], _some([str(name) for name in top], 3), {"group": group, **tests}, found))
    return rows


def _ungrouped(ids: list[str], tests: dict[str, str]) -> Row:
    return Row("in no group", "what hangs together with fewer than two others", {"group": NO_GROUP, **tests}, ids)


def _with_marked(
    project: Project, scope: Mapping[str, str], level: str, rows: list[Row], marked: Iterable[str], top: str, *, alone: bool, tests: bool
) -> None:
    """Give what is marked and is no definition a place, too: a constant, a route, an import, code outside of functions. It has a row of its
    own among functions, else it stands in the row of its file or its group."""
    placed = {i for row in rows for i in row.ids}
    files = {project.thing(i).file: row for row in rows for i in row.ids}
    groups = {row.open.get("group"): row for row in rows}
    for s in [project.thing(i) for i in marked if i not in placed]:
        if s.kind in SCOPE_KINDS or s.test != tests or (level != "group" and s.file not in files):
            continue
        if "group" in scope and project.group(s.id) != scope["group"]:
            continue
        if level == "function":
            rows.append(_row(s, top, alone))
        elif level != "group":
            files[s.file].ids.append(s.id)
        else:
            group = project.group(s.id)
            if group not in groups:
                rows.append(groups.setdefault(group, _ungrouped([], {})))
            groups[group].ids.append(s.id)


def _opened(project: Project, rows: list[Row], top: str) -> list[Row]:
    """*rows* with files opened into their functions as long as there is room: always the one with the most that have no row yet gives the
    next. The row of a file stays for its others, for what it imports and for its code outside of functions."""
    thing, own = project.thing, dict[int, list[str]]()
    for k, row in enumerate(rows):
        if thing(row.ids[0]).file == row.open.get("in"):
            own[k] = [i for i in row.ids if thing(i).kind in SCOPE_KINDS]
    named = dict.fromkeys(own, 0)
    for _ in range(ROOM - len(rows)):
        k = max(own, key=lambda k: (len(own[k]) - named[k], -k), default=None)
        if k is None or len(own[k]) - named[k] < 2:
            break
        named[k] += 1
    uses, used = defaultdict[str, set[str]](set), defaultdict[str, set[str]](set)
    drawn = {i for row in rows for i in row.ids if thing(i).kind in SCOPE_KINDS} if any(named.values()) else set[str]()
    for a, b, *_ in project.links:
        if a != b and a in drawn and b in drawn:
            uses[a].add(b)
            used[b].add(a)
    out = list[Row]()
    for k, row in enumerate(rows):
        if not named.get(k):
            out.append(row)
            continue
        by_users, by_uses = (sorted(own[k], key=lambda i: (-len(links[i]), thing(i).line, i)) for links in (used, uses))
        first = list(dict.fromkeys(i for pair in zip(by_users, by_uses, strict=True) for i in pair))[: named[k]]
        out += [_row(thing(i), top, alone=False) for i in first]
        others = [thing(i).name for i in by_users if i not in first]
        stays = [i for i in row.ids if i not in first]
        out.append(Row(f"{len(others):,} more in {row.label}", _some(others), row.open, stays, rest=True))
    return out


def _first(rows: list[Row], scope: Mapping[str, str]) -> list[Row]:
    """The rows that one drawing shows, one for all that come before them and one for all that come after."""
    asked = scope.get("skip", "")
    start = min(int(asked) if asked.isdecimal() else 0, (len(rows) - 1) // MOST_ROWS * MOST_ROWS) if rows else 0

    def others(part: list[Row], what: str, skip: int) -> list[Row]:
        opens = {key: value for key, value in scope.items() if key != "skip"} | ({"skip": str(skip)} if skip else {})
        return (
            [Row(f"{len(part):,} {what}", _some([row.label for row in part]), opens, [i for row in part for i in row.ids], rest=True)]
            if part
            else []
        )

    end = start + MOST_ROWS
    return [*others(rows[:start], "before these", max(0, start - MOST_ROWS)), *rows[start:end], *others(rows[end:], "more", end)]


def _breaks(project: Project, subject: str, reached: Mapping[str, Reached] | None = None) -> Mark:
    """What can break when *subject* changes, and what leads to it from outside: who comes that way is no user in the graph. *reached*:
    the answer of :func:`_reached`, if it is there already."""
    one = project.thing(subject)
    reached = _reached(project, subject) if reached is None else reached
    leads, touched = _leads(project, _own(project, one)), project.touched(subject)
    entry = _ENTRY.get(one.kind if one.kind in ENTRIES else next((project.thing(i).kind for i in leads), ""), "")
    note = "" if reached or entry else f"{UNSEEN}{_public_api_note(project.said_of(subject)[1])}"
    said = {"subject": {"id": one.id, "name": one.name, "short": one.short, "file": one.file, "line": one.line}}
    mark = Mark("break", ends={subject}, said={**said, "entry": entry, "entries": len(leads), "note": note})
    for i, (steps, kind, sure, places) in reached.items():
        (mark.hits if sure >= SURE else mark.perhaps)[i] = (
            steps,
            _how(kind, sure, places, touched.get(i, ())) if steps == 1 else f"{steps} steps away",
        )
    return mark


def _own(project: Project, one: Symbol) -> set[str]:
    """It and what is defined in it: the methods of a class, the functions in a function."""
    return {one.id, *(s.id for s in project.symbols.values() if s.file == one.file and s.name.startswith(f"{one.name}."))}


def _leads(project: Project, own: Collection[str]) -> dict[str, Reached]:
    """The routes, workflows and the like that lead to one of *own*."""
    found: dict[str, Reached] = {}
    for a, b, kind, sure in project.links:
        if kind == EdgeType.ROUTES_TO and b in own and a not in own and (a not in found or _nearer((1, kind, sure, ()), found[a])):
            found[a] = (1, kind, sure, ())
    return found


def _reached(project: Project, subject: str) -> dict[str, Reached]:
    """Who uses *subject*, one step away, and who uses those: the ``impact`` tool's answer, followed to the end. Of a route it is who sends
    a request to it and what hangs on them, of something from outside the project who uses it. What a page says of the users, their number
    and what can break comes from here alone."""
    touched: dict[str, Reached] = {
        user: (
            1,
            touches[0].kind,
            max(each.sure for each in touches),
            [[line] for line in sorted({n for each in touches for n in each.lines})],
        )
        for user, touches in project.touched(subject).items()
    }
    if project.thing(subject).kind in ASIDE_KINDS:
        return touched
    if project.thing(subject).kind not in ENTRIES and subject not in project.outside:
        tiers = _batch_bfs(project.graph, subject)
        name_places(project.graph, tiers)
        found: dict[str, Reached] = {
            row["id"]: (
                row["depth"],
                _link(project, row, subject),
                row["path_confidence"],
                row.get("called_at", ()),
            )
            for row in _without_imports(project, [row for tier in tiers.values() for row in tier], {subject})
        }
        return found | {user: way for user, way in touched.items() if user not in found or found[user][0] > 1}
    found = {}
    for a, b, kind, sure in [*project.links, *project.links_out]:
        if b == subject and (a not in found or _nearer((1, kind, sure, ()), found[a])):
            line = project.request_line.get((a, b))
            found[a] = (1, kind, sure, [[line]] if line else ())
    for user, (_, _, sure, _) in list(found.items()) if project.thing(subject).kind in ENTRIES else ():
        for i, (steps, kind, further, _) in _reached(project, user).items() if user in project.symbols else ():
            way = (steps + 1, kind, min(sure, further), ())
            if i not in found or (found[i][0] > 1 and _nearer(way, found[i])):
                found[i] = way
    return found


def _link(project: Project, row: Mapping[str, Any], subject: str) -> str:
    """How a row of the ``impact`` tool uses *subject*. A class calls no constructor: making one runs it, its own or that of a base class."""
    made = project.builds.get(row["id"], ()) if row["via"] == EdgeType.CALLS else ()
    if not any(b == subject or b.startswith(f"{subject.rpartition(':')[0]}.") for b in made):
        return row["via"]
    return EdgeType.EXTENDS if (row["id"], subject) in project.extends else _CONSTRUCTS


def _nearer(a: Reached, b: Reached) -> bool:
    """A sure way comes before one that only may be, then the shorter one, then the kind that says more."""

    def key(way: Reached) -> tuple[bool, int, int, float]:
        steps, kind, sure, _ = way
        return (
            sure < SURE,
            steps,
            USES.index(kind) if kind in USES else len(USES),
            -sure,
        )  # a function that holds another one is none of them

    return key(a) < key(b)


def _without_imports(project: Project, rows: Iterable[dict[str, Any]], changed: Collection[str]) -> list[dict[str, Any]]:
    """The rows of the tools without the files that import something only for a function in them: that one stands there itself. If the code
    of such a file outside of functions runs one of them, or what changed, the file stands one step behind it."""
    known = [row for row in rows if project.knows(row["id"])]
    imports = {row["id"] for row in known if row["kind"] == NodeKind.FILE and row["via"] == EdgeType.IMPORTS}
    steps = dict.fromkeys(changed, 0)
    nearest: dict[str, int] = {}
    for row in known:
        if row["id"] not in imports:
            steps.setdefault(row["id"], row["depth"])
            file = project.thing(row["id"]).file
            nearest[file] = min(row["depth"], nearest.get(file, row["depth"]))
    out = []
    for row in known:
        if row["id"] in imports:
            runs = {i: kind for i, kind in project.runs.get(row["id"], {}).items() if i in steps}
            if runs:
                first = min(runs, key=lambda i: steps[i])
                row = {**row, "depth": steps[first] + 1, "via": runs[first]}
            elif nearest.get(project.thing(row["id"]).file, math.inf) <= row["depth"]:
                continue
        out.append(row)
    return out


def _changes(project: Project, ref: str) -> Mark:
    """What a diff changes and what that can break: the ``diff_impact`` tool's answer."""
    diff = read = None
    with contextlib.suppress(BadRef, ValueError):  # the tool says what is wrong with it
        if ref.strip():
            check_ref(str(project.repo), ref.strip())
        diff = range_diff(project.repo, ref.strip() or None)
        read = _read_by(project.repo, diff)
    if read and project.diff and project.diff[0] == read:
        return project.diff[1]
    said = changes_payload(project.store, str(project.repo), ref, most=None)
    if said["status"] != "ok":
        return Mark("changes", said={"error": said["error"]})
    changed = {row["id"] for row in said["changed"] if project.knows(row["id"])}
    keep = {key: said[key] for key in ("files", "other_files", "changed_total", "counts", "removed", "notes")}
    if diff:  # the tool's own list has no file that is gone or that git does not know yet
        paths = [str(file.new_path or file.old_path) for file in diff.files]
        keep["files"] = sorted(path for path in paths if is_graph_file(path))
        keep["other_files"] = len(paths) - len(keep["files"])
    mark = Mark("changes", dict.fromkeys(changed, (0, "changed")), ends=changed, said=keep)
    for row in _without_imports(project, said["affected"], changed):
        if row["id"] not in changed:
            roots = ", ".join(project.thing(i).name for i in row["roots"] if project.knows(i))
            why = " ".join([row["tier"].lower() + (f", uses {roots}" if roots else ""), *in_lines(row.get("called_at", ()))])
            (mark.hits if row["path_confidence"] >= SURE else mark.perhaps)[row["id"]] = (row["depth"], why)
    if read:
        project.diff = read, mark
    return mark


def _read_by(repo: Path, diff: Diff) -> str:
    """All that the ``diff_impact`` tool reads of a diff besides the graph: its two ends, its files and lines, and what stands in the files
    that are not committed. An answer is good for as long as this is the same."""
    read = hashlib.sha256(repr(diff).encode(errors="surrogatepass"))
    for path in [file.new_path for file in diff.files if file.new_path] if diff.head == WORKTREE else ():
        with contextlib.suppress(OSError):  # gone since the diff was read: then it is another one next time
            read.update(hashlib.sha256((repo / path).read_bytes()).digest())
    return read.hexdigest()


def _by_rank(project: Project, hits: Mapping[str, tuple[int, str]]) -> list[str]:
    """The most telling first: nearest, then names that say something, then the most used."""

    def key(i: str) -> tuple:
        name = project.thing(i).name
        return hits[i][0], "__" in name or name.rpartition(".")[2].startswith("_"), -len(project.callers.get(i, ())), i

    return sorted(hits, key=key)


def draw(project: Project, scope: dict[str, str], question: dict[str, str], names: int = 0) -> dict[str, Any]:
    """The drawing of one part of the project.

    *scope* is what a row opens: ``in`` a folder or file, ``group`` a community, ``at`` a definition, ``by`` "group" for all
    communities, ``tests``; ``kind`` keeps functions, classes or types only and ``calls`` leaves out the links that are no
    call. *question* is ``{"break": id}`` ("" for the most used definition there), ``{"dead": ""}`` or
    ``{"changes": ref}``. *names* is a page of the list of all that is marked, 1 the first; 0 names only a few.
    ``scope`` in the answer is what is drawn. What was asked for and this graph does not hold is ``gone`` and left out of it, and so is
    ``none``, a kind of which there is nothing.
    """
    thing, gone = project.thing, ""
    if at := scope.get("at"):
        at = project.sent[at][0] if at in project.sent else at  # a request is shown as the function that sends it
        scope = {key: value for key, value in scope.items() if key != "at"}
        if not project.knows(at):
            gone = at
        elif "in" not in (opens := _opens(thing(at))):
            return _one(project, at, {key: scope[key] for key in ("kind", "calls") if key in scope}, names)
        else:
            scope |= opens
    scope, lost = _known(project, scope)
    gone = gone or lost
    whole = next((f for f in project.files.values() if f.file == scope.get("in")), None)  # a single file is shown
    ids, top, tests = _in_scope(project, scope)
    none = ""
    if "kind" in scope and not ids and _in_scope(project, every := {key: value for key, value in scope.items() if key != "kind"})[0]:
        none, scope = scope["kind"], every
        ids, top, tests = _in_scope(project, scope)
    mark = None
    if "dead" in question:
        mark = project.dead
    elif "changes" in question:
        mark = _changes(project, question["changes"])
    else:
        subject = question.get("break")
        if subject and not project.knows(subject):
            gone, subject = subject, None
        if subject := subject or project.most_used(ids):
            mark = _breaks(project, subject)
    marked = mark.hits | mark.perhaps if mark and "kind" not in scope else {}
    if marked and "group" in scope:
        ids, top, tests = _in_scope(project, scope, [thing(i) for i in marked])
    level, rows = (
        ("group", _group_rows(project, ids, {k: v for k, v in scope.items() if k == "tests"}))
        if scope.get("by") == "group"
        else _rows(project, scope, ids, top)
    )
    _with_marked(
        project,
        scope,
        level,
        rows,
        marked,
        top,
        alone=bool(whole),
        tests=bool(ids) and all(thing(i).test for i in ids),
    )
    placed = {i for row in rows for i in row.ids}
    parts, rows = len(rows), _first(_opened(project, rows, top), scope)
    row_of = {project.path_or_id(i): k for k, row in enumerate(rows) for i in row.ids}
    if level in ("file", "folder"):  # imports lead from file to file
        row_of |= {thing(i).file: k for k, row in enumerate(rows) if "at" not in row.open for i in row.ids}
    opened = level != "function" and any("at" in row.open for row in rows)
    links, red, users = Counter[tuple[int, int]](), Counter[tuple[int, int]](), defaultdict[str, set[int | str]](set)
    for a, b, kind, _ in project.links:
        if "calls" in scope and kind not in RUNS:
            continue
        user, used = row_of.get(project.path_or_id(a)), row_of.get(project.path_or_id(b))
        if user is None:
            continue
        there = thing(b)
        if opened:  # there a function is counted, not its row: one row stands for many
            if a in placed and b in placed and a != b and thing(a).kind in SCOPE_KINDS and there.kind in SCOPE_KINDS:
                users[b].add(a)
        elif kind != EdgeType.IMPORTS and there.file != thing(a).file and not there.test:
            users[there.file].add(user)
        if used is not None and used != user:
            links[user, used] += 1
            if mark and a in mark.hits and b in mark.ends:
                red[user, used] += 1
    order = in_order(len(rows), links)
    place = {k: n for n, k in enumerate(order)}
    base = max(users, key=lambda path: (len(users[path]), path), default="")
    source = Source(project, {thing(i).file for i in ids}) if level == "function" and len(rows) <= WITH_CODE else None
    kinds = {name: n for name, kinds in _KINDS.items() if (n := sum(thing(i).kind in kinds for i in ids))}
    if whole and not kinds:
        kinds = {"constant": n} if (n := sum(thing(i).kind == NodeKind.CONSTANT for i in ids)) else {}
    inside: dict[int, dict[str, tuple[int, str]]] = defaultdict(dict)
    for i, hit in mark.hits.items() if mark else ():
        if i in placed and (k := row_of.get(project.path_or_id(i))) is not None:
            inside[k][i] = hit

    def show(k: int) -> dict[str, Any]:
        row, first = rows[k], thing(rows[k].ids[0])
        named = {i: inside[k][i][1] for i in _by_rank(project, inside[k])[:3]}
        return {
            "label": row.label,
            "sub": row.sub,
            "open": row.open,
            "size": first.end - first.line + 1 if "at" in row.open else sum(thing(i).kind in SCOPE_KINDS for i in row.ids),
            "code": source.lines(first.file, first.line, min(first.end, first.line + CODE_LINES - 1)) if source else [],
            "hits": len(inside[k]),
            "many": len(row.ids) > 1,
            "rest": row.rest,
            "names": [{"id": i, "name": thing(i).name, "why": why} for i, why in named.items()],
            "end": bool(mark and mark.ends.intersection(row.ids)),
        }

    return {
        "level": level,
        "top": top,
        "files": len({thing(i).file for i in ids}),
        "kinds": kinds,
        "rows": [show(k) for k in order],
        "parts": parts,
        "scope": scope,
        "gone": gone,
        "none": none,
        "group": project.groups[group]["name"]
        if (group := scope.get("group", NO_GROUP)) != NO_GROUP
        else "in no group"
        if "group" in scope
        else "",
        "links": sorted([place[a], place[b], n] for (a, b), n in links.items()),
        "red": sorted([place[a], place[b], n] for (a, b), n in red.items()),
        "base": {"name": thing(base).name if opened else base, "by": len(users[base])}
        if base and len(users[base]) > 1 and level != "function"
        else None,
        "groups": sum(group["size"] >= GROUPS_OF for group in project.groups.values()),
        "tests": {"count": sum(s.kind in SCOPE_KINDS for s in tests), "files": len({s.file for s in tests})},
        "outside": _imported(project, scope["in"]) if whole else [],
        **(project.beside(whole) if whole else {}),
        "mark": _said(project, mark, placed, names, part=bool({"in", "group", "kind", "tests"} & scope.keys())) if mark else None,
        "looked_at": None
        if any(s.kind in SCOPE_KINDS for s in project.rows)
        else looked_at(project.store, project.repo, project.state_dir),
    }


def _said(project: Project, mark: Mark, placed: Collection[str], names: int, *, part: bool) -> dict[str, Any]:
    """What the page says of the red: how much of it is in this drawing, in tests and elsewhere, and the names. The list of a *part* names
    what is in it, that of the whole project everything."""
    thing = project.thing

    def split(marked: dict[str, tuple[int, str]]) -> tuple[dict[str, tuple[int, str]], ...]:
        here = {i: hit for i, hit in marked.items() if i in placed}
        tests = {i: hit for i, hit in marked.items() if i not in placed and thing(i).test}
        return here, {i: hit for i, hit in marked.items() if i not in here and i not in tests}, tests

    (hits, elsewhere, tests), (perhaps, other, may) = split(mark.hits), split(mark.perhaps)
    listed = [i for found in ((hits, perhaps) if part else (hits, elsewhere, perhaps, other, tests, may)) for i in _by_rank(project, found)]
    start = max(0, names - 1) * MOST_NAMES
    ranks = Counter(rank for rank, _ in hits.values())

    def name(i: str) -> dict[str, Any]:
        s, sure = thing(i), i in mark.hits
        rank, why = (mark.hits if sure else mark.perhaps)[i]
        return {"id": i, "name": s.name, "short": s.short, "kind": s.kind, "file": s.file, "line": s.line, "rank": rank, "why": why, "sure": sure,
                "test": s.test and i not in placed, "open": _opens(s)}  # fmt: skip

    return {
        "kind": mark.kind,
        **mark.said,
        "count": len(hits),
        "direct": ranks[1],
        "certain": ranks[0],
        "perhaps": len(perhaps),
        "elsewhere": len(elsewhere),
        "perhaps_elsewhere": len(other),
        "in_tests": len(tests) + len(may),
        "test_files": len(sure := {thing(i).file for i in mark.hits if thing(i).test}),
        "test_files_perhaps": len({thing(i).file for i in mark.perhaps if thing(i).test} - sure),
        "names": [name(i) for i in listed[start : start + (MOST_NAMES if names else 3)]],
        "start": start,
        "listed": len(listed),
    }


def _imported(project: Project, *ids: str) -> list[dict[str, str]]:
    """What they use from outside the project, by name."""
    found = {b: project.outside[b].name for a, b, _, _ in project.links_out if project.path_or_id(a) in ids}
    return [{"id": i, "name": name} for i, name in sorted(found.items(), key=lambda item: (item[1].lower(), item[0]))]


def _one(project: Project, at: str, keep: dict[str, str], names: int) -> dict[str, Any]:
    """The drawing of one thing, a definition, a route or something from outside the project: who uses it above, what it uses below, each
    with the line of code that does. *keep*: the filters of the page that it was opened from."""
    one, thing = project.thing(at), project.thing
    own = _own(project, one)
    reached, touched = _reached(project, at), project.touched(at)
    users = {i: way for i, way in reached.items() if way[0] == 1}  # a function inside it that calls it is one, too
    entries, uses = _leads(project, own), dict[str, Reached]()
    for a, b, kind, sure in project.links:
        if a in own and b not in own and b in project.symbols and (b not in uses or _nearer((1, kind, sure, ()), uses[b])):
            uses[b] = (1, kind, sure, ())
    in_tests = 0 if one.test else sum(thing(i).test for i in users)
    users = {i: said for i, said in users.items() if not thing(i).test or one.test}
    source = Source(project, {thing(i).file for i in (at, *users, *entries)} - {""})

    def line_of(user: Symbol, used: Symbol, kind: str, places: Sequence[Place]) -> tuple[int, str]:
        if places:
            line = places[0][0]
            return line, "".join(source.lines(user.file, line, line)).strip()
        return source.where(user, used, kind)

    def show(i: str, line: int, code: list[str], *, why: str = "", red: bool = False) -> dict[str, Any]:
        s = thing(i)
        where = "from outside the project" if not s.file else f"line {line}" if s.kind == NodeKind.FILE else f"{s.file}, line {line}"
        return {"label": s.name, "sub": where, "open": _opens(s), "size": 0, "code": code, "hits": int(red),
                "names": [{"id": i, "name": s.name, "why": why}] if why else [], "end": i == at}  # fmt: skip

    def order(item: tuple[str, Reached]) -> tuple:
        i, (_, kind, sure, _) = item
        return sure < SURE, USES.index(kind) if kind in USES else len(USES), thing(i).file, thing(i).line

    mark = _breaks(project, at, reached)
    above = []
    for i, (_, kind, sure, places) in [*sorted(entries.items(), key=order), *sorted(users.items(), key=order)]:
        line, text = line_of(thing(i), one, kind, places)
        # One line stands beside its name already; that the call there is only possible does not
        more = len(places) > 1 or (sure >= SURE and any(len(at) > 2 for at in places))
        above.append(show(i, line, [text], why=_how(kind, sure, places if more else (), touched.get(i, ())), red=i in mark.hits))
    stands: dict[str, list[Place]] = {}  # what it uses, or what a method of the class does
    for (_, b), places in project.places(own).items():
        stands.setdefault(b, places)
    below = []
    for i, (_, kind, sure, _) in sorted(uses.items(), key=order):
        sent = project.request_line.get((at, i))
        line, text = line_of(one, thing(i), kind, stands.get(i) or ([[sent]] if sent else ()))
        below.append(show(i, thing(i).line, [text] if line > one.line else []) | {"via": how(kind, sure)})
    itself = show(at, one.line, source.lines(one.file, one.line, min(one.end, one.line + 2 * CODE_LINES - 1)) if one.file else [])
    middle = len(above)
    up = [[k, middle, 1] for k in range(middle)]
    rank, why = (project.dead.hits | project.dead.perhaps).get(at, (None, ""))
    doc, _ = project.said_of(at)
    group = project.group(at)
    if one.kind not in _KINDS.get(keep.get("kind", ""), ()):  # its folder need not hold one of that kind
        keep = {key: value for key, value in keep.items() if key != "kind"}
    return {
        "level": "one",
        "scope": {"at": at, **({"tests": "1"} if one.test else {}), **keep},
        "top": "",
        "rows": [*above, itself, *below],
        "links": up + [[middle, middle + 1 + k, 1] for k in range(len(below))],
        "red": [link for link, row in zip(up, above, strict=True) if row["hits"]],
        "looked_at": None,
        "outside": _imported(project, *own),
        **project.beside(one),
        "file_outside": _imported(project, one.file) if one.file else [],
        "one": {
            "id": at, "name": one.name, "kind": one.kind if one.file else "outside", "file": one.file, "line": one.line, "end": one.end,
            "doc": doc, "dead": rank, "reason": why, "users": len(users), "uses": len(below),
            "perhaps": sum(sure < SURE for _, _, sure, _ in users.values()), "tests": in_tests,
            "holds": [{"id": s.id, "name": s.short} for s in sorted(map(thing, own - {at}), key=lambda s: s.line) if s.name.count(".") == one.name.count(".") + 1],
            "group": None if group == NO_GROUP else {"id": group, "name": project.groups[group]["name"]},
        },
        "mark": _said(project, mark, {i for i in reached if one.test or not thing(i).test}, names, part=False),
    }  # fmt: skip
