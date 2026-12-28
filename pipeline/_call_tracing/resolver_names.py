"""Call tracing: resolver names."""

from __future__ import annotations

import ast
import builtins
import functools
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from tree_sitter import Node as SyntaxNode
from tree_sitter import Parser

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline._call_tracing.bindings import _collect_receiver_hints
from pipeline._call_tracing.callee_syntax import _walk_for_calls
from pipeline._call_tracing.expressions import _assigned_hints, _holds_statements
from pipeline._call_tracing.imports import _library_type
from pipeline._call_tracing.indices import import_bound_names
from pipeline._call_tracing.model import _FIELD, PY_LANGUAGE, _is_property, _is_typing_only, logger
from pipeline._call_tracing.scope_syntax import (
    _BUILT_IN,
    _LOCAL_BINDING_FENCES,
    _LOCAL_BINDING_TYPES,
    _collect_local_bindings,
    _one_of,
    _options,
    _own_nodes,
    _scope_nodes,
)
from pipeline._call_tracing.type_text import _First, _holds_class, _local_class_name, _normalize_annotation, _union_members
from pipeline._call_tracing.walk import _file_id, _Found, _merged, _names, _names_in_type, _unimported_file_defs
from pipeline.class_scope import class_in_scope, names_in_full
from pipeline.parse_cache import cached_parse
from pipeline.py_declared_types import module_type_aliases, place_of, type_statements, types_of_variables
from pipeline.py_declared_types import split_top_level as _split_top_level
from pipeline.py_imports import imported_as, records, typing_name
from pipeline.source import parse_python, read_source

if TYPE_CHECKING:
    from pipeline._call_tracing.imports import _Own
    from pipeline._call_tracing.model import _T, RawCall, _Exact, _Slot
    from pipeline._call_tracing.resolver import _ClassResolver


def class_ref(self: _ClassResolver, ann: str, file_path: str, scope: Mapping[str, tuple[str, str]] | None = None) -> str | None:
    """The project class type text ``ann`` names in ``file_path``'s scope: a class, or a union's project class
    (``Union[str, Text]``, ``Optional[TextType]``), of several each as possible; None for none."""
    found = sorted(self.type_classes(ann, file_path, scope))
    return self.ways.take(found, unsure=False) if found else None


def type_classes(self: _ClassResolver, ann: str, file_path: str, scope: Mapping[str, tuple[str, str]] | None = None) -> frozenset[str]:
    """Every project class a value of type ``ann`` may be: the class it names, or each union member's, a module
    type alias expanded (``str`` and other classes outside the repository add none). Cached as a whole: a
    member's answer cut short at the depth limit is never cached as its own."""
    text, line = place_of(ann)
    if line is not None:
        with self._read_from(file_path, line):
            return self.type_classes(text, file_path, scope)
    local = (
        tuple(
            sorted(
                {
                    (name, hint[1])
                    for name in re.findall(r"\b\w+\b", text)
                    if (hint := scope.get(name)) is not None and hint[0] == "local_class"
                }
            )
        )
        if scope
        else ()
    )
    return self._memo(self._type_cache, (text, file_path, local), frozenset(), self._type_classes, text, file_path, 0, dict(local))


def _read_from(self: _ClassResolver, file_path: str, line: int) -> AbstractContextManager[None]:
    """Names are read as the function or class body that begins at ``line`` reads them, 0 for the module, whoever asks."""
    return self._read_with(self.own_imports.at(file_path, line))


@contextmanager
def _read_with(self: _ClassResolver, own: _Own) -> Iterator[None]:
    outer, self.imports.own = self.imports.own, own
    try:
        yield
    finally:
        self.imports.own = outer


