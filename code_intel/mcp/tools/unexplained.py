"""The lines of code that may use a symbol, or one whose users an answer of ``impact`` lists, and that no link explains: for the tool and
the command alike."""

from __future__ import annotations

import shlex
from collections.abc import Collection, Mapping
from itertools import accumulate
from typing import Any, NamedTuple

from code_intel.db import GraphStore
from code_intel.mcp.code import Source
from code_intel.mcp.formatting import counted
from code_intel.mcp.room import Place, Room
from code_intel.mcp.tools.asked_by_text import Asked
from code_intel.mcp.tools.callers import INSIDE, open_lines
from code_intel.mcp.tools.impact import _seed_members
from code_intel.mcp.tools.own_uses import own_uses
from code_intel.mcp.tools.users import users_of
from pipeline.doc_paths import is_docs

#: What a whole answer says of the text, for the tool and the command.
NO_OTHER_LINE = "no other line of code{} names one of these, but for imports in these files"
#: Where that holds for them, too.
OF_SETTINGS = ", settings or scripts"
#: Lines without a link are looked for of so many symbols, the nearest first; the text of a route or an event in so many files.
_MOST_SYMBOLS, _MOST_FILES = 100, 200
#: The characters for the lines found, of one name and of all, and for the names and files that have no line here.
_ROOM_OF_A_NAME, _ROOM_OPEN, _ROOM_OF_NAMES = 400, 3_000, 1_500
#: The forms by which a line only has a word, :func:`code_intel.skills.beside.by_form`.
_AS_WHAT = "as a command of its own, a key, in a comment, or as a part of a path, an option or a longer word"
#: How many routes and events are told for which no line was found.
_NOT_FOUND = 8


class Unexplained(NamedTuple):
    """The lines of code that name a symbol, or one whose users an answer lists, and that no link explains: each may be a use."""

    lines_without_a_link: dict[str, list[Place]]  # by the name that stands there
    lines_not_judged: dict[str, tuple[int, int]]  # where these are more than an answer holds: further lines with the name, and their files
    one_of_several: dict[str, str]  # for a name that the graph has more than once: the id of one of them, by which a command asks for it
    lines_beside_the_code: dict[str, list[Place]]  # the lines of settings, scripts and pages that may use it
    handed_on: dict[str, list[Place]]  # the lines that hand one on as a value: who runs it from there need not name it
    inside_itself: list[
        Place
    ]  # where the symbol asked for uses itself, a class in its own methods, and where a method or a field of one of
    # those in the answer begins that names it: that is no user, and breaks with it
    not_looked_at: list[str]  # the names of the symbols that are too many
    not_in_the_graph: list[str]  # the files that the graph does not have, and that name one in no line that can use it: in a comment
    asked_by_text: dict[str, Asked]  # of each function without a name, that of a route or an event, the lines with its text
    only_have_its_name: dict[str, int]  # by name of the symbol: how many lines beside the code only have the word, by its form
    only_have_a_users_name: dict[str, int]  # the same for the names of its users
    whole: bool  # of those with a name nothing was left out, and there is no such line: all their users are here, though some can be only possible

    def told(self) -> list[str]:
        """The same words for the tool and the command."""
        told = list[str]()
        if self.inside_itself:
            told.append(f"\n{INSIDE}{Room(by_line=_ROOM_OF_A_NAME).by_file(self.inside_itself, 'callers')}")
        if self.not_looked_at:
            names = _names(self.not_looked_at, "`code-intel impact --json` has them all")
            told.append(f"\nNot looked at for lines without a link: {names}. `callers` has them for each.")
        if self.not_in_the_graph:
            files = counted(len(self.not_in_the_graph), "file")
            told.append(
                f"\n{files} outside the graph with one of these names, but in no line that can use it: {_names(self.not_in_the_graph)}."
            )
        ids = self.one_of_several
        told += _by_name(self.lines_without_a_link, ids, "of code", "no link says what is meant there", not_judged=self.lines_not_judged)
        told += _by_name(self.lines_beside_the_code, ids, "in settings, scripts or pages", "only reading tells whether it is meant")
        told += _by_name(self.handed_on, ids, "of code", "who runs it from there need not name it", "hand", " on as a value")
        return told + self._by_text() + self._only_the_word()

    def _only_the_word(self) -> list[str]:
        """By its form such a line does not run the symbol: it counts where the name itself changes, or goes."""
        its, theirs = self.only_have_its_name, self.only_have_a_users_name
        told = list[str]()
        if its:
            of = f"`{next(iter(its))}`" if len(its) == 1 else f"one of these ({_counts(its)})"
            as_what = f"ha{'s' if sum(its.values()) == 1 else 've'} the word {_AS_WHAT}"
            named = sum(not is_docs(path) for name in its for path, _ in self.lines_beside_the_code.get(name, ()))
            there = sum(its.values()) + named  # the command lists the named ones, too
            shown = " and ".join(f"`code-intel sites --name {name} --beside`" for name in [*its][:_NOT_FOUND])
            told.append(
                f"\nBefore you rename or delete {of}: {counted(sum(its.values()), 'more line')} in settings and scripts {as_what}, "
                f"{shown} show{'s' if len(its) == 1 else ''} {f'all {there} there' if named else 'them'}."
            )
        if theirs:
            told.append(f"\nThe same for the names of its users: {_counts(theirs)}.")
        return told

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
            by = f", by `{_begins(each['looked_for'])}`" if each["looked_for"] else ""
            said = [f"any {each['any']} can be meant"] if each["any"] else []
            if each["lines"]:
                lines = Room(by_line=_ROOM_OF_A_NAME).by_file(each["lines"], "impact")
                said.append(f"requests that do not say theirs: {lines}" if each["any"] == "address" else lines)
            elif each["lines"] is None:
                said.append(f"more than {_MOST_FILES} files have it, they were not looked at")
            told.append(f"- `{name}`{by}: {'; '.join(said)}")
            room -= len(told[-1])
        without = [f"`{name}`, by `{_begins(each['looked_for'])}`" for name, each in self.asked_by_text.items() if name not in asked]
        more = f" and {len(without) - _NOT_FOUND} more" if len(without) > _NOT_FOUND else ""
        return [*told, *([f"- none found for {'; '.join(without[:_NOT_FOUND])}{more}"] if without else [])]


