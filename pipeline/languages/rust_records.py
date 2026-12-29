"""What reading a Rust file gives, kept for the next update: then a file that did not change is not read again.

Of each file there are two parts. Its head (`Head`) is what its text says alone, with the macros of the project: which modules it declares, what of it stands in
macro calls. With the heads the files are placed in the module tree. Its record is all that its declarations then put into the state of the plug-in and into
the graph. It holds for one place in the module tree, and is written before any other stage sees it: nothing of another file is in it.

A file is always read into a state of its own (`Declared`), which is put into that of the project. So a record that is read back goes the same way as a file
that was read now.
"""

from __future__ import annotations

import hashlib
import io
import pickle
import zlib
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple, cast, get_args, get_origin, get_type_hints

from code_intel.graph import GraphReader
from code_intel.models import Edge, Node
from pipeline.languages.rust import (
    Crate,
    ForAParameter,
    Item,
    MacroAttribute,
    Module,
    RustFile,
    Use,
    _Block,
    _RepoState,
    of_a_module,
    of_a_type,
)
from pipeline.languages.rust_update import words_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from types import NotImplementedType

    from code_intel.graph import KnowledgeGraph
    from pipeline.languages.rust_update import Word
    from pipeline.symbol_table import SymbolTable
    from pipeline.what_was_read import Entry

#: What a stored record can be damaged by, and what reading it raises then: the file is read again.
_DAMAGED = (pickle.UnpicklingError, EOFError, ArithmeticError, AttributeError, ImportError, LookupError, TypeError, ValueError, zlib.error)
_LISTS = ("impl_links", "impls", "blankets", "uses", "derefs", "assoc_links", "macro_defs")
_BY_NAME = ("items", "fn_items", "fn_uses", "item_macros", "bodies", "macro_attributes")  # each key is of one file
_SHARED = (
    "items",
    "children",
    "uses",
    "public_children",
    "child_scopes",
    "child_scope_paths",
    "doubles",
)  # of a module: a block in it has the same ones (`Module.inside_block`)


class Head(NamedTuple):
    rules: str  # a digest of the macros that it writes, "" for none
    definitions: list  # and what each of them does with the items that it gets (rust_unfold.definitions_in)
    modules: list  # what `RustPlugin._mod_decls` gives
    blanks: list  # `RustFile.blanks` and `in_calls`
    in_calls: list
    paths: list  # the paths that its attributes name (rust_roots.py), each with its line


class _ModuleAdditions(NamedTuple):
    items: dict[str, list[Item]]
    uses: list[Use]
    children: dict[str, Module]
    doubles: dict[str, list[Module]]
    public: set[str]
    scopes: dict[str, tuple[str, ...]]
    scope_paths: dict[str, tuple[str, ...]]
    gates: tuple[str, ...]
    macro_use: bool


class _CrateRecord(NamedTuple):
    exports: dict[str, Item]
    imports: list[tuple[str, set[str] | None]]
    prelude: bool | None


class _FileRecord(NamedTuple):
    lists: list
    by_name: list
    words: set[str]
    nodes: list
    edges: list
    symbols: list
    additions: list[tuple]
    crate: _CrateRecord


def digest_of(text: str) -> str:
    return hashlib.blake2b(text.encode(), digest_size=12).hexdigest()


def packed(what: object) -> bytes:
    return zlib.compress(pickle.dumps(what, 5), 1)


def heads_of(data: bytes) -> dict[str, Head]:
    """The heads that are kept, {} where they cannot be read."""
    try:
        found = GraphReader(io.BytesIO(zlib.decompress(data))).load()
        return {path: Head(*head) for path, head in found.items()}
    except _DAMAGED:
        return {}