def _type_classes(self: _ClassResolver, ann: str, file_path: str, depth: int, local: Mapping[str, str] | None = None) -> frozenset[str]:
    self._note(file_path)  # the names in ``ann`` are bound by its imports and definitions
    members = _union_members(ann)
    if depth > 4:
        return frozenset()
    if len(members) != 1:
        parts = [
            part
            for member in members
            for part in ([(member, file_path, False)] if _local_class_name(member, local) else self._bounds(member, file_path))
        ]
        found = [
            self.ways.answers(lambda m=m, at=at, bound=bound: self._type_classes(m, at, depth + 1, None if bound else local))
            for m, at, bound in parts
        ]
        named = {c for (*_, by_bound), (values, _) in zip(parts, found, strict=True) if not by_bound for value in values for c in value}
        classes = dict.fromkeys(
            c for values, _ in found for value in values for c in sorted(value) if c in named or named.isdisjoint(self._certain_bases(c))
        )
        self.beside |= {self._outside_type(m, at) for (m, at, _), (values, _) in zip(parts, found, strict=True) if not any(values)}
        if any(unsure for _, unsure in found):  # any of them may be the only one
            return self.ways.take([*(frozenset({c}) for c in classes), frozenset()], unsure=True)
        return frozenset(classes)
    cls = self._named_class(members[0], file_path, local)
    if cls is not None:
        return frozenset({cls})
    if bounds := [(text, at) for text, at, by_bound in self._bounds(members[0], file_path) if by_bound]:  # ``T``: what it is bound to
        return frozenset().union(*(self._type_classes(text, at, depth + 1) for text, at in bounds))
    alias = self._type_alias(members[0], file_path)
    if alias is None:
        return frozenset()
    with self._read_from(alias[1], 0):
        return self._type_classes(alias[0], alias[1], depth + 1)


def _bounds(self: _ClassResolver, member: str, file_path: str, depth: int = 0) -> list[tuple[str, str, bool]]:
    """What a member of a union is, with the file to read it in: itself, or for a type variable what it is bound to (True), as it stands
    for that or a class below it (``Command | C`` with ``C = TypeVar("C", bound=Command)`` is a ``Command``)."""
    origins = self._origins((file_path, member)) if member.isidentifier() and depth < 4 else ()
    bound = next(((texts, at) for at, name in origins if (texts := self._type_variables(at).get(name))), None)
    if bound is None:
        return [(member, file_path, depth > 0)]
    return [part for text in bound[0] for m in _union_members(text) for part in self._bounds(m, bound[1], depth + 1)]


def _outside_type(self: _ClassResolver, ann: str, file_path: str) -> str:
    """The full name of a type that is no project class (``str``, ``typing.Sequence``, ``requests.Session``)."""
    name, _, arguments = ann.partition("[")
    full = self.outside_name(file_path, name) or name
    if full in ("typing.Literal", "typing_extensions.Literal") and all(a[:1] in "'\"" for a in _split_top_level(arguments[:-1])):
        return "str"
    return full


def _type_alias(self: _ClassResolver, name: str, file_path: str, depth: int = 0) -> tuple[str, str] | None:
    """(type text, defining file) of the module type alias ``name`` in ``file_path``'s scope: defined there, or
    imported from the module that defines it or re-exports it."""
    if not name.isidentifier() or self.repo_path is None or depth > 3:
        return None
    self._note(file_path)
    text = self._file_aliases(file_path).get(name)
    if text is not None:
        return text, file_path
    origin = self._name_origin(file_path, name)
    return self._type_alias(origin[1], origin[0], depth + 1) if origin is not None else None


def alias_uses(self: _ClassResolver, file_path: str, name: str) -> list[RawCall]:
    """What the value of the type alias that ``name`` (``SessionDep``, ``deps.SessionDep``) means in ``file_path`` calls
    and is handed, an alias in its value included. Nothing for any other name."""
    key = (file_path, name)
    if key not in self._alias_uses:
        self._alias_uses[key] = ([], frozenset())  # an alias of itself
        outer, self.reads = self.reads, set()
        try:
            uses = self._uses_of_alias(file_path, name)
        except _First:
            del self._alias_uses[key]
            raise
        finally:
            read, self.reads = self.reads, outer
        self._alias_uses[key] = (uses, frozenset(read))
    uses, files = self._alias_uses[key]
    if self.reads is not None:
        self.reads |= files
    return uses


def is_type(self: _ClassResolver, file_path: str, no_type_if: tuple[tuple[str, str], ...]) -> bool:
    """Whether a name in an annotation of ``file_path`` is one of a type (``_names_in_type``)."""
    return not any(self.typing_name(file_path, written) == special for special, written in no_type_if)


def _method_typing_name(self: _ClassResolver, file_path: str, written: str) -> str | None:
    """``typing_name`` by the file's imports."""
    key = (file_path, written)
    if key not in self._typing_names:
        self._typing_names[key] = typing_name(records(self.graph.get_node(_file_id(file_path))), written)
    return self._typing_names[key]


def _method_imported_as(self: _ClassResolver, file_path: str, written: str) -> Iterator[tuple[str, str]]:
    """``imported_as`` by the file's imports."""
    return imported_as(records(self.graph.get_node(_file_id(file_path))), written)