def _begins(text: str) -> str:
    """All texts of a table can ask for a function in it: as much of them as there is room for."""
    return text if len(text) <= _ROOM_OF_NAMES else f"{text[:_ROOM_OF_NAMES]}…"


def _names(names: list[str], rest: str = "") -> str:
    """As many as there is room for, and how many are left; *rest* says what has these."""
    told = sum(used <= _ROOM_OF_NAMES for used in accumulate(len(name) + 4 for name in names))
    left = f" and {len(names) - told} more{f' ({rest})' if rest else ''}" if told < len(names) else ""
    return ", ".join(f"`{name}`" for name in names[:told]) + left


def _counts(of: dict[str, int]) -> str:
    told = [f"`{name}` {n}" for name, n in of.items()]
    return ", ".join(told[:_NOT_FOUND]) + (f" and {len(told) - _NOT_FOUND} more names" if len(told) > _NOT_FOUND else "")


def _by_name(
    lines: dict[str, list[Place]],
    ids: Mapping[str, str],
    where: str,
    why: str,
    does: str = "name",
    how: str = "",
    not_judged: Mapping[str, tuple[int, int]] = {},
) -> list[str]:
    if not lines:
        return []
    count, room = sum(map(len, lines.values())), _ROOM_OPEN
    told = [f"\n{counted(count, 'line')} {where} {does}{'s' if count == 1 else ''} one of these{how}, and {why}:"]
    for n, (name, places) in enumerate(lines.items()):
        if room <= 0:
            left = [*lines.values()][n:]
            others = ", ".join(f"`{other}`" for other in [*lines][n:])
            more = sum(not_judged.get(other, (0, 0))[0] for other in [*lines][n:])
            further = f", and {more} in further files" if more else ""
            told.append(
                f"- and {counted(sum(map(len, left)), 'line')} for {counted(len(left), 'more name')}{further}, `callers` has them: {others}"
            )
            break
        told.append(_of_a_name(name, places, ids.get(name, name)))
        room -= len(_of_a_name(name, places, name))  # neither a long id nor what follows takes a line from the next name
        if name in not_judged:
            more, files = not_judged[name]
            told[-1] += f"; and {counted(more, 'line')} in {counted(files, 'further file')} with the name, which that command judges, too"
    return told


def _of_a_name(name: str, places: list[Place], asked: str) -> str:
    return f"- `{name}`: {Room(by_line=_ROOM_OF_A_NAME).by_file(places, f'sites {shlex.quote(asked)}')}"


def whole(far: str, users: list[dict[str, Any]], asked_by_text: Collection[str], only_the_word: bool) -> str:
    """What is said where nothing is missing, for the tool and the command. ``far``: how many steps, where that is said. Who is only a
    possible user is in the list, too, and marked there. ``asked_by_text``: the functions without a name; of these nobody can say it.
    ``only_the_word``: settings and scripts have the word of one of them, and that is told by itself."""
    possible = sum(bool(user.get("possible")) for user in users)
    but = ", but for who asks for a route or an event by its text" if asked_by_text else ""
    return f"Whole{far}{f', {possible} of them only possible' if possible else ''}{but}: {NO_OTHER_LINE.format('' if only_the_word else OF_SETTINGS)}"


def unexplained(
    node_id: str, affected: list[dict[str, Any]], max_depth: int | None, adapter: Any, source: Source | None, store: GraphStore | None
) -> Unexplained:
    """Of the symbol and of all whose users the answer ``affected`` lists, the nearest first."""
    if source is None or store is None or not source.roots:
        return Unexplained({}, {}, {}, {}, {}, [], [], [], {}, {}, {}, False)
    listed = sorted((s for s in affected if s["kind"] != "File" and s["depth"] != max_depth), key=lambda s: s["depth"])
    own = [node_id, *_seed_members(adapter, node_id)]
    by_itself = [row for rows in users_of(adapter, node_id, own[1:]) for row in rows if row["id"] in own and node_id in row["targets"]]
    inside = {(row["file_path"], line) for row in by_itself for line, *_ in row["targets"][node_id]["places"]}
    inside |= {(row["file_path"], line) for row in own_uses(adapter, node_id) for line, *_ in row["called_at"]}
    ids = [*dict.fromkeys([*own, *(s["id"] for s in listed)])]
    found = open_lines(ids[:_MOST_SYMBOLS], adapter, source, store, _MOST_FILES)
    names = [str(node[1]) for i in ids if (node := adapter.find_node(i))]
    left_out = [*dict.fromkeys(names[_MOST_SYMBOLS:])]
    settled = not (
        found.code or found.unjudged or found.beside or found.handed_on or left_out or found.outside or found.nameless
    ) and not source.edited({i.split(":")[0] for i in ids})
    its_own = {str(node[1]) for i in own if (node := adapter.find_node(i))}
    its, theirs = ({name: n for name, n in found.only_the_word.items() if (name in its_own) == is_own} for is_own in (True, False))
    return Unexplained(
        found.code,
        found.unjudged,
        found.one_of_several,
        found.beside,
        found.handed_on,
        sorted(inside.union(found.inside)),
        left_out,
        found.outside,
        found.asked_by_text,
        its,
        theirs,
        settled,
    )
