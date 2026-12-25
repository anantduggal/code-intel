"""A package of another module: only the names it declares are looked up at first, and a declaration is read when somebody asks for it.

A project uses a few names of the packages it imports: the CLI of GitHub asks for 1,991 of the 43,140 that its 120 packages declare. What is
read of a package stands in a text for the next build (go_kept.py), one for each group of declarations that were read together.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pipeline.languages.engine import Grammar, text
from pipeline.languages.go_kept import Item
from pipeline.languages.go_parse import imports_of, outlined, part

if TYPE_CHECKING:
    from tree_sitter import Node, Range, Tree

_HEAD = ("package_clause", "import_declaration")
_AROUND = ("pointer_type", "parenthesized_type", "generic_type")  # of a receiver: `(t *Table[V])`


@dataclass
class Group:
    """Declarations that are read together: all of one name, in every file, and those that stand in one declaration with it."""

    names: set[str] = field(default_factory=set)
    places: list[tuple[int, Range]] = field(default_factory=list)  # the number of the file, and where the declaration stands


class Outline:
    """Which names the files of a package declare, and where. ``sure`` is not given where a file cannot be read, or sets several
    declarations on one line: then the files are read whole."""

    def __init__(self, grammar: Grammar, items: Sequence[Item]) -> None:
        self._grammar, self._items = grammar, items
        self.groups: dict[str, Group] = {}
        self.types: set[str] = set()
        self._heads: list[tuple[list[Range], list[Range], bool]] = []  # the package clause, the imports, and whether one has a dot
        self._read: list[bytes] = []  # each file as its tree has it, see `outlined`
        self.sure = all(self._add(i, item) for i, item in enumerate(items))

    def _add(self, i: int, item: Item) -> bool:
        source = item.source
        tree, read = outlined(self._grammar, source, own=False)
        self._read.append(read)
        root = tree.root_node
        clause, imports = [], []
        self._heads.append((clause, imports, any(name == "." for name, _path in imports_of(root, source))))
        if root.has_error:
            return False
        for decl in root.named_children:
            if decl.type == "comment":
                continue
            where = _lines_of(decl, source)
            if where is None:
                return False
            if decl.type in _HEAD:
                (clause if decl.type == "package_clause" else imports).append(where)
                continue
            names = _names_of(decl, source)
            if names is None:
                return False
            if decl.type == "type_declaration":
                self.types |= names
            self._join(names, (i, where))
        return True

    def _join(self, names: set[str], place: tuple[int, Range]) -> None:
        found = {id(group): group for name in names if (group := self.groups.get(name)) is not None}
        group, *others = sorted(found.values(), key=lambda each: -len(each.names)) or [Group()]
        for other in others:
            group.places += other.places
            names = names | other.names
        if others:
            group.places.sort(key=lambda each: (each[0], each[1].start_byte))
        group.places.append(place)
        group.names |= names
        self.groups.update(dict.fromkeys(names, group))

    def trees(self, group: Group) -> Iterator[tuple[Item, Tree]]:
        """Each file with the tree of what it says of the group: the package clause, the imports if something uses them, and the declarations."""
        from tree_sitter import Parser

        by_file: dict[int, list[Range]] = {}
        for i, where in group.places:
            by_file.setdefault(i, []).append(where)
        for i, places in by_file.items():
            clause, imports, dot = self._heads[i]
            used = dot or any(b"." in self._read[i][each.start_byte : each.end_byte] for each in places)
            ranges = sorted([*clause, *(imports if used else ()), *places], key=lambda each: each.start_byte)  # as they stand in the file
            yield self._items[i], Parser(self._grammar.language, included_ranges=ranges).parse(self._read[i])


def _lines_of(decl: Node, source: bytes) -> Range | None:
    """Where a declaration stands, to the end of its last line, which ends it (Go spec, "Semicolons"); None where more stands there."""
    from tree_sitter import Range

    end = source.find(b"\n", decl.end_byte)
    rest = source[decl.end_byte : end if end >= 0 else len(source)]
    if rest.strip() and not rest.lstrip().startswith(b"//"):
        return None
    row, column = decl.end_point
    if end < 0:
        return Range(decl.start_point, (row, column + len(rest)), decl.start_byte, len(source))
    return Range(decl.start_point, (row + 1, 0), decl.start_byte, end + 1)


def _names_of(decl: Node, source: bytes) -> set[str] | None:
    """The names of the package that a declaration belongs to: for a method that of its type."""
    if decl.type == "function_declaration":
        return {text(part(decl, "name"), source)}
    if decl.type in ("type_declaration", "var_declaration", "const_declaration"):
        specs = [s for c in decl.named_children for s in (c.named_children if c.type == "var_spec_list" else [c])]
        return {text(name, source) for spec in specs for name in spec.children_by_field_name("name")}
    if decl.type == "method_declaration":
        given = next((c for c in part(decl, "receiver").named_children if c.type == "parameter_declaration"), None)
        of = given.child_by_field_name("type") if given is not None else None
        while of is not None and of.type in _AROUND:
            of = next((c for c in of.named_children if c.type != "comment"), None)
        return {text(of, source)} if of is not None and of.type == "type_identifier" else None
    return None


class Outside:
    """What is known of one package so far."""

    def __init__(self, items: Sequence[Item], key: str, before: Sequence[Any]) -> None:
        """``before``: what the last build kept of it, see `as_data`."""
        self.items, self.key = items, key
        same = bool(before) and before[0] == key
        self.numbers: dict[str, int] = dict(before[1]) if same else {}  # name -> its text; -1: the package does not declare it
        self.texts: list[str] = list(before[2]) if same else []
        self.ready: set[str] = set()  # the names that are in the tables, or nowhere
        self.outline: Outline | None = None
        self.whole = False  # read as a whole, so every name is ready

    def take(self, names: set[str], said: str) -> None:
        """Keep the text of a group that was read."""
        self.numbers.update(dict.fromkeys(names, len(self.texts)))
        self.texts.append(said)

    def as_data(self) -> tuple[str, Mapping[str, int], list[str]]:
        return self.key, self.numbers, self.texts