def type_behind(self: _ClassResolver, file_path: str, name: str) -> tuple[str, str, list[SyntaxNode], bool] | None:
    """The module and the name there of a variable that ``name`` (``Reply``, ``kinds.Reply``) means in ``file_path``, and the types that it
    is set to, and whether it is set once; None when it is no variable of a module of the repository."""
    origin = (file_path, name) if name in self._types_of_variables(file_path) else self._value_origin(file_path, name)
    for module, there in self._origins(origin):
        self._note(module)
        if (types := self._types_of_variables(module).get(there)) is not None:
            bound = self.same_file.get((module, there), "")  # by a class or a def in another branch
            once = types[1] and not self.import_binds(module, there) and (not bound or bound.endswith(f":{NodeKind.CONSTANT}"))
            return module, there, types[0], once
    return None


def _types_of_variables(self: _ClassResolver, file_path: str) -> dict[str, tuple[list[SyntaxNode], bool]]:
    if file_path not in self._variable_types:
        tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
        typing_name = functools.partial(self.typing_name, file_path)
        self._variable_types[file_path] = {} if tree.root_node.has_error else types_of_variables(tree.root_node, typing_name)
    return self._variable_types[file_path]


def _uses_of_alias(self: _ClassResolver, file_path: str, name: str) -> list[RawCall]:
    if self.repo_path is None or (self.imports.get((file_path, name)) or "").endswith(f":{NodeKind.CLASS}"):
        return []
    origin = (file_path, name) if name in self._values_of_aliases(file_path) else self._value_origin(file_path, name)
    for module, there in self._origins(origin):
        self._note(module)
        found = self._values_of_aliases(module).get(there)
        if found is not None:
            raws, names = found
            return [*raws, *(use for inner in names for use in self.alias_uses(module, inner))]
    return []


def _values_of_aliases(self: _ClassResolver, file_path: str) -> dict[str, tuple[list[RawCall], list[str]]]:
    """Each type alias of a module -> the calls and values in it, and the names it is written with."""
    if file_path not in self._alias_values:
        tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
        found: dict[str, tuple[list[RawCall], list[str]]] = {}
        node_id = f"{file_path}:{PurePosixPath(file_path).name}:{NodeKind.FILE}"
        for name, value in type_statements(tree.root_node) if not tree.root_node.has_error else ():
            raws = _Found(self.named)
            _walk_for_calls(value, raws, node_id, file_path, None)
            names = [inner for inner, unless in _names_in_type(value) if self.is_type(file_path, unless)]
            calls = [raw.span for raw in raws if raw.span is not None]
            # what is read outside of them is a type that the value is written with
            in_calls = [raw for raw in raws if not raw.as_value or raw.at is None or any(s[:2] <= raw.at <= s[2:] for s in calls)]
            found[name] = (in_calls, names)
        defs = _unimported_file_defs(tree.root_node) if any(raws for raws, _ in found.values()) else frozenset()
        for raws, _ in found.values():
            for raw in raws:
                raw.file_defs = defs
        self._alias_values[file_path] = found
    return self._alias_values[file_path]


def _source(self: _ClassResolver, file_path: str) -> bytes:
    """``file_path``'s source, read where the build reads it: what a module declares is taken from the module
    itself, so an incremental build sees what a full build does. Unreadable -> empty."""
    try:
        return read_source(self.repo_path / file_path) if self.repo_path is not None else b""
    except OSError:  # the module's facts stay unknown, as an unresolved import's do
        logger.debug("declared facts: cannot read %s", file_path, exc_info=True)
        return b""


def _file_aliases(self: _ClassResolver, file_path: str) -> dict[str, str]:
    if file_path not in self._alias_cache:
        source = self._source(file_path)
        tree = cached_parse(Parser(PY_LANGUAGE), source) if b"Union" in source or b"|" in source else None
        self._alias_cache[file_path] = module_type_aliases(tree.root_node) if tree is not None else {}
    return self._alias_cache[file_path]


def module_hints(self: _ClassResolver, file_path: str) -> dict[str, tuple[str, str]]:
    """The receiver hints of ``file_path``'s module scope (``x: T = ...``, ``x = T()``), as its own calls use
    them."""
    self._note(file_path)
    if file_path not in self._hints_cache:
        tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
        self._hints_cache[file_path] = {} if tree.root_node.has_error else _collect_receiver_hints(tree.root_node)
    return self._hints_cache[file_path]


