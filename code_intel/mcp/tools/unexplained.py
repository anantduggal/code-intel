"""The lines of code that may use a symbol, or one whose users an answer of ``impact`` lists, and that no link explains: for the tool and
the command alike."""

from __future__ import annotations

from typing import Any, NamedTuple

from code_intel.db import GraphStore
from code_intel.mcp.code import Source
from code_intel.mcp.formatting import counted
from code_intel.mcp.room import Place, Room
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
    whole: bool  # nothing was left out, and there is no such line: the answer has all users, though some can be only possible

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
        return told + _by_name(self.handed_on, "of code", "who runs it from there need not name it", "hand", " on as a value")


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


def whole(far: str, users: list[dict[str, Any]]) -> str:
    """What is said where nothing is missing, for the tool and the command. ``far``: how many steps, where that is said. Who is only a
    possible user is in the list, too, and marked there."""
    possible = sum(bool(user.get("possible")) for user in users)
    return f"Whole{far}{f', {possible} of them only possible' if possible else ''}: {NO_OTHER_LINE}"


def unexplained(
    node_id: str, affected: list[dict[str, Any]], max_depth: int | None, adapter: Any, source: Source | None, store: GraphStore | None
) -> Unexplained:
    """Of the symbol and of all whose users the answer ``affected`` lists, the nearest first."""
    if source is None or store is None or not source.roots:
        return Unexplained({}, {}, {}, [], [], False)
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
    return Unexplained(found.code, found.beside, found.handed_on, sorted(inside), left_out, settled)