@dataclass
class Declared:
    """What one file declares: in place of the graph and of the symbol table while it is read, and beside a state of its own."""

    st: _RepoState
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    symbols: list[Node] = field(default_factory=list)
    _by_id: dict[str, Node] = field(default_factory=dict)

    def add_node(self, node: Node) -> None:
        self.nodes.append(node)
        self._by_id[node.id] = node

    def get_node(self, node_id: str) -> Node | None:
        return self._by_id.get(node_id)

    def add_edge(self, edge: Edge) -> None:
        self.edges.append(edge)

    def add(self, node: Node) -> None:
        self.symbols.append(node)

    def put_into(self, graph: KnowledgeGraph, symtab: SymbolTable, st: _RepoState) -> None:
        for node in self.nodes:
            graph.add_node(node)
        for edge in self.edges:
            graph.add_edge(edge)
        for node in self.symbols:
            symtab.add(node)
        for name in _LISTS:
            getattr(st, name).extend(getattr(self.st, name))
        for name in _BY_NAME:
            getattr(st, name).update(getattr(self.st, name))
        st.in_item_macros |= self.st.in_item_macros


def _known(_at: int) -> object:
    """Stands in a record for what is outside of the file: `_Reader` gives the project's own in its place."""
    raise pickle.UnpicklingError("only a reader of records knows it")


def _block_in(_module: Module) -> Module:
    """Stands in a record for the module of a block in a function, which shares what is around it (`Module.inside_block`, `_Reader`)."""
    raise pickle.UnpicklingError("only a reader of records knows it")


def _set_order(value: object) -> tuple[str, object]:
    """An order for the values that can occur in a declaration's sets."""
    kind = type(value).__name__
    if isinstance(value, tuple):
        return kind, tuple(map(_set_order, value))
    if isinstance(value, frozenset):
        return kind, tuple(sorted(map(_set_order, value)))
    if value is None or isinstance(value, (bool, bytes, int, str)):
        return kind, value
    raise TypeError(f"Rust records cannot order a set of {kind}")


class _OrderedSet:
    """The stored spelling of a set. Loading it makes the original builtin type."""

    def __init__(self, value: set | frozenset) -> None:
        self.kind = type(value)
        self.values = tuple(map(_ordered, sorted(value, key=_set_order)))

    def __reduce__(self) -> tuple:
        return self.kind, (self.values,)


def _ordered(value: object) -> object:
    """Order sets inside a field whose declared type can contain them."""
    if isinstance(value, (set, frozenset)):
        return _OrderedSet(value)
    if isinstance(value, tuple):
        return tuple(map(_ordered, value))
    if isinstance(value, list):
        return list(map(_ordered, value))
    if isinstance(value, dict):
        return {_ordered(key): _ordered(value[key]) for key in sorted(value, key=_set_order)}
    return value


def _contains_set(annotation: object) -> bool:
    return annotation in (set, frozenset) or get_origin(annotation) in (set, frozenset) or any(map(_contains_set, get_args(annotation)))


def _ordered_fields(cls: type) -> tuple[str | int, ...]:
    return tuple(
        at if issubclass(cls, tuple) else name for at, (name, hint) in enumerate(get_type_hints(cls).items()) if _contains_set(hint)
    )


_DECLARATION_OBJECTS = (Crate, Item, Module, Use, Node, Edge, _Block, ForAParameter, MacroAttribute)
_ORDERED_FIELDS: dict[type, tuple[str | int, ...]] = {
    cls: names for cls in (*_DECLARATION_OBJECTS, _FileRecord, _ModuleAdditions, _CrateRecord) if (names := _ordered_fields(cls))
}


class _Reader(GraphReader):
    """A record as data: only what a record is made of is let in, and what stands outside of the file is the project's own (``known``)."""

    _ours = GraphReader._ours | {(cls.__module__, cls.__qualname__) for cls in (Item, Module, Use, _Block, ForAParameter, MacroAttribute)}
    _ours |= {("collections", "defaultdict"), *(("builtins", name) for name in ("list", "tuple", "set", "frozenset"))}

    def __init__(self, data: bytes, known: Callable[[int], object]) -> None:
        super().__init__(io.BytesIO(zlib.decompress(data)))
        self._outside, self._blocks = {"_known": known, "_block_in": self._block}, list[Module]()

    def find_class(self, module: str, name: str) -> Callable[..., object]:
        return self._outside[name] if module == __name__ and name in self._outside else super().find_class(module, name)

    def _block(self, within: Module) -> Module:
        block = Module.__new__(Module)
        block.within = within
        self._blocks.append(block)
        return block

    def load(self) -> tuple:
        record = super().load()
        for block in self._blocks:  # an outer one first; what is around it is whole now
            for name in _SHARED:
                setattr(block, name, getattr(block.within, name))
        return record