def imported_value(self: _ClassResolver, file_path: str, receiver: str) -> tuple[str, _Exact] | None:
    """The class of the module-level value ``receiver`` names in ``file_path`` (``x`` of ``from m import x``,
    followed through re-exports, or ``m.x``), as m's own scope types it, and whether it is of just that
    class (``x: T = ...``: a subclass may run instead). Unknown -> None."""
    for module, name in self._origins(self._value_origin(file_path, receiver)):
        hint = self.module_hints(module).get(name)
        if hint is not None:
            cls = self.from_hint(hint, module, scope=self.module_hints(module))
            return (cls, self.exact(hint, module, scope=self.module_hints(module))) if cls is not None else None
    return None


def _origins(self: _ClassResolver, origin: tuple[str, str] | None) -> Iterator[tuple[str, str]]:
    """``origin`` (a module file and a name in it), then where that module imports the name from, up to its definition."""
    seen: set[tuple[str, str]] = set()
    while origin is not None and origin not in seen:
        seen.add(origin)
        yield origin
        origin = self._name_origin(*origin) or self._origin_when_asked(*origin)


def lineage(self: _ClassResolver, class_id: str) -> list[str]:
    return self._lineage(class_id)


def statement(self: _ClassResolver, node: Node) -> SyntaxNode | None:
    """The ``def`` or ``class`` statement of a symbol."""
    return self._defs(node.file_path).get(node.start_line) if node.start_line is not None else None


def tree(self: _ClassResolver, file_path: str) -> SyntaxNode | None:
    tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
    return None if tree.root_node.has_error else tree.root_node


def _defs(self: _ClassResolver, file_path: str) -> dict[int, Any]:
    """``file_path``'s ``def`` and ``class`` statements by line, read from the module itself (the build's view)."""
    if file_path not in self._defs_cache:
        tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
        found: dict[int, Any] = {}
        stack = [] if tree.root_node.has_error else [tree.root_node]
        while stack:
            node = stack.pop()
            if node.type in ("function_definition", "class_definition"):
                found[node.start_point[0] + 1] = node
            stack.extend(c for c in node.named_children if _holds_statements(c.type))
        self._defs_cache[file_path] = found
    return self._defs_cache[file_path]


def _bases(self: _ClassResolver, class_id: str) -> tuple[tuple[tuple[str | None, ...], bool], ...]:
    """For each base ``class_id`` declares, in order: the project classes it may be, None for one outside, and whether
    that is unsure."""
    return self._memo(self._bases_cache, class_id, (), self._declared_bases, class_id)


def _declared_bases(self: _ClassResolver, class_id: str) -> tuple[tuple[tuple[str | None, ...], bool], ...]:
    self._note(class_id.rsplit(":", 2)[0])
    node = self.graph.get_node(class_id)
    out = []
    for base in ((node.metadata or {}).get("base_classes") if node is not None else None) or ():
        if "=" in base:  # metaclass=..., keyword arguments
            continue
        found, unsure = self.ways.answers(lambda base=base: self._base(node, base) if node is not None else None)
        out.append((tuple(found), unsure and any(cls is not None for cls in found)))  # whichever it is, it is outside
    return tuple(out)


def possible_bases(self: _ClassResolver, class_id: str) -> list[str]:
    """The project classes that ``class_id``'s declared bases are or may be, in order."""
    return list(dict.fromkeys(base for options, _ in self._bases(class_id) for base in options if base is not None))


def _nearest(self: _ClassResolver, class_id: str, have: Callable[[str], _T | None]) -> _T | None:
    """What ``have`` gives for ``class_id``, else for the first of its bases that has something, in the order Python searches
    them. Where a base may be one of several classes: each thing found before the first class that is certainly a base and
    has something, which is certain itself when no such place comes before it."""
    order, sure = self._search_order(class_id)
    unsure, found = False, []
    for cid in order:
        if isinstance(cid, tuple):
            unsure = True
            continue
        self._note(cid.rsplit(":", 2)[0])
        if (value := have(cid)) is not None:
            found += [value] if value not in found else []
            if cid in sure:
                break
    else:
        found.append(None)
    return self.ways.take(found, unsure)


def _search_order(self: _ClassResolver, class_id: str) -> tuple[list[str | _Slot], frozenset[str]]:
    """``class_id`` and all that its bases are or may be, in the order Python searches them, the place of each base that is
    unsure before the classes it may be; and which of them certainly stand after all that is before them."""
    return self._memo(self._order_cache, class_id, ([class_id], frozenset({class_id})), self._ordered, class_id)


