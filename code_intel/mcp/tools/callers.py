"""callers tool: who uses one symbol directly, each with its lines of code, and what a text search for its name finds beside them, so
that nobody has to run one."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import ASIDE_EDGES, ASIDE_KINDS, MAY_RUN, RUNS, NodeKind
from code_intel.db import GraphStore, among
from code_intel.graph import CONFIDENT
from code_intel.mcp.code import Source, cut
from code_intel.mcp.formatting import doubtful_lines, format_symbol_ref, qualified_name_of, stable_key
from code_intel.mcp.room import Place, Room
from code_intel.mcp.tools.impact import _seed_members, how_called, only_shape
from code_intel.mcp.tools.users import users_of
from code_intel.skills.sites import AT_LINE, OPEN_CLASSES, Mounts, find_sites
from search.symbols import GROUP_KINDS

_ROOM_BESIDE_MANY = 4_000  # of each, for the other lines of the text where the answer is of several symbols
_ROOM_NO_CODE = 1_500  # for the lines that are no code
_IDS = 60  # symbols of one name in a list to choose from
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
    lines = [
        f"- `{i}`: {n} {'user' if _is_field(i) else 'caller'}{'' if n == 1 else 's'}" for i, n in sorted(each, key=lambda one: -one[1])
    ]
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


def _users(node_id: str, adapter: Any, source: Source | None, text: _InText, room: Room) -> tuple[list[str], set[Place]]:
    """The users of one symbol under their heading, and where they use it."""
    target, members = adapter.find_node(node_id), _seed_members(adapter, node_id)
    running, others = (_by_user(rows, node_id) for rows in users_of(adapter, node_id, members))
    shape = only_shape(
        adapter, {rows[0]["id"]: dict(row["targets"]) for rows in others for row in rows if row["via"] in ("REFERENCES", "USES_TYPE")}
    )
    for row in (row for rows in others for row in rows if row["via"] in ("REFERENCES", "USES_TYPE")):
        if all((row["id"], target) in shape for target in row["targets"]):
            row["via"] = "SHAPE"
    code = source.lines_of({rows[0]["file_path"] for rows in [*running, *others]}) if source is not None else {}
    _place_imports(others, text)
    moved = _take_moved(running, others, text, code, source) if source is not None and text.name else []
    start = target[4] if len(target) > 4 and isinstance(target[4], int) else None
    inside = "" if not members else ", all that is in it included" if node_id.endswith(":File") else ", its methods included"
    is_field, ref = _is_field(node_id), format_symbol_ref(qualified_name_of(node_id), node_id.split(":")[0], start)
    if is_field:
        lines = [f"## Field {ref}: {_how_many(running, 'WRITES', 'set')}, {_how_many(running, 'READS', 'read')}\n"]
    else:
        may_call = sum(any(row["via"] in RUNS for row in rows) and all(row["confidence"] <= MAY_RUN for row in rows) for rows in running)
        count = f"{len(running)}, {may_call} of them only may call it" if may_call else f"{len(running)}"
        lines = [f"## Callers of {ref}{inside}: {count}\n"]
    if not running and not moved and not is_field:
        lines.append(
            "The graph has no call of it." if text.name else "No calls to it were found in the indexed code (dynamic calls are not seen)."
        )
    room.left -= sum(map(len, lines))
    lines += room.show(((f"{n}. {_user(rows, node_id, code)}", _places(rows)) for n, rows in enumerate(running, 1)), "callers")
    if others:
        lines.append(_other_ways(others))
        lines += room.show(((f"- {_user(rows, node_id, code)}", _places(rows)) for rows in others), "callers")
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
    return lines, {place for rows in [*running, *others] for place in _places(rows)}


def _is_field(node_id: str) -> bool:
    return node_id.endswith(f":{NodeKind.FIELD}")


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
                row["places"] = [[line] for line in text.imports.get(row["file_path"], ())]


def _take_moved(running: list[Rows], others: list[Rows], text: _InText, code: Mapping[str, list[str]], source: Source) -> list[Place]:
    """Takes out the places in a file that was edited since the build whose line does not name what is used there any more, and the
    users that have no other."""
    moved: list[Place] = []
    for path in sorted(source.edited({rows[0]["file_path"] for rows in [*running, *others] if rows[0]["file_path"] in code})):
        lines = code[path]
        for users in (running, others):
            for rows in [rows for rows in users if rows[0]["file_path"] == path]:
                names = {text.name, *text.aliases.get(path, ()), *(_last_name(t).partition("(")[0] for row in rows for t in row["targets"])}
                named = re.compile(rf"\b(?:{'|'.join(map(re.escape, sorted(names)))})\b")
                gone = {line for _, line in _places(rows) if line > len(lines) or not named.search(lines[line - 1])}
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


@dataclass
class _InText:
    """Every line of the project's files that names a symbol, as they are now, sorted by what the graph says of it."""

    name: str = ""  # its own; "" where it has none that can be searched for
    aliases: dict[str, list[str]] = field(default_factory=dict)  # by file, the other names that an import gives it there
    imports: dict[str, list[int]] = field(default_factory=dict)  # by file, the lines that import a symbol of this name
    code: dict[Place, tuple[str, str]] = field(default_factory=dict)  # a use as code: the function around it, and the line
    other: dict[Place, str] = field(default_factory=dict)  # a link says that this is another symbol of the name: which
    no_use: dict[Place, str] = field(default_factory=dict)  # what else such a line is
    its_imports: set[Place] = field(default_factory=set)  # the imports in files whose links all lead to it
    no_code: set[Place] = field(default_factory=set)  # in a comment, in a longer string, in a file that is no code

    @classmethod
    def of(cls, ids: list[str], nodes: list[Any], source: Source, store: GraphStore) -> _InText:
        """Searches the files now for the name of these symbols."""
        found = cls()
        own = {(node[3], node[4]) for node in nodes}  # the lines that define them: each has its heading
        by_kind = sorted(ids, key=lambda i: i.endswith(":Method"))  # what is no method can be used in more ways
        for root, mounts in Mounts.by_root(source.roots):
            sites = find_sites(store, by_kind[0], root, mounts=mounts)
            found.name = sites.names[0] if sites.names else ""
            found.aliases |= {mounts.to_graph(path): names for path, names in sites.aliases.items()}
            for hit in sites.hits:
                place = mounts.to_graph(hit.path), hit.line
                if place in own:
                    continue
                if hit.cls == "import":
                    found.imports.setdefault(place[0], []).append(hit.line)
                    found.code.setdefault(place, (hit.enclosing, hit.code))
                elif hit.cls == "calls-other" and hit.how == AT_LINE and hit.resolved_to not in ids:
                    found.other[place] = hit.resolved_to
                elif hit.cls in OPEN_CLASSES or hit.cls in ("calls-target", "decorator", "calls-other"):
                    found.code[place] = (hit.enclosing, hit.code)
                elif hit.cls == "definition":
                    found.no_use[place] = "other definition"
                elif hit.cls in ("text", "unindexed"):
                    found.no_code.add(place)
                else:
                    found.no_use.setdefault(place, _IS_NO_USE[hit.cls])
            found._sort_imports(set(ids), {mounts.to_graph(path): to for path, to in sites.leads.items()})
        fields = {"name": found.name, "fields": [kind.value for kind in ASIDE_KINDS]}
        for path, line in store.query(f"SELECT file_path, start_line FROM CodeNode WHERE name = :name AND kind {among('fields')}", fields):
            if found.code.pop((path, line), None):
                found.no_use[path, line] = "other definition"
        return found

    def _sort_imports(self, ids: set[str], leads: Mapping[str, set[str]]) -> None:
        """An import is of the symbol to which the links of its file lead, where they lead to one of the name."""
        for path, to in leads.items():
            for line in self.imports.get(path, ()):
                if to <= ids:
                    self.its_imports.add((path, line))
                elif not to & ids:
                    self.other[path, line] = min(to)
                    del self.code[path, line]

    def beside(self, shown: set[Place], room: Room) -> list[str]:
        """What the text has beside the places that are ``shown``: the lines of code that no link explains, the number of those that
        are no use of it, and what can be said of all."""
        others = sorted({name for names in self.aliases.values() for name in names})
        quoted = " or ".join(f"`{name}`" for name in (self.name, *others))
        left = {place: use for place, use in sorted(self.code.items()) if place not in shown}
        imports = {place: left.pop(place) for place in sorted(self.its_imports & left.keys())}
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
        namesakes = Counter(symbol for place, symbol in self.other.items() if place not in said)
        not_it = []
        if namesakes:
            each = ", ".join(f"{qualified_name_of(symbol)} [{symbol.split(':')[0]}] {n}" for symbol, n in namesakes.most_common(5))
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
}
_MANY = {
    "line where the name stands alone, as no method is used": "lines where the name stands alone, as no method is used",
    "local name": "local names",
    "other definition": "other definitions",
}
