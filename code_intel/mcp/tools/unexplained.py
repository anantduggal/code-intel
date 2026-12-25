"""The lines of code that may use a symbol, or one whose users an answer of ``impact`` lists, and that no link explains: for the tool and
the command alike."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, NamedTuple

from code_intel.db import GraphStore
from code_intel.mcp.code import Source
from code_intel.mcp.formatting import counted
from code_intel.mcp.room import Place, Room
from code_intel.mcp.tools.asked_by_text import Asked
from code_intel.mcp.tools.callers import open_lines
from code_intel.mcp.tools.impact import _seed_members
from code_intel.mcp.tools.users import users_of

#: What a whole answer says of the text, for the tool and the command.
NO_OTHER_LINE = "no other line of code, settings or scripts names one of these, but for imports in these files"
#: Lines without a link are looked for in so many files, a millisecond or so for each, and of so many symbols, the nearest first.
_MOST_FILES, _MOST_SYMBOLS = 200, 100
#: The characters for the lines found, of one name and of all, and the names that are told where they were not looked at.
_ROOM_OF_A_NAME, _ROOM_OPEN, _NOT_LOOKED_AT = 400, 3_000, 8


class Unexplained(NamedTuple):
    """The lines of code that name a symbol, or one whose users an answer lists, and that no link explains: each may be a use."""

    lines_without_a_link: dict[str, list[Place]]  # by the name that stands there
    lines_beside_the_code: dict[str, list[Place]]  # the same in files that are no code and no docs
    handed_on: dict[str, list[Place]]  # the lines that hand one on as a value: who runs it from there need not name it
    inside_itself: list[Place]  # where the symbol asked for uses itself, a class in its own methods: that is no user, and breaks with it
    not_looked_at: list[str]  # the names for which too many files would have to be read
    asked_by_text: dict[str, Asked]  # of each function without a name, that of a route or an event, the lines with its text
    whole: bool  # of those with a name nothing was left out, and there is no such line: all their users are here, though some can be only possible

    def told(self) -> list[str]:
        """The same words for the tool and the command."""
        told = list[str]()
        if self.inside_itself:
            told.append(f"\nInside itself: {Room(by_line=_ROOM_OF_A_NAME).by_file(self.inside_itself, 'callers')}")
        if self.not_looked_at:
            more = len(self.not_looked_at) - _NOT_LOOKED_AT
            named = ", ".join(f"`{name}`" for name in self.not_looked_at[:_NOT_LOOKED_AT]) + (f" and {more} more" if more > 0 else "")
            told.append(f"\nNot looked at for lines without a link: {named}. `callers` has them for each.")
        told += _by_name(self.lines_without_a_link, "of code", "no link says what is meant there")
        told += _by_name(self.lines_beside_the_code, "in settings, scripts or pages", "only reading tells whether it is meant")
        told += _by_name(self.handed_on, "of code", "who runs it from there need not name it", "hand", " on as a value")
        return told + self._by_text()

    def _by_text(self) -> list[str]:
        """Who asks for a route or an event names no function, and can be anywhere: the lines are told, and never that they are all."""
        if not self.asked_by_text:
            return []
        told, room = (
            ["\nA route is asked for by its path and an event by its text, also from outside of the project. The lines here that have it:"],
            _ROOM_OPEN,
        )
        asked = {name: each for name, each in self.asked_by_text.items() if each["lines"] != [] or each["any"]}
        for n, (name, each) in enumerate(asked.items()):
            if room <= 0:
                told.append(f"- and for {len(asked) - n} more of them")
                break
            by = f", by `{each['looked_for']}`" if each["looked_for"] else ""
            said = [f"any {each['any']} can be meant"] if each["any"] else []
            if each["lines"]:
                lines = Room(by_line=_ROOM_OF_A_NAME).by_file(each["lines"], "impact")
                said.append(f"requests that do not say theirs: {lines}" if each["any"] == "address" else lines)
            elif each["lines"] is None:
                said.append(f"more than {_MOST_FILES} files have it, they were not looked at")
            told.append(f"- `{name}`{by}: {'; '.join(said)}")
            room -= len(told[-1])
        without = [f"`{name}`, by `{each['looked_for']}`" for name, each in self.asked_by_text.items() if name not in asked]
        more = f" and {len(without) - _NOT_LOOKED_AT} more" if len(without) > _NOT_LOOKED_AT else ""
        return [*told, *([f"- none found for {'; '.join(without[:_NOT_LOOKED_AT])}{more}"] if without else [])]


def _by_name(lines: dict[str, list[Place]], where: str, why: str, does: str = "name", how: str = "") -> list[str]:
    if not lines:
        return []
    count, room = sum(map(len, lines.values())), _ROOM_OPEN
    told = [f"\n{counted(count, 'line')} {where} {does}{'s' if count == 1 else ''} one of these{how}, and {why}:"]
    for n, (name, places) in enumerate(lines.items()):
        if room <= 0:
            left = [*lines.values()][n:]
            others = ", ".join(f"`{other}`" for other in [*lines][n:])
            told.append(f"- and {counted(sum(map(len, left)), 'line')} for {counted(len(left), 'more name')}, `callers` has them: {others}")
            break
        told.append(f"- `{name}`: {Room(by_line=_ROOM_OF_A_NAME).by_file(places, f'sites {name}')}")
        room -= len(told[-1])
    return told


def whole(far: str, users: list[dict[str, Any]], asked_by_text: Collection[str]) -> str:
    """What is said where nothing is missing, for the tool and the command. ``far``: how many steps, where that is said. Who is only a
    possible user is in the list, too, and marked there. ``asked_by_text``: the functions without a name; of these nobody can say it."""
    possible = sum(bool(user.get("possible")) for user in users)
    but = ", but for who asks for a route or an event by its text" if asked_by_text else ""
    return f"Whole{far}{f', {possible} of them only possible' if possible else ''}{but}: {NO_OTHER_LINE}"


def unexplained(
    node_id: str, affected: list[dict[str, Any]], max_depth: int | None, adapter: Any, source: Source | None, store: GraphStore | None
) -> Unexplained:
    """Of the symbol and of all whose users the answer ``affected`` lists, the nearest first."""
    if source is None or store is None or not source.roots:
        return Unexplained({}, {}, {}, [], [], {}, False)
    listed = sorted((s for s in affected if s["kind"] != "File" and s["depth"] != max_depth), key=lambda s: s["depth"])
    own = [node_id, *_seed_members(adapter, node_id)]
    by_itself = [row for rows in users_of(adapter, node_id, own[1:]) for row in rows if row["id"] in own and node_id in row["targets"]]
    inside = {(row["file_path"], line) for row in by_itself for line, *_ in row["targets"][node_id]["places"]}
    ids = [*dict.fromkeys([*own, *(s["id"] for s in listed)])]
    found = open_lines(ids[:_MOST_SYMBOLS], adapter, source, store, _MOST_FILES)
    names = [str(node[1]) for i in ids if (node := adapter.find_node(i))]
    left_out = [*dict.fromkeys([*found.too_many, *names[_MOST_SYMBOLS:]])]
    settled = not (found.code or found.beside or found.handed_on or left_out or found.unknown) and not source.edited(
        {i.split(":")[0] for i in ids}
    )
    return Unexplained(found.code, found.beside, found.handed_on, sorted(inside), left_out, found.asked_by_text, settled)