def _ordered(self: _ClassResolver, class_id: str) -> tuple[list[str | _Slot], frozenset[str]]:
    orders: dict[str | _Slot, list[str | _Slot]] = {}
    certain = self._certain_bases(class_id)
    no_order: set[str | _Slot] = set()  # what stands behind a class whose bases Python would reject with some choice
    begun: set[str | _Slot] = set()
    todo: list[str | _Slot] = [class_id]
    while todo:
        cid = todo[-1]
        bases: list[str | _Slot] = []
        if isinstance(cid, str):
            for at, (options, unsure) in enumerate(self._bases(cid)):
                bases += [(cid, at)] if unsure else []
                others = [b for b in options if b not in certain] if unsure else options  # a certain base has its own place
                bases += [base for base in others if base is not None and base not in bases]
        if cid not in begun:
            begun.add(cid)
            todo += [b for b in reversed(bases) if b not in begun]
            continue
        todo.pop()
        if cid not in orders:
            order, rejected = _merged(cid, bases, [orders.get(b, []) for b in bases])  # no order yet: an inheritance cycle
            if rejected and isinstance(cid, str) and any(isinstance(base, tuple) for base in order):
                no_order.update(order[1:])
                order.insert(1, (cid, -1))
            orders[cid] = order
    return orders[class_id], certain - no_order


def _certain_bases(self: _ClassResolver, class_id: str) -> frozenset[str]:
    """``class_id`` and the classes that are its bases whatever is chosen."""
    sure = {class_id: None}
    todo_sure = [class_id]
    for cid in todo_sure:  # grows on the way
        new = [base for options, unsure in self._bases(cid) if not unsure for base in options if base is not None and base not in sure]
        sure.update(dict.fromkeys(new))
        todo_sure += dict.fromkeys(new)
    return frozenset(sure)


def _base(self: _ClassResolver, cls: Node, base: str) -> str | None:
    """The class a base written on ``cls`` names: the one its scope sees (pipeline.class_scope), as heritage reads
    it, else what its text names in the file (``mod.C``, a type alias)."""
    name = base.split("[", 1)[0].strip()
    with self._read_with(self.own_imports.seen_from(cls.id, inside=False)):
        if name.isidentifier():
            seen = self.in_scope(cls, name, runs_in_order=True)
            if seen is not None and seen.endswith(f":{NodeKind.CLASS}"):
                return seen if seen != cls.id else None
        return self.class_ref(base, cls.file_path)


def in_scope(self: _ClassResolver, user: Node, name: str, *, runs_in_order: bool) -> str | None:
    """The node a bare name means where ``user`` is defined (pipeline.class_scope)."""
    imported, binds = self.imports.get((user.file_path, name)), self.import_binds(user.file_path, name)
    found = class_in_scope(self.graph, user, name, imported, import_binds=binds, runs_in_order=runs_in_order)
    return found if found is not None or binds else self.constant(user.file_path, name)


def import_binds(self: _ClassResolver, file_path: str, name: str) -> bool:
    """Whether one of the file's imports binds ``name``, in the repository or outside it."""
    if file_path not in self._import_names:
        file_node = self.graph.get_node(f"{file_path}:{PurePosixPath(file_path).name}:File")
        self._import_names[file_path] = import_bound_names(file_node) if file_node is not None else frozenset()
    return name in self._import_names[file_path] or (file_path, name) in self.imports


def lookup_bases(self: _ClassResolver, class_id: str, method_name: str) -> str | None:
    """``super().m()``: ``m`` on the first class after ``class_id``, in the order Python searches them, that has it."""
    return self._nearest(class_id, lambda cid: self.methods.get((cid, method_name)) if cid != class_id else None)