class _Elsewhere(dict[int, Module]):
    """In place of what is outside of a file, where only that file is looked at."""

    def __missing__(self, at: int) -> Module:
        self[at] = Module(Crate("", "", "", "", ""), (f"outside {at}",), "")
        return self[at]


class _Writer(pickle.Pickler):
    def __init__(self, into: io.BytesIO, known: Sequence[object]) -> None:
        super().__init__(into, 5)
        self._known = {id(each): i for i, each in enumerate(known)}

    def reducer_override(self, obj: object) -> tuple | NotImplementedType:
        """Asked for objects alone, not for each text and number."""
        kind = type(obj)
        if kind is Module or kind is Crate:
            if (at := self._known.get(id(obj))) is not None:
                return _known, (at,)
            if isinstance(obj, Module) and obj.within is not None:
                own = {name: value for name, value in vars(obj).items() if name not in _SHARED and name != "within"}
                own.update((name, _ordered(own[name])) for name in _ORDERED_FIELDS.get(Module, ()) if isinstance(name, str) and name in own)
                return _block_in, (obj.within,), own
        if fields := _ORDERED_FIELDS.get(kind):
            if isinstance(obj, tuple):
                values = list(obj)
                for at in cast("tuple[int, ...]", fields):
                    values[at] = _ordered(values[at])
                return tuple, (values,)
            state = vars(obj)
            new, args, _state, *rest = obj.__reduce_ex__(5)
            names = cast("tuple[str, ...]", fields)
            return new, args, {**state, **{name: _ordered(state[name]) for name in names}}, *rest
        return NotImplemented


class _Place:
    """A file where it stands in the module tree: the modules in it that the tree has already, and what of them it can add to."""

    def __init__(self, rf: RustFile) -> None:
        assert rf.module is not None
        self.rf, self.modules, self.crate = rf, [rf.module], rf.module.crate
        for module in self.modules:  # it grows: those of `mod a { mod b; }`
            inner = [*module.children.values(), *(double for doubles in module.doubles.values() for double in doubles)]
            self.modules += [child for child in inner if child.inline and child.file == module.file]
        above, module = list[Module](), rf.module
        while module.parent is not None:
            module = module.parent
            above.append(module)
        self.root = module
        self.known: list[object] = [self.crate, *self.modules, *above]

    def key(self) -> str:
        """All that reading the file asks of its place."""
        crate, rf = self.crate, self.rf
        of_the_crate = crate.name, crate.package, crate.kind, crate.root, crate.manifest_dir
        modules = [
            (m.path, m.cfg, m.gates, m.macro_use, [*m.children], {name: len(of) for name, of in m.doubles.items()}) for m in self.modules
        ]
        said = repr((of_the_crate, modules, rf.path, rf.is_test, rf.orphan, self.root is self.modules[0]))
        return digest_of(said)

    def counts(self) -> list[tuple]:
        """How much there is of what is only added to, before the file is read."""
        return [
            (
                {name: len(items) for name, items in m.items.items()},
                len(m.uses),
                {*m.children},
                {name: len(of) for name, of in m.doubles.items()},
            )
            for m in (*self.modules, self.root)
        ]

    def added(self, before: list[tuple]) -> list[tuple]:
        """What the file added to each module, and to the root of its crate, which gets what it exports."""

        def more(now: Mapping[str, list], was: Mapping[str, int]) -> dict[str, list]:
            return {name: of[was.get(name, 0) :] for name, of in now.items() if len(of) > was.get(name, 0)}

        of_modules = [
            _ModuleAdditions(
                more(m.items, items),
                m.uses[uses:],
                {name: child for name, child in m.children.items() if name not in children},
                more(m.doubles, doubles),
                {*m.public_children},
                {**m.child_scopes},
                {**m.child_scope_paths},
                m.gates,
                m.macro_use,
            )
            for m, (items, uses, children, doubles) in zip(self.modules, before, strict=False)
        ]
        return [*of_modules, (more(self.root.items, before[-1][0]) if self.root is not self.modules[0] else {},)]

    def put(self, added: list[tuple]) -> None:
        for module, (items, uses, children, doubles, public, scopes, scope_paths, gates, macro_use) in zip(
            self.modules, added, strict=False
        ):
            for name, of in items.items():
                module.items[name].extend(of)
            module.uses.extend(uses)
            module.children.update(children)
            for name, of in doubles.items():
                module.doubles.setdefault(name, []).extend(of)
            module.public_children |= public
            module.child_scopes.update(scopes)
            module.child_scope_paths.update(scope_paths)
            module.gates, module.macro_use = gates, macro_use
        for name, of in added[-1][0].items():
            self.root.items[name].extend(of)


