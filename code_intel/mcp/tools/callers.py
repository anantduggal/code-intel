"""callers tool: who uses one symbol directly, each with its lines of code, and what a text search for its name finds beside them, so
that nobody has to run one."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Self

from code_intel.constants import ASIDE_EDGES, CAN_BE_RUN, MAY_RUN, RUNS, EdgeType
from code_intel.db import LINKS, GraphStore, among
from code_intel.dispatch import ByShape
from code_intel.graph import CONFIDENT, places_at
from code_intel.mcp.code import Source, cut
from code_intel.mcp.formatting import (
    doubtful_lines,
    format_self_calls,
    format_symbol_ref,
    qualified_name_of,
    stable_key,
    stored_entry_source,
)
from code_intel.mcp.room import Place, Room
from code_intel.mcp.serving import METADATA
from code_intel.mcp.tools.asked_by_text import Asked, asking_lines
from code_intel.mcp.tools.impact import _seed_members, how_called, only_shape, self_call_sites, self_calls
from code_intel.mcp.tools.own_uses import outside_of, own_uses, own_uses_line
from code_intel.mcp.tools.users import users_of
from code_intel.models import is_aside, is_unnamed
from code_intel.skills.beside import Home, by_form
from code_intel.skills.grammar import under_a_decorator
from code_intel.skills.handed import Goes, names_go_on, reads_all_of, word_goes
from code_intel.skills.sites import AT_LINE, OPEN_CLASSES, Hit, Mounts, Sites, find_sites_of_each
from code_intel.skills.source import hands_it_on, has_a_name, is_a_name
from pipeline.languages.of_file import as_text_says, suffix
from pipeline.ts_file_walker import _TS_EXTENSIONS
from search.symbols import GROUP_KINDS

_ROOM_BESIDE_MANY = 4_000  # of each, for the other lines of the text where the answer is of several symbols
_ROOM_NO_CODE = 1_500  # for the lines that are no code
_IDS = 60  # symbols of one name in a list to choose from
INSIDE = "Inside itself: "  # before the lines where a symbol uses or names itself: no user, and they change with it
MOST_OPEN = 150  # lines of code of one name: an answer about a symbol has 400 characters for them, by file and line
#: What a user does with the symbol, by the type of its link.
_DOES = {
    "RENDERS": "renders it",
    "USES_HOOK": "uses the hook",
    "REFERENCES": "uses it as a value",
    "USES_TYPE": "uses it as a type",
    "IMPORTS": "imports it",
    "EXTENDS": "extends it",
    "IMPLEMENTS": "implements it",
    "DEFINES": "defines it",
    "READS": "reads it",
    "WRITES": "sets it",
    "SHAPE": "needs its shape alone, a value is taken as an interface there",
}

Rows = list[dict[str, Any]]  # the uses of one user, by kind


def format_callers(
    node_id: str, adapter: Any, staleness_header: str = "", source: Source | None = None, store: GraphStore | None = None
) -> str:
    """``source``: the files of the project, and ``store``, where the graph is asked about their text; without them the answer is what
    the graph alone knows."""
    if adapter.find_node(node_id) is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    return staleness_header + "\n".join(_answer([node_id], adapter, source, store))


def callers_of_each(
    asked: str, ids: list[str], adapter: Any, staleness_header: str, source: Source | None, store: GraphStore | None
) -> str | None:
    """One answer for a name of several symbols: each under a heading of its own, and what the text has beside them once. None where
    the users of all have no room in it."""
    room = Room()
    for node_id in ids:
        _users(node_id, adapter, source, _InText(), room)
        if room.is_out or room.left < 0:
            return None
    lines = [f"`{asked}` names {len(ids)} symbols, each under a heading of its own.\n", *_answer(ids, adapter, source, store)]
    return staleness_header + "\n".join(lines)


def symbols_of(asked: str, ids: list[str], adapter: Any) -> list[str]:
    """Those of the candidates that can have callers, which no community or process has, and are spelled as asked: in some languages
    ``set`` and ``Set`` are two names. All of them where none is."""
    named = {i: str(node[1]) for i in ids if (node := adapter.find_node(i)) and node[2] not in GROUP_KINDS}
    return [i for i, name in named.items() if asked.endswith(name)] or list(named)


def which_of(asked: str, ids: list[str], adapter: Any) -> str:
    """A name of more symbols than one answer holds: each with the number of its users, to ask again."""
    each = [(i, len({row["id"] for row in users_of(adapter, i, _seed_members(adapter, i))[0]})) for i in ids[:_IDS]]
    lines = [f"- `{i}`: {n} {'user' if is_aside(i) else 'caller'}{'' if n == 1 else 's'}" for i, n in sorted(each, key=lambda one: -one[1])]
    more = f"\n(+{len(ids) - _IDS} more; `code-intel where` has them all)" if len(ids) > _IDS else ""
    return (
        f"`{asked}` names {len(ids)} symbols, too many users for one answer. Call again with one of these ids:\n\n"
        + "\n".join(lines)
        + more
    )


def _answer(ids: list[str], adapter: Any, source: Source | None, store: GraphStore | None) -> list[str]:
    """The users of each of these symbols of one name, and the other lines of the text."""
    text = _InText()
    if source is not None and store is not None and source.roots:
        text = _InText.of(ids, [adapter.find_node(i) for i in ids], source, store)
    room, lines, shown = Room(), list[str](), set[Place]()
    for n, node_id in enumerate(ids):
        said, places = _users(node_id, adapter, source, text, room)
        lines += ["", *said] if n else said
        shown |= places
    if len(ids) > 1:  # what no link explains can be of any of them: it must not bury their users
        room = Room(min(room.left, _ROOM_BESIDE_MANY), min(room.by_line, _ROOM_BESIDE_MANY))
    return lines + text.beside(shown, room) if text.name else lines


def beside_the_users(
    ids: list[str], shown: set[Place], store: GraphStore, source: Source
) -> tuple[list[dict[str, Any]], list[Place], list[str]]:
    """What the text has beside the lines where the graph has a user of the symbol, in each version, which are ``shown``, for the command: the
    lines of code that no link explains, those where it names itself, and all of it in the words of the tool."""
    text = _InText.of(ids, [store.find_node(i) for i in ids], source, store) if source.roots else _InText()
    if not text.name:
        return [], [], []
    left = [
        {"file_path": path, "line": line, "in": around, "code": cut(code)}
        for (path, line), (around, code) in text.unexplained(shown).items()
    ]
    return left, text.inside(shown), text.beside(shown, Room())


class Open(NamedTuple):
    """What the text has of some symbols, by name, that the graph does not explain."""

    code: dict[str, list[Place]]  # the lines of code
    beside: dict[str, list[Place]]  # the lines in files that are no code and no docs, settings, scripts, pages, that may use it
    only_the_word: dict[str, int]  # how many other lines there have the name
    handed_on: dict[
        str, list[Place]
    ]  # the lines with a link that hand one that can be run on as a value: who runs it there need not name it
    unjudged: dict[
        str, tuple[int, int]
    ]  # where ``code`` has more than an answer holds: how many further lines have the name, in how many files
    inside: list[Place]  # where a method or a field of one begins that names it
    one_of_several: dict[str, str]  # for a name that the graph has more than once: the id of the first one asked for
    outside: list[str]  # the files that name one and are not in the graph, where ``code`` has no line of them: none there can use it
    nameless: bool  # one has a name that no search can find
    asked_by_text: dict[str, Asked]  # of each one without a name, a route or an event, the lines with its text


def open_lines(ids: Iterable[str], adapter: Any, source: Source, store: GraphStore, most: int) -> Open:
    """The lines that name one of these symbols and that no link explains. The files are read once for all. One without a name is asked for by
    the text of its call, which is looked for in ``most`` files."""
    ids = list(ids)
    of_name: dict[str, list[str]] = {}
    all_nodes = {i: adapter.find_node(i) for i in ids}
    nodes = {i: node for i, node in all_nodes.items() if node and is_a_name(str(node[1]))}
    for i, node in nodes.items():
        of_name.setdefault(node[1], []).append(i)
    found, beside, only_the_word, outside = dict[str, list[Place]](), dict[str, list[Place]](), dict[str, int](), set[str]()
    unnamed = {i: node for i, node in all_nodes.items() if node and i not in nodes and is_unnamed(i, str(node[1]))}
    nameless = any(not node or (i not in nodes and i not in unnamed) for i, node in all_nodes.items())
    users = {i: users_of(adapter, i, _seed_members(adapter, i)) for i in nodes}
    recursive = self_call_sites(adapter, nodes)
    explained = [
        {(nodes[i][3], line) for i in same for line, *_ in recursive.get(i, ())}
        | {(row["file_path"], line) for i in same for rows in users[i] for row in rows for line, *_ in row["places"]}
        | {(row["file_path"], line) for i in same for row in own_uses(adapter, i) for line, *_ in row["called_at"]}
        for same in of_name.values()
    ]
    texts = _InText.of_each([(same, [nodes[i] for i in same]) for same in of_name.values()], source, store, explained)
    as_a_value, names = (
        dict[str, dict[str, Any]](),
        dict[tuple[str, str], list[str]](),
    )  # who has which one as a value; and by file, what it is called there
    unjudged = dict[str, tuple[int, int]]()
    for (name, same), text, by_links in zip(of_name.items(), texts, explained, strict=True):
        outside |= text.outside - {path for path, _ in text.code}
        names |= {(name, path): [name, *others] for path, others in text.aliases.items()}
        for i in same:
            for row in users[i][1] if nodes[i][2] in CAN_BE_RUN else ():
                if row["via"] == EdgeType.REFERENCES and i in row["targets"]:
                    as_a_value.setdefault(row["id"], {})[i] = row["targets"][i]
        if left := sorted(text.code.keys() - by_links - text.its_imports):
            found[name] = left
        if text.unjudged:
            unjudged[name] = sum(text.unjudged.values()), len(text.unjudged)
        if text.in_settings:
            beside[name] = sorted(text.in_settings)
        if text.only_the_word:
            only_the_word[name] = len(text.only_the_word)
    handed_on = _handed_on(as_a_value, nodes, names, adapter, source)
    for i, place in _decorated({i: node for i, node in nodes.items() if node[2] in CAN_BE_RUN}, source, store):
        handed_on.setdefault(nodes[i][1], set()).add(place)
    by_name = {name: sorted(places) for name, places in handed_on.items()}
    outside -= {path for places in (*found.values(), *beside.values()) for path, _ in places}  # it is to be read, for another name
    told = {"names": [name for name in of_name if name in found or name in beside or name in by_name]}
    several = store.query(f"SELECT name FROM CodeNode WHERE name {among('names')} GROUP BY name HAVING count(*) > 1", told)
    ids_of = {name: of_name[name][0] for (name,) in several}
    asked = asking_lines(unnamed, source, store, most)
    inside = sorted({place for text, by_links in zip(texts, explained, strict=True) for place in text.inside(by_links)})
    return Open(found, beside, only_the_word, by_name, unjudged, inside, ids_of, sorted(outside), nameless, asked)


def _handed_on(
    as_a_value: dict[str, dict[str, Any]],
    nodes: Mapping[str, Any],
    names: Mapping[tuple[str, str], list[str]],
    adapter: Any,
    source: Source,
) -> dict[str, set[Place]]:
    """By name, the lines from which somebody can run one of these symbols who need not name it. ``as_a_value``: who has which one in another way
    than by a call. A line that proves to hand nothing on is left out, for what it says itself."""
    shape, found = only_shape(adapter, as_a_value), dict[str, set[Place]]()
    rows = sorted((row["file_path"], i, user) for user, on in as_a_value.items() for i, row in on.items() if (user, i) not in shape)
    text = {path: ("\n".join(lines).encode(), lines) for path, lines in source.lines_of({path for path, _, _ in rows}).items()}
    named = dict[tuple[str, int, str], bool | None]()  # one line can have a name, and links, thousands of times
    for path, i, user in rows:
        whole, lines = text.get(path, (b"", []))
        called, ending = names.get((nodes[i][1], path), [nodes[i][1]]), suffix(as_text_says(path, whole))
        for line, *more in as_a_value[user][i]["places"]:
            row = lines[line - 1] if line <= len(lines) else ""
            column = more[0] if more else None
            if (
                column is None or not row or not reads_all_of(ending)
            ):  # nothing says which word of the line it is: ``run(class Cart {})``, a text
                on, how = hands_it_on(row, called, path), Goes.NOT
            else:
                if (path, line, i) not in named:
                    named[path, line, i] = names_go_on(whole, ending, line, row.encode(), called)
                on, how = named[path, line, i], word_goes(whole, ending, line, column, called)
            if on or how is not Goes.NOT:
                found.setdefault(i, set()).add((path, line))
    by_name = dict[str, set[Place]]()
    for i, there in found.items():
        by_name.setdefault(nodes[i][1], set()).update(there)
    return by_name


def _decorated(nodes: Mapping[str, Any], source: Source, store: GraphStore) -> Iterator[tuple[str, Place]]:
    """Those of these symbols that a decorator of the project gets, with its line: it can keep what it gets. Who uses the decorator is the
    symbol, so there is no link to the symbol."""
    rows = store.query(
        f"SELECT a.id, r.metadata, r.confidence FROM {LINKS} WHERE a.id {among('ids')} AND r.type IN ('CALLS', 'REFERENCES') "
        f"AND b.kind {among('can_be_run')}",
        {"ids": list(nodes), "can_be_run": [kind.value for kind in CAN_BE_RUN]},
    )
    for i, metadata, confidence in rows:
        path, start = nodes[i][3], nodes[i][4]
        yield from ((i, (path, line)) for line, *_ in places_at(confidence, metadata) if start is not None and line < start)
    # In TypeScript a decorator has no link at all.
    begins = {(node[3], str(node[1]), node[4]): i for i, node in nodes.items()}
    named = dict[str, list[tuple[str, Place]]]()
    may_be = dict.fromkeys(path for path, _, _ in begins if suffix(path) in ("", *_TS_EXTENSIONS))  # each once, in the order of the symbols
    for path, lines in source.lines_of(may_be).items():
        text = "\n".join(lines)
        if (ending := suffix(as_text_says(path, text))) not in _TS_EXTENSIONS:
            continue
        for name, line, decorator, at in under_a_decorator(text.encode(), ending):
            if (path, name, line) in begins:
                named.setdefault(decorator, []).append((begins[path, name, line], (path, at)))
    if named:
        ours = store.query(f"SELECT DISTINCT name FROM CodeNode WHERE name {among('names')} AND kind = 'Function'", {"names": list(named)})
        yield from (found for (name,) in ours for found in named[name])


def _users(node_id: str, adapter: Any, source: Source | None, text: _InText, room: Room) -> tuple[list[str], set[Place]]:
    """The users of one symbol under their heading, and where they use it."""
    target, members = adapter.find_node(node_id), _seed_members(adapter, node_id)
    built = own_uses(adapter, node_id)
    running, others = (_by_user(rows, node_id) for rows in users_of(adapter, node_id, members, built))
    shape = only_shape(
        adapter, {rows[0]["id"]: dict(row["targets"]) for rows in others for row in rows if row["via"] in ("REFERENCES", "USES_TYPE")}
    )
    for row in (row for rows in others for row in rows if row["via"] in ("REFERENCES", "USES_TYPE")):
        if all((row["id"], target) in shape for target in row["targets"]):
            row["via"] = "SHAPE"
    own: list[Rows] = [[{**row, "via": "CALLS", "places": row["called_at"], "targets": {node_id: row}}] for row in built]
    code = source.lines_of({rows[0]["file_path"] for rows in [*running, *others, *own]}) if source is not None else {}
    _place_imports(others, text)
    moved = _take_moved(running, others, text, code, source) if source is not None and text.name else []
    start = target[4] if len(target) > 4 and isinstance(target[4], int) else None
    inside = "" if not members else ", all that is in it included" if node_id.endswith(":File") else ", its methods included"
    aside, ref = is_aside(node_id), format_symbol_ref(qualified_name_of(node_id, str(target[1])), node_id.split(":")[0], start)
    if aside:
        lines = [f"## {node_id.rpartition(':')[2]} {ref}: {_how_many(running, 'WRITES', 'set')}, {_how_many(running, 'READS', 'read')}\n"]
    else:
        may_call = sum(any(row["via"] in RUNS for row in rows) and all(row["confidence"] <= MAY_RUN for row in rows) for rows in running)
        count = f"{len(running)}, {may_call} of them only may call it" if may_call else f"{len(running)}"
        lines = [f"## Callers of {ref}{inside}: {count}\n"]
    meta = target[METADATA] if len(target) > METADATA else None
    entry = stored_entry_source(meta, target[3], start)
    if not running and not moved and not aside:
        there = outside_of(node_id, bool(own))
        lines.append(
            f"The graph has no call of it{there}."
            if text.name
            else f"No calls to it were found{there} in the indexed code (dynamic calls are not seen)."
        )
    if entry:
        lines.append(entry)
    recursive = self_calls(adapter, node_id)
    if note := format_self_calls(target[3], recursive):
        lines.append(note)
    room.left -= sum(map(len, lines))
    lines += room.show(((f"{n}. {_user(rows, node_id, code)}", _places(rows)) for n, rows in enumerate(running, 1)), "callers")
    if others:
        lines.append(_other_ways(others))
        lines += room.show(((f"- {_user(rows, node_id, code)}", _places(rows)) for rows in others), "callers")
    if own:  # after those from outside: a class with many builders must not take their room
        lines.append(f"\n{own_uses_line(node_id, [row for rows in own for row in rows])}")
        room.left -= len(lines[-1])
        lines += room.show(((f"- {_user(rows, node_id, code)}", _places(rows)) for rows in own), "callers")
    if moved:
        lines.append(
            f"\n{len(moved)} use{'s' if len(moved) > 1 else ''} of the last build at a line that does not name it now, in a file edited since "
            f"(moved, gone, or under another name): {room.by_file(moved, 'sites')}"
        )
    if members and text.name:
        lines.append("\nFor the lines that name one of its methods ask with that method.")
    elif text.name and any(target != node_id for rows in running for row in rows for target in row["targets"]):  # a constructor
        lines.append(
            f"\nWho makes one names the class: for every line that does, ask with `{qualified_name_of(node_id).rpartition('.')[0]}`."
        )
    shown = {(target[3], line) for line, *_ in recursive}
    return lines, shown | {place for rows in [*running, *others, *own] for place in _places(rows)}


def _how_many(users: list[Rows], via: str, does: str) -> str:
    """ "2 set it", or with those for which that is only possible "2 set it (1 more may)"."""
    doubtful = [row["confidence"] < CONFIDENT for rows in users for row in rows if row["via"] == via]
    sure, may = doubtful.count(False), doubtful.count(True)
    return f"{sure} {does}{'s' if sure == 1 else ''} it{f' ({may} more may)' if may else ''}"


def _by_user(rows: Rows, node_id: str) -> list[Rows]:
    """The rows of each user together. Who uses the symbol itself comes before who only uses one of its members, and who sets a field
    before who only reads it."""
    users: dict[str, Rows] = {}
    for row in sorted(rows, key=lambda r: (node_id not in r["targets"], r["via"] == "READS", *stable_key(r))):
        users.setdefault(row["id"], []).append(row)
    return list(users.values())


def _places(rows: Rows) -> list[Place]:
    return [(row["file_path"], line) for row in rows for line, *_ in row["places"]]


def _place_imports(others: list[Rows], text: _InText) -> None:
    """A link from a file to what it imports can have no line: the text has it."""
    for rows in others:
        for row in rows:
            if row["via"] == "IMPORTS" and not row["places"]:
                row["places"] = [[line] for line in sorted(text.imports.get(row["file_path"], ()))]


def _take_moved(running: list[Rows], others: list[Rows], text: _InText, code: Mapping[str, list[str]], source: Source) -> list[Place]:
    """Takes out the places in a file that was edited since the build whose line does not name what is used there any more, and the
    users that have no other."""
    moved: list[Place] = []
    for path in sorted(source.edited({rows[0]["file_path"] for rows in [*running, *others] if rows[0]["file_path"] in code})):
        lines = code[path]
        for users in (running, others):
            for rows in [rows for rows in users if rows[0]["file_path"] == path]:
                names = {text.name, *text.aliases.get(path, ()), *(_last_name(t).partition("(")[0] for row in rows for t in row["targets"])}
                gone = {line for _, line in _places(rows) if line > len(lines) or not has_a_name(lines[line - 1], names, path)}
                if not gone:
                    continue
                moved += [(path, line) for line in sorted(gone)]
                for row in rows:
                    for use in (row, *row["targets"].values()):
                        use["places"] = [place for place in use["places"] if place[0] not in gone]
                if not _places(rows):
                    users.remove(rows)
    return moved


def _last_name(node_id: str) -> str:
    return qualified_name_of(node_id).rpartition(".")[2]


def _user(rows: Rows, node_id: str, code: Mapping[str, list[str]]) -> str:
    """One user: where it stands, what it does if that is no plain call of the symbol itself, and its lines of code."""
    row = rows[0]
    lines = code.get(row["file_path"])
    user = f"{format_symbol_ref(qualified_name_of(row['id'], row['name']), row['file_path'], row['start_line'])} ({row['kind']})"

    def how(use: dict[str, Any]) -> str:  # the lines, and through which interface; the lines need no word where they are shown
        if lines is not None and use["places"]:
            return how_called(use, []) if "through" in use else ""
        values = ", ".join(f"`{value}`" for _, value in use.get("values", ()))
        return how_called(use, use["places"]) + (f" to {values}" if values else "")

    first, *more = (_uses(row, node_id, len(rows) == 1, how) for row in rows)
    user += first + "".join(f";{use.lstrip(',')}" for use in more)
    if lines is None:
        return user
    at = doubtful_lines([place for row in rows for place in row["places"]])
    return "\n".join([user, *(f"   {_line(lines, line)}{' (uncertain)' if unsure else ''}" for line, unsure in sorted(at.items()))])


def _line(lines: list[str], number: int) -> str:
    return f"{number} | {cut(lines[number - 1].strip()) if number <= len(lines) else ''}"


def _uses(row: dict[str, Any], node_id: str, alone: bool, how: Callable[[dict[str, Any]], str]) -> str:
    """The uses of one kind; ``alone``, a plain call needs no word. Where they go to several members, each has its own."""
    calls = row["via"] == "CALLS"
    if row["via"] in ASIDE_EDGES and row["confidence"] < CONFIDENT:  # the line can hold a sure use of the other kind
        return f"{how(row)}, may {'set' if row['via'] == 'WRITES' else 'read'} it"
    if [*row["targets"]] == [node_id]:
        return how(row) + ("" if calls and alone else f", {'calls it' if calls else _DOES[row['via']]}")
    does = "calls " if calls else f"{_DOES[row['via']]}: "
    each = [(f"`{_last_name(t)}`", how(use)) for t, use in row["targets"].items()]
    if len(each) == 1:
        return f"{each[0][1]}, {does}{each[0][0]}"
    return f", {does}{', '.join(name + at for name, at in each)}"


def _other_ways(users: list[Rows]) -> str:
    """How many refer to it without a call, and in which ways."""
    ways = Counter(_DOES[row["via"]] for rows in users for row in rows)
    each = ", ".join(f"{n} {way if n == 1 else way.replace('s ', ' ', 1)}" for way, n in sorted(ways.items()))  # 1 uses it, 2 use it
    return f"\n{len(users)} refer{'s' if len(users) == 1 else ''} to it in other ways: {each}"


def _named(symbol: str) -> str:
    """A symbol and its file; what belongs to a library has its whole name, and no file."""
    file = symbol.partition(":")[0]
    return qualified_name_of(symbol) if file.startswith("<") else f"{qualified_name_of(symbol)} [{file}]"


@dataclass
class _Enough:
    """Whether the hits of one file after the other leave more lines open than an answer can hold: then it is not whole, whatever the others say."""

    explained: Collection[Place]  # a link says who uses it there
    mounts: Mounts
    lines: int = 0

    def __call__(self, hits: Collection[Hit]) -> bool:
        there = {(self.mounts.to_graph(hit.path), hit.line) for hit in hits if hit.cls in OPEN_CLASSES}
        self.lines += len(there.difference(self.explained))
        return self.lines > MOST_OPEN


@dataclass
class _InText:
    """Every line of the project's files that names a symbol, as they are now, sorted by what the graph says of it."""

    name: str = ""  # its own; "" where it has none that can be searched for
    aliases: dict[str, list[str]] = field(default_factory=dict)  # by file, the other names that an import gives it there
    imports: dict[str, set[int]] = field(default_factory=dict)  # import locations from all scans, for rows without a graph location
    code: dict[Place, tuple[str, str]] = field(default_factory=dict)  # a use as code: the function around it, and the line
    other: dict[Place, str] = field(default_factory=dict)  # a link says that this is another symbol of the name: which
    no_use: dict[Place, str] = field(default_factory=dict)  # what else such a line is
    itself: set[Place] = field(default_factory=set)  # where a method or a field of it begins that names it
    its_imports: set[Place] = field(default_factory=set)  # the imports in files whose links all lead to it
    no_code: set[Place] = field(default_factory=set)  # in a comment, in a longer string, in a file that is no code
    in_settings: set[Place] = field(default_factory=set)  # those in settings, scripts and pages that may use it
    only_the_word: set[Place] = field(default_factory=set)  # the other ones there: a command, a key, a path, a sentence
    outside: set[str] = field(default_factory=set)  # the files that name it and are not in the graph
    unjudged: dict[str, int] = field(
        default_factory=dict
    )  # by file, the lines with the name that were not looked at: enough were open before

    @classmethod
    def of(cls, ids: list[str], nodes: list[Any], source: Source, store: GraphStore) -> Self:
        """Searches the files now for the name of these symbols."""
        return cls.of_each([(ids, nodes)], source, store)[0]

    @classmethod
    def of_each(
        cls,
        asked: list[tuple[list[str], list[Any]]],
        source: Source,
        store: GraphStore,
        explained: Sequence[Collection[Place]] | None = None,
    ) -> list[Self]:
        """The same for several names, each with its symbols: the files are read once for all. ``explained``: for who asks only for the lines of
        which no link says what is meant, those of each name that one explains; and of these no more than an answer can hold."""
        each, by_shape = [cls() for _ in asked], ByShape(store)
        of = {min(ids, key=lambda i: i.endswith(":Method")): ids for ids, _ in asked}  # what is no method can be used in more ways

        def means(to: str, target: str) -> bool | None:
            return True if to in of[target] else None if any(by_shape.may_run(to, i) for i in of[target]) else False

        for root, mounts in Mounts.by_root(source.roots):
            enough = None if explained is None else {i: _Enough(known, mounts) for i, known in zip(of, explained, strict=True)}
            found = find_sites_of_each(
                store, [*of], root, mounts=mounts, alike=[*of.values()], means=means if enough else None, seen=source.seen, enough=enough
            )
            for text, (ids, nodes), sites in zip(each, asked, found, strict=True):
                text._take(ids, nodes, sites, mounts, by_shape)
        return each

    def _take(self, ids: list[str], nodes: list[Any], sites: Sites, mounts: Mounts, by_shape: ByShape) -> None:
        own = {(node[3], node[4]) for node in nodes}  # the lines that define them: each has its heading
        imports: dict[str, set[int]] = {}  # only the import sites collected in this scan
        self.outside |= {mounts.to_graph(path) for path in sites.unknown}
        self.unjudged |= {mounts.to_graph(path): lines for path, lines in sites.unjudged.items()}
        self.name = sites.names[0] if sites.names else ""
        self.aliases |= {mounts.to_graph(path): names for path, names in sites.aliases.items()}
        for hit in sites.hits:
            place, to = (mounts.to_graph(hit.path), hit.line), hit.resolved_to
            if place in own:
                continue
            if hit.cls == "import":
                imports.setdefault(place[0], set()).add(hit.line)
                self.code.setdefault(place, (hit.enclosing, hit.code))
            elif hit.cls == "calls-other" and hit.how == AT_LINE and not any(i == to or by_shape.may_run(to, i) for i in ids):
                self.other[place] = to
            elif hit.cls in OPEN_CLASSES or hit.cls in ("calls-target", "calls-itself", "decorator", "calls-other"):
                self.code[place] = (hit.enclosing, hit.code)
            elif hit.cls == "itself":
                self.itself.add(place)
            elif hit.cls == "definition":
                self.no_use[place] = "other definition"
            elif hit.cls in ("text", "unindexed"):
                self.no_code.add(place)
            else:
                self.no_use.setdefault(place, _IS_NO_USE[hit.cls])
        homes = {Home.of(node[3], qualified_name_of(i), node[2]) for i, node in zip(ids, nodes, strict=True)}
        named, others = ({(mounts.to_graph(m.path), m.line) for m in each} for each in by_form(sites.beside, homes))
        self.in_settings |= named
        self.only_the_word |= others - named
        self._sort_imports(set(ids), {mounts.to_graph(path): to for path, to in sites.leads.items()}, imports)
        for path, lines in imports.items():
            self.imports.setdefault(path, set()).update(lines)

    def _sort_imports(self, ids: set[str], leads: Mapping[str, set[str]], imports: Mapping[str, set[int]]) -> None:
        """An import is of the symbol to which the links of its file lead, where they lead to one of the name."""
        for path, to in leads.items():
            for line in imports.get(path, ()):
                if to <= ids:
                    self.its_imports.add((path, line))
                elif not to & ids:
                    self.other[path, line] = min(to)
                    del self.code[path, line]

    def unexplained(self, shown: set[Place]) -> dict[Place, tuple[str, str]]:
        """The lines of code beside those that are ``shown`` where no link says what is meant."""
        return {place: use for place, use in sorted(self.code.items()) if place not in shown and place not in self.its_imports}

    def inside(self, shown: set[Place]) -> list[Place]:
        """Where it names itself, but for the lines that are told already."""
        return sorted(self.itself - shown - self.code.keys())

    def beside(self, shown: set[Place], room: Room) -> list[str]:
        """What the text has beside the places that are ``shown``: the lines of code that no link explains, the number of those that
        are no use of it, and what can be said of all."""
        if not self.name:
            return []
        others = sorted({name for names in self.aliases.values() for name in names})
        quoted = " or ".join(f"`{name}`" for name in (self.name, *others))
        left = self.unexplained(shown)
        imports = {place: self.code[place] for place in sorted((self.its_imports & self.code.keys()) - shown)}
        out = []
        if imports:
            out.append(f"\n{len(imports)} more import{'' if len(imports) > 1 else 's'} it:")
            out += room.show(((f"- {path}:{line} | {cut(text)}", [(path, line)]) for (path, line), (_, text) in imports.items()), "sites")
        if left:
            n = len(left)
            out.append(
                f"\n{n} more line{'s' if n > 1 else ''} of code name{'' if n > 1 else 's'} {quoted}, and no link says what is meant there:"
            )
            out += room.show(
                (
                    (f"- {path}:{line}{f' in {around}' if around else ''} | {cut(text)}", [(path, line)])
                    for (path, line), (around, text) in left.items()
                ),
                "sites",
            )
        said = shown | self.code.keys()
        if inside := self.inside(shown):
            out.append(f"\n{INSIDE}{Room(by_line=min(room.by_line, _ROOM_NO_CODE)).by_file(inside, 'sites')}")
        namesakes = Counter(symbol for place, symbol in self.other.items() if place not in said)
        not_it = []
        if namesakes:
            each = ", ".join(f"{_named(symbol)} {n}" for symbol, n in namesakes.most_common(5))
            more = f", and {len(namesakes) - 5} more symbols" if len(namesakes) > 5 else ""
            lines = "line" if namesakes.total() == 1 else "lines"
            not_it.append(f"{namesakes.total()} {lines} with another symbol of that name ({each}{more})")
        no_use = Counter(what for place, what in self.no_use.items() if place not in said and place not in self.other)
        not_it += [f"{n} {what if n == 1 else _MANY[what]}" for what, n in sorted(no_use.items())]
        if not_it:
            out.append(f"\nNot it: {'; '.join(not_it)}.")
        if no_code := sorted(self.no_code - said - self.other.keys() - self.no_use.keys()):
            lines = Counter(path for path, _ in no_code)
            no_code.sort(key=lambda place: (lines[place[0]], place))  # a line in the settings can be a use: before a changelog full of them
            few = Room(by_line=min(room.by_line, _ROOM_NO_CODE))
            out.append(
                f"\n{len(no_code)} line{'s' if len(no_code) > 1 else ''} name{'' if len(no_code) > 1 else 's'} it in a comment, in a longer "
                f"string or in a file that is no code (settings, docs): {few.by_file(no_code, 'sites')}"
            )
        out.append(
            f"\nEvery line in the project's files that names `{self.name}`{', or in a file that imports it so ' if others else ''}"
            f"{' or '.join(f'`{name}`' for name in others)}, as they are now, is above or counted here: a text search finds no more. "
            "A use under another name is not in the text."
        )
        return out


#: What a line is that names the symbol and uses none of that name, by the class that ``sites`` gives it, and more than one of them.
_IS_NO_USE = {
    "alone": "line where the name stands alone, as no method is used",
    "local": "local name",
    "closes": "end of an element",
    "module": "module of that name in an import",
    "elsewhere": "line that the language keeps from naming it",
}
_MANY = {
    "line where the name stands alone, as no method is used": "lines where the name stands alone, as no method is used",
    "local name": "local names",
    "end of an element": "ends of elements",
    "module of that name in an import": "modules of that name in imports",
    "line that the language keeps from naming it": "lines that the language keeps from naming it",
    "other definition": "other definitions",
}