def attr_hint(self: _ClassResolver, class_id: str, attr: str) -> tuple[list[str] | None, str]:
    """The raw ``self.<attr>`` hint on ``class_id`` or its nearest base, with the declaring file."""
    prop = self.graph.get_node(self.lookup(class_id, attr) or "")
    by_getter = _is_property(prop)  # ``self.x = value`` runs its setter, and ``self.x`` is what the getter gives

    def declared(cid: str) -> tuple[list[str], str] | None:
        node = self.graph.get_node(cid)
        hint = ((node.metadata or {}).get("attr_types") or {}).get(attr) if node is not None else None
        assigned = self._assigned(node).get(attr) if node is not None and not by_getter else None
        if node is not None and assigned is not None:  # the parser's hint does not tell of a value that it cannot read
            if hint is None or assigned[0] == "one_of" or not self._reads_module(hint, node.file_path):
                return self._as_field(assigned[0], assigned[1], node), node.file_path
        if not hint or node is None:
            return None
        in_def = "." in cid.rsplit(":", 2)[1]  # the functions around the class may define the one it names
        how, text = self._as_field(hint[0], hint[1], node)
        text = names_in_full(self.graph, text, node, inside=True) if in_def else text
        return [how, self.own_imports.placed(text, node, inside=True)], node.file_path

    found = self._nearest(class_id, declared)
    if found is not None:
        return found
    # ``self.options`` where ``options`` is a ``@property`` (or cached_property): its return type, else what its body returns
    if prop is not None and any(
        d.lstrip("@").split("(")[0].rsplit(".", 1)[-1] in ("property", "cached_property") for d in prop.decorators or ()
    ):
        ret = self._return_type(prop)
        return ["annotation", ret] if ret else ["result", prop.id], prop.file_path
    return None, class_id.rsplit(":", 2)[0]


def _reads_module(self: _ClassResolver, hint: list[str], file_path: str) -> bool:
    """Whether the parser's hint for an attribute can be read in the module: not ``self.x = a.f()`` where ``a`` is a
    name of the method."""
    root = hint[1].split(".")[0]
    known = root == "self" or (file_path, root) in self.imports or (file_path, root) in self.same_file
    return known or hint[0] not in ("call_attr", "constructor")


def _assigned(self: _ClassResolver, cls: Node) -> dict[str, tuple[str, str]]:
    """``_assigned_hints`` of a class, read from its module."""
    if cls.id not in self._assigned_cache:
        self._assigned_cache[cls.id] = {}  # while it is worked out
        written = self._defs(cls.file_path).get(cls.start_line or 0)
        if written is not None and written.type == "class_definition":
            self._assigned_cache[cls.id] = _assigned_hints(
                written, self.module_hints(cls.file_path), self.graph, cls.id, self.own_imports.names(cls.file_path)
            )
    return self._assigned_cache[cls.id]


def own_or_inherited(self: _ClassResolver, class_id: str, name: str, inherited: bool) -> list[str]:
    """The method that Python finds as ``name`` on ``class_id``: none where a class before it always binds the name to
    something else, and each one it may be where a base is not certain."""
    found: list[str] = []
    lineage = self._lineage(class_id) if inherited else [class_id]
    sure = not any(unsure for cid in lineage for _, unsure in self._bases(cid))
    for cid in lineage:
        if (method := self.methods.get((cid, name))) is not None:
            found.append(method)
        node = self.graph.get_node(cid)
        if sure and (found or (node is not None and self._binds(node, name))):
            break
    return found


def held_classes(self: _ClassResolver, class_id: str, attr: str, inherited: bool) -> list[str]:
    """The classes that the class attribute ``attr`` may hold (``box_class = Box``, ``box_class: type[Box] | None``):
    ``class_id``'s own, and with ``inherited`` each base's down to the first class that always binds ``attr``."""
    held: list[str] = []
    passed: list[Node] = []
    lineage = self._lineage(class_id) if inherited else [class_id]
    sure = not any(unsure for cid in lineage for _, unsure in self._bases(cid))
    for cid in lineage:
        node = self.graph.get_node(cid)
        if node is None:
            continue
        hint = ((node.metadata or {}).get("attr_types") or {}).get(attr)
        if hint and _holds_class(hint):
            if sure and any(self._binds(p, attr) for p in passed):
                break
            names = filter(None, map(_normalize_annotation, _union_members(hint[1])))
            seen = [self.ways.answers(lambda name=name, node=node: self._class_seen(node, name, attr)) for name in names]
            found = list(dict.fromkeys(cls for values, _ in seen for cls in values if cls is not None))
            held += found if len(found) == 1 or any(unsure for _, unsure in seen) else ()
            passed = []
        passed.append(node)
    return held


def _lineage(self: _ClassResolver, class_id: str) -> list[str]:
    """``class_id`` and its bases in the order Python searches them (C3): a class before its bases, bases as written.
    Where Python would reject the bases, the first one still waiting comes next."""
    return [cid for cid in self._search_order(class_id)[0] if isinstance(cid, str)]


def _binds(self: _ClassResolver, cls: Node, attr: str) -> bool:
    """Whether ``cls``'s own body always binds ``attr``. A binding in a branch or a loop, a declaration without a value,
    or any ``del`` of the name in the body means that it may not."""
    if cls.id not in self._bound_cache:
        self._bound_cache[cls.id] = self._always_bound(cls)
    bound, deleted = self._bound_cache[cls.id]
    return attr in bound and not any(_names(d, attr) for d in deleted)