#: What an item is that no other file can know: where it stands, and what the stages behind the reading put into it.
_ITS_OWN = frozenset(
    {"holds", "behind", "members", "traits", "other_owners", "deref", "either", "assoc", "impl_trait", "trait_impls", "await_output"}
)
_OF_A_NODE = ("parameters", "decorators", "is_async", "is_test", "metadata")


class Whole(NamedTuple):
    """What of a file can change the meaning of anything."""

    blankets: object = ()  # its impls for a type parameter
    gates: object = ()  # the `cfg`s of the modules in it
    exports: object = ()  # the macros that it gives to other crates, and those that it takes from them
    imports: object = ()
    prelude: bool | None = None


class Said(NamedTuple):
    """What a record says that another file can know, by what it is entered under."""

    items: dict[str, tuple[Item, object]]  # by the id of the node
    uses: dict[object, Use]
    impls: dict[object, tuple[str, ...]]  # an impl or a part of one -> the last names of its type and its trait
    names: dict[object, Entry]  # what a module says of a name in it
    whole: Whole


def said_to_others(data: bytes, known: Callable[[int], object]) -> Said:
    """The declarations of a file, but for the lines that they stand on, their comments, what is declared in a function, and what is not `pub` in a module of the
    same file, `mod tests { fn one() {} }`. An impl holds everywhere, wherever it stands. ``known``: what stands outside of the file."""
    record = _Reader(data, known).load()
    in_lists, in_dicts, words, nodes, _edges, _symbols, added, (exports, imports, prelude) = record
    lists, by_name = dict(zip(_LISTS, in_lists, strict=True)), dict(zip(_BY_NAME, in_dicts, strict=True))
    by_id = {node.id: node for node in nodes}

    def is_known(item: Item) -> bool:
        if item.owner is not None and item.owner_item is None:
            return True
        around = item.owner_item or item
        return around.holds is None and not _is_inside(around.module, around.scope)

    def plain(what: object) -> object:
        if isinstance(what, Item):
            return what.node_id
        if isinstance(what, Module):
            return what.path
        if isinstance(what, (_Block, ForAParameter)):
            return tuple(plain(value) for value in vars(what).values())
        if isinstance(what, dict):
            return tuple((key, plain(value)) for key, value in what.items())
        return tuple(plain(each) for each in what) if isinstance(what, (list, tuple)) else what

    def of_an_item(item: Item) -> object:
        own = [(name, plain(value)) for name, value in vars(item).items() if name not in _ITS_OWN and name != "inner_attributes"]
        return own, [attribute for attribute, _line in item.inner_attributes], [getattr(by_id[item.node_id], name) for name in _OF_A_NODE]

    def last(path: tuple[str, ...] | None) -> str:
        return path[-1] if path else ""

    uses: dict[object, Use] = {
        (use.name, use.path, use.module.path, use.public, use.scope, use.gates): use
        for use in lists["uses"]
        if use.block is None and not _is_inside(use.module, None if use.public else use.scope)
    }
    impls: dict[object, tuple[str, ...]] = {
        plain((block, of, trait, how)): (last(of), last(trait)) for block, of, trait, how in lists["impls"]
    }
    impls |= {plain(link): (link[2], last(link[4])) for link in lists["impl_links"]}
    impls |= {plain(deref): (deref[2],) for deref in lists["derefs"]}
    impls |= {plain(assoc): (assoc[2], last(assoc[3])) for assoc in lists["assoc_links"]}
    names: dict[object, Entry] = {word: of_a_type(word) for word in words}
    gates = []
    for at, of in enumerate(added[:-1]):
        bindings, _uses, children, doubles, public, scopes, scope_paths, *more = of
        module = known(at + 1)
        module_key = of_a_module(cast("Module", module))
        gates.append(more)
        for name in {*children, *doubles, *public, *scopes}:
            names[at, name, name in public, scopes.get(name), scope_paths.get(name), len(doubles.get(name, ()))] = module_key, name
        for binding, targets in bindings.items():
            if binding.endswith("#"):  # `#[proc_macro_derive(Show)] fn make` binds `Show` separately from `make`
                names[at, binding, tuple(item.node_id for item in targets)] = module_key, binding[:-1]
    items = {node_id: (item, of_an_item(item)) for node_id, item in by_name["items"].items() if is_known(item)}
    return Said(items, uses, impls, names, Whole(plain(lists["blankets"]), gates, sorted(exports), imports, prelude))


