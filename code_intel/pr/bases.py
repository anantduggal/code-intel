"""What a class had from a base that a diff took from it, and what answers now to the names that it lost.

A base that goes takes its members along, though no line of them changed: ``cart.log()`` finds nothing any more. And where a class loses a method
of its own, the one of a base takes over, with parameters of its own. The graph has the class as it is now, and the base with all that it has.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Iterator
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from code_intel.advanced.graphview import as_view
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import LINKS, among
from code_intel.mcp.tools.impact import _batch_query_callers
from code_intel.models import Node
from code_intel.review.heads import DECORATORS, _declaration, bases_of
from code_intel.review.linemap import Diff
from code_intel.review.made_constructor import TAKES_NOTHING, brings_nothing, made_for
from code_intel.review.parameters import JS, TS
from code_intel.review.removed_uses import _Head
from code_intel.review.snapshot import working_files
from code_intel.review.sources import WORKTREE, read_blob, read_listed
from code_intel.review.touched import TouchedSymbol
from pipeline.call_tracer import _merged
from pipeline.languages import runs_through_its_class
from pipeline.languages.grammars import syntax_tree
from pipeline.languages.of_file import as_text_says, as_written, is_python, suffix

_TYPES = (NodeKind.CLASS, NodeKind.INTERFACE)
_MEMBERS = (NodeKind.METHOD, NodeKind.FIELD, NodeKind.CLASS)


def constructors_of(type_: Node) -> tuple[str, ...]:
    """What building one of a type runs, the first of them that it has (https://docs.python.org/3/reference/datamodel.html#object.__new__)."""
    return ("constructor",) if suffix(as_written(type_)) in TS | JS else ("__init__", "__new__")


class Built(NamedTuple):
    """What building one of a type ran before, and what it runs now, None where nothing of the project does and Python makes none; and whether that is
    all: what a base from outside brings, or a decorator of a library writes, nobody can read here."""

    was: Node | None
    now: Node | None
    was_known: bool
    is_known: bool

    @property
    def is_as_before(self) -> bool:
        return (self.was, self.was_known) == (self.now, self.is_known)


class Bases:
    """*gone*: the symbols that the diff removed. *head*: the new side, as who asks has read it."""

    def __init__(self, adapter: Any, repo: Path, diff: Diff, gone: Collection[Node], head: _Head | None = None) -> None:
        self.head = head
        self.adapter, self.repo, self.diff, self.gone = adapter, repo, diff, gone
        self._lines: dict[str, list[str]] = {}
        self._lost: dict[str, dict[str, tuple[Node, str]]] = {}
        self._built: dict[str, Built] = {}
        self._kept: dict[str, bool] = {}

    def lost(self, one: TouchedSymbol) -> dict[str, tuple[Node, str]]:
        """The names that the type had from above, where nothing answers to them now, or a method that takes something else, since a base went, came
        or has another place: each as a member of the type itself, with the name of the base if that is none of it any more. Its constructor is not
        among them (:meth:`built`)."""
        if one.node.id not in self._lost:
            self._lost[one.node.id] = dict(self._lost_by(one))
        return self._lost[one.node.id]

    def _lost_by(self, one: TouchedSymbol) -> Iterator[tuple[str, tuple[Node, str]]]:
        if one.differs is None or not one.differs.bases_were:
            return
        now, own = self._members(self._line(one.node.id)), self._members([one.node.id])
        prefix, before = (n.id.rpartition(":")[0] for n in (one.node, one.before or one.node))
        gone = {n.id.rpartition(":")[0] for n in self.gone}
        above = {base: self._above(one, [base]) for base in one.differs.bases_gone}
        for name, (id_, kind) in self._members(self._above_before(one)).items():
            if runs_through_its_class(as_written(one.node), name) or name in own or f"{before}.{name}" in gone:
                continue  # it had one of its own, or has one now, which is told by itself
            was = self._node(id_)
            there = self._node(now[name][0]) if name in now else None
            if was is None or (there is not None and (there.kind != NodeKind.METHOD or there.parameters == was.parameters)):
                continue
            of = f"{id_.rpartition(':')[0].rpartition('.')[0]}:"
            base = next((base for base, types in above.items() if any(each.startswith(of) for each in types)), "")
            line = (one.before or one.node).start_line
            more = {"decorators": was.decorators, "parameters": was.parameters, "metadata": one.node.metadata}
            yield name, (Node(f"{prefix}.{name}:{kind}", name, NodeKind(kind), one.node.file_path, line, **more), base)

    def answers(self, type_: str, names: list[str] | tuple[str, ...]) -> Node | None:
        """What the first of these names that a type has, itself or from above, finds there now."""
        return self._first(self._line(type_), names)

    def _first(self, types: list[str], names: list[str] | tuple[str, ...]) -> Node | None:
        members = self._members(types)
        return next((self._node(members[name][0]) for name in names if name in members), None)

    def built(self, one: TouchedSymbol) -> Built:
        if one.node.id not in self._built:
            self._built[one.node.id] = self._constructors(one)
        return self._built[one.node.id]

    def _constructors(self, one: TouchedSymbol) -> Built:
        names, prefix = constructors_of(one.node), one.node.id.rpartition(":")[0]
        now = self.answers(one.node.id, names)
        if (now is not None and now.id == f"{prefix}.{names[0]}:{NodeKind.METHOD}") or one.differs is None:
            return Built(now, now, True, True)  # its own, which has a row of its own where it is another
        before = (one.before or one.node).id.rpartition(":")[0]
        gone = {n.id: n for n in self.gone}
        own = next((gone[id_] for name in names if (id_ := f"{before}.{name}:{NodeKind.METHOD}") in gone), None)
        if own is None and not (one.differs.is_new or one.differs.bases_were or DECORATORS in one.differs.what):
            return Built(now, now, True, True)
        above = self._above_before(one)
        was = own or self._first(above, names)
        if not is_python(one.node):
            is_found = all(self._named(one, base) for base in one.differs.bases_gone)
            was_known = was is not None or (is_found and all(map(self._is_known, above)))
            return Built(was, now, was_known, now is not None or all(map(self._is_known, self._line(one.node.id))))
        made = made_for(self.adapter, self.repo, self.diff, one.node.id, self.head)
        had, has = (
            Node(f"{prefix}.{names[0]}:{NodeKind.METHOD}", names[0], NodeKind.METHOD, one.node.file_path, parameters=said)
            if said is not None and said != TAKES_NOTHING
            else None
            for said in made
        )
        was, now = own or had or was, has or now  # what ``dataclass`` makes goes before what the class has from above
        return Built(was, now, was is not None or made[0] is not None, now is not None or made[1] is not None)

    def _above(self, one: TouchedSymbol, bases: Iterable[str]) -> list[str]:
        """The types of these names, and all above them."""
        return [above for base in bases for each in self._named(one, base) for above in self._line(each)]

    def _above_before(self, one: TouchedSymbol) -> list[str]:
        """The types that were above it, in the order in which a name was looked up. A base that the text calls otherwise is known by its place, where
        it is one still."""
        if one.differs is None or not one.differs.bases_were:
            return self._line(one.node.id)[1:]
        written = [name.partition("[")[0].strip().rpartition(".")[2] for name in (one.node.metadata or {}).get("base_classes", ())]
        now: dict[str, list[str]] = {}
        for base, place in self._bases_of(one.node.id).items():
            if place < len(written):
                now.setdefault(written[place], []).append(base)
        were = [each for name in one.differs.bases_were for each in now.get(name) or self._named(one, name)]
        return _merged(one.node.id, were, [self._line(each) for each in were])[0][1:] if were else []

    def _is_known(self, type_: str) -> bool:
        """Whether each base of the type is one of the project, and no decorator can write a constructor for it."""
        node = self._node(type_)
        there = {_called(base) for _, base in as_view(self.adapter).bases([type_])}
        return node is not None and not node.decorators and {*self._said_by(type_)} - {"object"} <= there

    def read(self, path: str) -> bytes:
        return (
            read_listed(self.repo, path, working_files(self.repo))
            if self.diff.head == WORKTREE
            else read_blob(self.repo, self.diff.head, path)
        ) or b""

    def as_written(self, path: str, *, before: bool = False) -> str:
        """The path with the ending of its language: a program has none of its own (``bin/ship``)."""
        if suffix(path):
            return path
        return as_text_says(path, (read_blob(self.repo, self.diff.base, path) or b"") if before else self.read(path))

    def below(self, one: TouchedSymbol) -> tuple[list[str], list[Node]]:
        """The classes below a type that run its constructor, for they have none of their own; and the constructors of those that have one, where
        ``super()`` leads to its."""
        names = constructors_of(one.node)
        runs, built, begun, todo = self.answers(one.node.id, names), list[str](), dict[str, Node](), [one.node.id]
        while todo:
            found, todo = {u["id"] for u in _batch_query_callers(self.adapter, todo) if u["via"] == EdgeType.EXTENDS}, []
            for each in sorted(found.difference(built)):
                node, now = self._node(each), self.answers(each, names)
                if now is not None and now.id == f"{each.rpartition(':')[0]}.{names[0]}:{NodeKind.METHOD}":
                    if self._first(self._line(each)[1:], names) == runs:
                        begun[now.id] = now
                elif node is not None and not node.decorators and now == runs:
                    built.append(each)
                    todo.append(each)
        return built, list(begun.values())

    def _line(self, type_: str) -> list[str]:
        """The type and those above it, in the order in which a name is looked up (https://docs.python.org/3/howto/mro.html)."""
        if type_ not in self._lines:
            self._lines[type_] = [type_]  # where the bases lead back to it
            if bases := list(self._bases_of(type_)):
                self._lines[type_] = _merged(type_, bases, [self._line(base) for base in bases])[0]
        return self._lines[type_]

    def _bases_of(self, type_: str) -> dict[str, int]:
        """The bases of a type that the graph has, in their order, each with its place in the declaration."""
        rows = self.adapter.query(f"SELECT b.id, r.metadata FROM {LINKS} WHERE a.id = :id AND r.type = 'EXTENDS'", {"id": type_})
        return dict(sorted(((base, json.loads(more or "{}").get("nth_base", 0)) for base, more in rows), key=lambda one: one[1]))

    def _said_by(self, type_: str) -> list[str]:
        """The bases that stand in the declaration of a type, in their order."""
        said = self._declared(type_)
        return list(bases_of(said)) if said is not None else []

    def _declared(self, type_: str) -> Any | None:
        """The declaration of a type; of one that is gone, as it was."""
        node = self._node(type_)
        if node is None:
            return None
        is_gone = any(node is each for each in self.gone)
        source = read_blob(self.repo, self.diff.base, node.file_path) if is_gone else self.read(node.file_path)
        tree = syntax_tree(self.as_written(node.file_path, before=is_gone), source, in_part=True) if source else None
        return _declaration(tree.root_node, node.name, node.start_line or 0, node.end_line or 0) if tree is not None else None

    def _says(self, type_: str) -> tuple[list[str], str] | None:
        """What a type says but for its own name: two that say the same are one with another name."""
        node, said = self._node(type_), self._declared(type_)
        if node is None or said is None:
            return None
        return node.decorators or [], re.sub(rf"(?<![\w$]){re.escape(node.name)}(?![\w$])", "", said.text.decode("utf-8", "replace"))

    def keeps_all(self, one: TouchedSymbol) -> bool:
        """Whether each base that a type has no more is above it still, by another way or under another name, or brought nothing (``abc.ABC``)."""
        if one.node.id not in self._kept:
            self._kept[one.node.id] = self._keeps_all(one)
        return self._kept[one.node.id]

    def _keeps_all(self, one: TouchedSymbol) -> bool:
        assert one.differs is not None
        line = self._line(one.node.id)
        said = [says for each in line[1:] if (says := self._says(each)) is not None]
        for base in one.differs.bases_gone:
            were = self._named(one, base)
            is_there = bool(were) and all(id_ in line or self._says(id_) in said for id_ in were)
            if not is_there and not brings_nothing(self.adapter, self.repo, self.diff, one.node.id, base, self.head):
                return False
        return True

    def _members(self, types: Iterable[str]) -> dict[str, tuple[str, str]]:
        """By name the member that the first of these types has: its id and its kind."""
        out: dict[str, tuple[str, str]] = {}
        for each in types:
            for _, id_, name, kind in as_view(self.adapter).defines_from([each], _MEMBERS):
                out.setdefault(name, (id_, kind))
            for name, node in self._gone_with.get(each, {}).items():
                out.setdefault(name, (node.id, node.kind))
        return out

    @cached_property
    def _gone_with(self) -> dict[str, dict[str, Node]]:
        """The members of each type that went itself, by its id."""
        types = {n.id.rpartition(":")[0]: n.id for n in self.gone if n.kind in _TYPES}
        out: dict[str, dict[str, Node]] = {}
        for n in self.gone:
            if (around := types.get(n.id.rpartition(":")[0].rpartition(".")[0])) is not None:
                out.setdefault(around, {})[n.name] = n
        return out

    def _named(self, one: TouchedSymbol, base: str) -> list[str]:
        """The types that a base of this name can have been: the one beside the class, or in a file that the old one imports it from."""
        rows = self.adapter.query(
            f"SELECT id, file_path FROM CodeNode WHERE name = :name AND kind {among('kinds')}",
            {"name": base, "kinds": [str(k) for k in _TYPES]},
        )
        rows += [(n.id, n.file_path) for n in self.gone if n.name == base and n.kind in _TYPES]
        path = (one.before or one.node).file_path
        beside = [id_ for id_, at in rows if at in (path, one.node.file_path)]
        text = (read_blob(self.repo, self.diff.base, path) or b"").decode("utf-8", "replace") if not beside and len(rows) > 1 else ""
        said = [line for line in text.splitlines() if base in line and ("import" in line or "from" in line)]
        brought = [id_ for id_, at in rows if any(_module(at) in line for line in said)]
        return beside or brought or [id_ for id_, _ in rows]

    def _node(self, id_: str) -> Node | None:
        gone = next((n for n in self.gone if n.id == id_), None)
        rows = self.adapter.query(
            "SELECT name, kind, file_path, start_line, end_line, decorators, parameters, metadata FROM CodeNode WHERE id = :id", {"id": id_}
        )
        for name, kind, path, start, end, decorators, parameters, metadata in rows:
            said, more = json.loads(decorators or "[]"), json.loads(metadata or "{}")
            return Node(id_, name, NodeKind(kind), path, start, end, decorators=said, parameters=parameters, metadata=more)
        return gone


def _called(type_: str) -> str:
    return type_.rsplit(":", 2)[1].rpartition(".")[2]


def _module(path: str) -> str:
    """The word of an import that leads to a file."""
    file = PurePosixPath(path)
    return file.parent.name if file.stem in ("__init__", "index") else file.stem


class Lost(NamedTuple):
    """The members that types of Python lost with a base, each as one of the type itself, and the name of that base by the member's id, or "" where
    another base answers and none is gone. Who still uses them the search for what a diff removed finds (``review/removed_uses.py``)."""

    nodes: list[Node]
    base_of: dict[str, str]


NOTHING_LOST = Lost([], {})


def lost_by_bases(bases: Bases, touched: Iterable[TouchedSymbol]) -> Lost:
    out = Lost([], {})
    for one in touched:
        for node, base in (bases.lost(one) if is_python(one.node) else {}).values():
            out.nodes.append(node)
            out.base_of[node.id] = base
    return out