def _always_bound(self: _ClassResolver, cls: Node) -> tuple[frozenset[str], list[Any]]:
    """The names ``cls``'s own body binds outside any branch or loop, and its ``del`` statements."""
    written = self._defs(cls.file_path).get(cls.start_line or 0)
    body = written.child_by_field_name("body") if written is not None else None
    if body is None:
        return frozenset(), []
    always = []
    for node in _scope_nodes(body, _LOCAL_BINDING_TYPES):
        holder = node.parent
        while holder is not None and holder.type in ("expression_statement", "decorated_definition", "assignment"):
            holder = holder.parent
        declared_only = node.type == "assignment" and node.child_by_field_name("right") is None
        if holder == body and node.type != "for_statement" and not declared_only:
            always.append(node)
    names, imports = _collect_local_bindings(written, always)
    return names | imports, list(_own_nodes(body, ("delete_statement",), _LOCAL_BINDING_FENCES))


def _class_seen(self: _ClassResolver, cls: Node, name: str, attr: str) -> str | None:
    """The class ``name`` means where ``cls``'s body sets ``attr``: one nested in ``cls`` further up, else what it
    means around ``cls``. ``cls`` itself is not bound there yet, so its own name is an import's, or a declaration's
    (``tree_class: type["Tree"]``). A name with its place (``read_at``) means what it does there."""
    if place_of(name)[1] is not None:
        return self.class_ref(name, cls.file_path)
    path, qualified, _ = cls.id.rsplit(":", 2)
    nested = self.graph.get_node(f"{path}:{qualified}.{name}:{NodeKind.CLASS}")
    if nested is not None and (nested.start_line or 0) < self._line_set(cls, attr, name):
        return nested.id
    seen = self._base(cls, name)
    if seen is None or seen == cls.id:
        return cls.id if name == cls.name and not self.import_binds(path, name) else None
    imported = self.imports.get((path, name))
    if imported is not None and imported.endswith(f":{NodeKind.CLASS}") and seen.rsplit(":", 2)[:2] == [path, name]:
        here = self.graph.get_node(seen)
        written = self._defs(path).get(here.start_line or 0) if here is not None else None
        if written is not None and written.start_point[1] > 0:
            return imported  # ``else: class Box`` / ``except ImportError: class Box``: only where the import is not
    return seen


def _line_set(self: _ClassResolver, cls: Node, attr: str, name: str) -> int:
    """The last line of ``cls``'s own body that sets ``attr`` to ``name``, or with no such line declares it as one;
    0 for none (a method declares ``self.attr``)."""
    body = self._defs(cls.file_path).get(cls.start_line or 0)
    found = _own_nodes(body.child_by_field_name("body"), ("assignment",), _LOCAL_BINDING_FENCES) if body is not None else ()
    lines = [
        (n.child_by_field_name("right") is not None, n.start_point[0] + 1)
        for n in found
        if (left := n.child_by_field_name("left")) is not None
        and left.text == attr.encode()
        and any(_names(part, name) for f in ("type", "right") if (part := n.child_by_field_name(f)) is not None)
    ]
    return max(lines, default=(False, 0))[1]


def attr_type(self: _ClassResolver, class_id: str, attr: str) -> str | None:
    """The class of ``self.<attr>`` on ``class_id``: its attribute table, a base's, or a typed property.

    A fact about the class, so it is cached, and worked out with a fresh depth budget: never cut short by how deep
    the chain that first asks for it is (``a.b.c.d`` must not hide ``a.b`` from a later ``a.b.m()``)."""
    return self._memo(self._attr_cache, (class_id, attr), None, self._attr_class, class_id, attr)


def _attr_class(self: _ClassResolver, class_id: str, attr: str) -> str | None:
    hint, where = self.attr_hint(class_id, attr)
    owner = next((c for c in [class_id] if c.rsplit(":", 2)[0] == where), class_id)
    if hint and hint[0] == "one_of":
        hint = self._beside_a_type(hint, where, owner)
    return self.from_hint((hint[0], hint[1]), where, ctx_class=owner, depth=1) if hint else None