def _is_inside(module: Module, scope: tuple[str, ...] | None) -> bool:
    """Whether a name is known in one module of the file alone, that no other file stands below."""
    return module.real.inline and scope == module.path


_NOTHING = Said({}, {}, {}, {}, Whole())


class Differs(NamedTuple):
    items: list[Item]
    uses: list[Use]
    impls: list[tuple[str, ...]]
    names: list[Entry]
    came: Counter[Word]  # what is a name in the file, and was none or fewer times
    went: Counter[Word]


def _as_it_stood(modules: list) -> Callable[[int], object]:
    """The crate and the modules around a record, by what is kept of them: enough to say under what a name is entered."""
    crate = Crate("", "", "", modules[0][0], "")
    known, above = [crate, *(Module(crate, tuple(path), "") for _root, path in modules)], _Elsewhere()
    return lambda at: known[at] if at < len(known) else above[at]


class Records:
    """The records of the last build, by file, and those of this one."""

    def __init__(self, kept: Mapping[str, list], before: KnowledgeGraph | None) -> None:
        """``kept``: by file the key of its place, its record, and the modules that the tree has in it."""
        self._was, self._before, self.now = kept, before, dict[str, list]()

    def says_the_same(self, path: str) -> bool:
        """Whether a file that was read now says to others what it said, in the same place."""
        was, now = self._was.get(path), self.now.get(path)
        if was is None or now is None or was[0] != now[0]:
            return False
        differs = self.differs(path)
        return differs is not None and not any(differs)

    def stand_elsewhere(self, paths: Iterable[str]) -> bool:
        """Whether one of these files, which did not change, has another place in the module tree, or its declarations are read by other macros."""
        return any(path not in self._was or path not in self.now or self._was[path][0] != self.now[path][0] for path in paths)

    def differs(self, path: str) -> Differs | None:
        """What a file that was read now says to others and did not say, or the other way round; None where that can mean anything."""
        kept = [each.get(path) for each in (self._was, self.now)]
        try:
            was, now = (said_to_others(each[1], _as_it_stood(each[2])) if each is not None else _NOTHING for each in kept)
        except _DAMAGED:
            return None
        if was.whole != now.whole and ((was is not _NOTHING and now is not _NOTHING) or was.whole.blankets or now.whole.blankets):
            return None  # a file that comes or goes says of itself alone what else holds for the whole of one
        items = [
            each.items[name][0]
            for name in was.items.keys() | now.items.keys()
            for each in (was, now)
            if name in each.items and was.items.get(name, ("", None))[1] != now.items.get(name, ("", None))[1]
        ]
        uses = [(was.uses | now.uses)[key] for key in was.uses.keys() ^ now.uses.keys()]
        impls = [(was.impls | now.impls)[key] for key in was.impls.keys() ^ now.impls.keys()]
        names = [(was.names | now.names)[key] for key in was.names.keys() ^ now.names.keys()]
        there, before = (words_of((item for item, _said in each.items.values()), each.uses.values()) for each in (now, was))
        return Differs(items, uses, impls, names, there - before, before - there)

    def read(self, rf: RustFile, st: _RepoState, macros: str) -> Declared | None:
        """What an unchanged file declares, from its record; None where there is none for this place and for these ``macros``."""
        key, data, modules = self._was.get(rf.path, ("", b"", []))
        place = _Place(rf)
        if not data or key != f"{macros} {place.key()}" or self._before is None:
            return None
        try:
            lists, by_name, words, nodes, edges, symbols, added, (exports, imports, prelude) = _Reader(data, place.known.__getitem__).load()
            for node in nodes:
                node.source = self._before.get_node(node.id).source  # type: ignore[union-attr]  # not there: damaged
        except _DAMAGED:
            return None
        part = _state_beside(st)
        for name, value in (*zip(_LISTS, lists, strict=True), *zip(_BY_NAME, by_name, strict=True)):
            setattr(part, name, value)
        part.in_item_macros = words
        place.put(added)
        _give(place.crate, exports, imports, prelude)
        self.now[rf.path] = [key, data, modules]
        return Declared(part, nodes, edges, symbols)

    def written(self, rf: RustFile, st: _RepoState, macros: str, emit: Callable[[Declared], None]) -> Declared:
        """What a file declares that is read now (``emit``), and its record."""
        place, declared = _Place(rf), Declared(_state_beside(st))
        key, before, crate = f"{macros} {place.key()}", place.counts(), place.crate
        outside = crate.macro_exports, crate.macro_imports
        crate.macro_exports, crate.macro_imports = {}, []
        try:
            emit(declared)
        finally:
            (exports, imports), (crate.macro_exports, crate.macro_imports) = (crate.macro_exports, crate.macro_imports), outside
        part, into, sources = declared.st, io.BytesIO(), [node.source for node in declared.nodes]
        for node in declared.nodes:  # the stored graph has the text
            node.source = None
        of_the_crate = _CrateRecord(exports, imports, crate.std_prelude if rf.path == crate.root else None)
        lists, by_name = [getattr(part, name) for name in _LISTS], [{**getattr(part, name)} for name in _BY_NAME]
        _Writer(into, place.known).dump(
            _FileRecord(
                lists, by_name, part.in_item_macros, declared.nodes, declared.edges, declared.symbols, place.added(before), of_the_crate
            )
        )
        for node, source in zip(declared.nodes, sources, strict=True):
            node.source = source
        _give(crate, *of_the_crate)
        self.now[rf.path] = [
            key,
            zlib.compress(into.getvalue(), 1),
            [[module.crate.root, [*module.path]] for module in place.modules],
        ]
        return declared


def _state_beside(st: _RepoState) -> _RepoState:
    """For one file: it knows the project's files and macros, and has nothing declared."""
    return _RepoState(files=st.files, crates=st.crates, modules=st.modules, fn_macros=st.fn_macros)


def _give(crate: Crate, exports: dict[str, Item], imports: list, prelude: bool | None) -> None:
    crate.macro_exports.update(exports)
    crate.macro_imports.extend(imports)
    if prelude is not None:
        crate.std_prelude = prelude