def _beside_a_type(self: _ClassResolver, one_of: list[str], where: str, owner: str) -> list[str]:
    """The values assigned to an attribute, but beside a parameter with a type not what the project's own code gives and
    nobody can type (``self.cart = self.find()``): that is no other class. What a library or a builtin gives is one."""
    parts = _options((one_of[0], one_of[1]))
    if all(how != "annotation" for how, _ in parts):
        return one_of

    def is_other(part: tuple[str, str]) -> bool:
        how, text = part
        if self.ways.answers(lambda: self.from_hint(part, where, ctx_class=owner, depth=1))[0] != [None]:
            return True
        root = text.split(".")[0]
        is_called = how in ("constructor", "call_attr") and (hasattr(builtins, root) or self.outside_name(where, root) is not None)
        return is_called or how in _BUILT_IN or how == "falsy"

    return list(_one_of(part for part in parts if is_other(part)) or one_of)


def lookup(self: _ClassResolver, class_id: str, method_name: str) -> str | None:
    """Method ``method_name`` on ``class_id`` or its bases, in the order Python searches them."""
    return self._memo(self._method_cache, (class_id, method_name), None, self._lookup, class_id, method_name)


def runs_to_make(self: _ClassResolver, class_id: str, name: str) -> str | None:
    """The ``__new__``, ``__init__`` or ``__post_init__`` that Python runs when the class is called. The ``__init__`` that ``dataclass`` makes
    hides those of the bases, and it alone calls ``__post_init__`` (docs.python.org/3/library/dataclasses.html, "Post-init processing")."""
    method = self.lookup(class_id, name)
    if method is None or self._takes_calls_itself(class_id):
        return None
    if name != "__new__" and bool(self._nearest(class_id, self._has_init_of_dataclass)) is not (name == "__post_init__"):
        return None
    return method


def _has_init_of_dataclass(self: _ClassResolver, class_id: str) -> bool | None:
    """Whether ``dataclass`` makes the ``__init__`` of the class itself, or its body has one; None for a class with neither."""
    if self._there(self.methods.get((class_id, "__init__"))) is not None:
        return False
    options = self.dataclass_options(class_id)
    return True if options is not None and options.get("init") is not False else None


def dataclass_options(self: _ClassResolver, class_id: str) -> dict[str | None, object] | None:
    """What ``@dataclass(init=False)`` over a class sets, ``dataclass`` by the imports of its file; None for a class without it."""
    node = self.graph.get_node(class_id)
    if node is None:
        return None
    for written in node.decorators or ():
        try:
            decorator = parse_python(written.removeprefix("@").strip(), mode="eval").body
        except SyntaxError:  # of another language, or a file that Python does not read either
            continue
        called = decorator if isinstance(decorator, ast.Call) else None
        if ("dataclasses", "dataclass") in self.imported_as(node.file_path, ast.unparse(called.func if called is not None else decorator)):
            given = called.keywords if called is not None else ()
            return {option.arg: option.value.value for option in given if isinstance(option.value, ast.Constant)}
    return None


def _takes_calls_itself(self: _ClassResolver, class_id: str) -> bool:
    """Whether the type of a library's class above has a ``__call__`` of its own: ``Color(1)`` of an ``Enum`` finds a member and makes none."""
    for node in filter(None, map(self.graph.get_node, self._lineage(class_id))):
        for base in (node.metadata or {}).get("base_classes") or ():
            library = _library_type(self.outside_name(node.file_path, base.split("[", 1)[0].strip()) or "")
            if library is not None and type(library).__call__ is not type.__call__:
                return True
    return False


def _lookup(self: _ClassResolver, class_id: str, method_name: str) -> str | None:
    if method_name.startswith(_FIELD):
        return self._nearest(class_id, lambda cid: self.fields.get((cid, method_name[len(_FIELD) :])))
    found = self._nearest(class_id, lambda cid: self.methods.get((cid, method_name)))
    if found is not None and _is_typing_only(self.graph, found):
        # ``if TYPE_CHECKING: class _Skip(Mark)``: no object is ever a _Skip, what runs is the method of Mark
        found = self._nearest(class_id, lambda cid: self._there(self.methods.get((cid, method_name)))) or found
    if found is None or not _is_property(self.graph.get_node(found)):
        return found
    for cid in self._lineage(class_id):  # ``message = None`` in a class before it: the attribute is a plain value there
        if self.methods.get((cid, method_name)) == found:
            break
        if (node := self.graph.get_node(cid)) is not None and self._binds(node, method_name):
            return None
    return found


def _there(self: _ClassResolver, method: str | None) -> str | None:
    """``method``, unless only a type checker sees it."""
    return None if method is None or _is_typing_only(self.graph, method) else method
