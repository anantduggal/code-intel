"""Call tracing: resolver values."""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from tree_sitter import Node as SyntaxNode
from tree_sitter import Parser

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline._call_tracing.bindings import _LAYER, _as_chain, _written
from pipeline._call_tracing.callee_syntax import _module_aliases, _receiver_expr_hint
from pipeline._call_tracing.imports import _library_may_give
from pipeline._call_tracing.indices import _module_member, _unless_its_own, import_edges
from pipeline._call_tracing.model import _NO_NODE, _USED, PY_LANGUAGE, _is_property, _Named
from pipeline._call_tracing.scope_syntax import (
    _REGISTRY_KEYS,
    _UNTYPED,
    _by_their_words,
    _chain_parts,
    _named_at,
    _options,
    _pack,
    _parts,
    _scope_nodes,
    _taken,
    _unpack,
)
from pipeline._call_tracing.type_text import (
    _CALL_METHOD,
    _normalize_annotation,
    _normalized_union,
    _taken_from,
    _union_members,
    _unwrap_optional,
)
from pipeline._call_tracing.walk import _as_called, _existing, _file_id
from pipeline.import_resolver import loaders, waits_for
from pipeline.module_scope import Binders, ModuleScope, read_module_scope
from pipeline.parse_cache import cached_parse
from pipeline.py_declared_types import holds_class as _is_type_of
from pipeline.py_declared_types import is_out_of_a_table, name_text, place_of
from pipeline.py_field_links import use_of
from pipeline.py_imports import ImportChoice, PyImport, records
from pipeline.source import python_literal, python_tree

if TYPE_CHECKING:
    from pipeline._call_tracing.callee_syntax import _Alias
    from pipeline._call_tracing.model import _Called, _Exact
    from pipeline._call_tracing.resolver import _ClassResolver


def called_module_value(self: _ClassResolver, file_path: str, receiver: str, depth: int = 0, *, by_type: bool = False) -> _Called | None:
    """``called_value`` of the module-level value ``receiver`` names in ``file_path``, found as ``imported_value`` does."""
    for module, name in self._origins(self._value_origin(file_path, receiver)) if depth <= 4 else ():
        hint = self.module_hints(module).get(name)
        if hint is not None:
            return self.called_value(hint, module, None, self.module_hints(module), depth, by_type=by_type)
    return None


def called_value(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None = None,
    scope: dict[str, tuple[str, str]] | None = None,
    depth: int = 0,
    *,
    by_type: bool = False,
) -> _Called | None:
    """What calling a value of this hint runs: the method for ``add = cart.add``, the def or the class that ``make()`` gives back, T for
    a value declared ``type[T]``, else ``__call__`` of the object's class. Of a lambda, ``_NO_NODE`` and the class of what it gives.
    ``by_type``: what its class or the type that is written for it says, whichever def it is."""
    if hint[0] == "classref" or depth > 4:
        return None  # ``_Cart = Cart``: a name for the class, resolved as such
    return self._step(self._called_by_type if by_type else self._called_there, None, hint, file_path, ctx_class, scope, depth)


def _called_there(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _Called | None:
    hint = how, text
    if (bound := self._bound_method(hint, file_path, ctx_class, scope, depth)) is not None:
        return bound
    given = self._def_itself(hint, file_path, ctx_class, scope, depth)
    return given if given is not None else self.called_value(hint, file_path, ctx_class, scope, depth, by_type=True)


def _called_by_type(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _Called | None:
    hint = how, text
    if any(self._is_a_class(part, file_path) for part in _parts(hint)):
        return None  # ``kind = Cart if x else Box``: its ``__call__`` is what an object of it has
    ann, where = self._declared_text(hint, file_path, ctx_class, scope, depth)
    parts = _union_members(_normalized_union(ann)) if ann is not None else []
    if any(_is_type_of(part) for part in parts):
        return self._called_part(parts, where)
    cls = self.from_hint(hint, file_path, ctx_class, scope, depth)
    method = self.lookup(cls, "__call__") if cls is not None else None
    return (method, cls, self.exact(hint, file_path, ctx_class, scope, depth)) if method is not None else None


def _is_a_class(self: _ClassResolver, hint: tuple[str, str], file_path: str) -> bool:
    """Whether a value is a class itself. Any other name that is only handed on, ``answer = default``, has the same hint."""
    return hint[0] == "local_class" or (hint[0] == "classref" and self.class_ref(hint[1], file_path) is not None)


def _def_itself(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _Called | None:
    """The def, the class or the lambda that a value is, and no object: ``inner`` in the def that makes it, ``outer()`` where that gives
    ``inner`` back, a parameter that a fixture gives one to. None for any other value."""
    found = self._step(self._defs_there, (None,), hint, file_path, ctx_class, scope, depth) if depth <= 4 else (None,)
    return self._one_called(found, (*hint, file_path, ctx_class, id(scope)))


def _one_called(self: _ClassResolver, found: tuple[_Called | None, ...], asked: object) -> _Called | None:
    """One of all that a value may be. Asked behind what is kept: there, all would be worked out again for each of them."""
    return self.ways.same(asked, found, None in found and len(found) > 1)


def _defs_there(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[_Called | None, ...]:
    """All that ``_def_itself`` may give."""
    if how != "one_of":
        return (self._def_there(how, text, file_path, ctx_class, scope, depth),)
    again = functools.partial(self._def_itself, depth=depth + 1)
    parts = self._values((how, text), file_path, ctx_class, scope, depth)
    if not any(self.ways.answers(lambda part=part: again(part, file_path, ctx_class, scope))[0] != [None] for part in parts):
        return (None,)
    return self._any_called(
        lambda part=part: again(part, file_path, ctx_class, scope) or self.called_value(part, file_path, ctx_class, scope, depth + 1)
        for part in parts
    )


def _def_there(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _Called | None:
    again = functools.partial(self._def_itself, depth=depth + 1)
    if how in ("local_def", "local_class"):
        return text, None, None
    if how == "item_of":
        key, base = _chain_parts(how, text)
        name = base[1] if base[0] == "classref" else _written(base)
        if name is None or (base[0] != "classref" and name.partition(".")[0] in (scope or {})):
            return None
        return self._imported_registry_call(file_path, name, key)
    if how == "classref":
        if is_out_of_a_table(text):
            return None
        return _as_called(self._callee("call_attr" if "." in text else "constructor", text, file_path, ctx_class, None, depth))
    if how == "lambda":
        made = self.from_hint(_unpack(text), file_path, ctx_class, scope, depth + 1)
        return (_NO_NODE, made, self.exact(_unpack(text), file_path, ctx_class, scope, depth + 1)) if made is not None else None
    if how == "name":
        found = (scope or {}).get(text) if text not in ("self", "cls") else None
        return again(found, file_path, ctx_class, scope) if found is not None else None
    if how == "given":
        return again(_options((how, text))[0], file_path, ctx_class, scope)
    if how == "decorated":  # the def itself, where no decorator says that it makes an object of it
        itself = _unpack(text.split(_LAYER)[-1])
        is_one = itself[0] == "local_def" and self.from_hint((how, text), file_path, ctx_class, scope, depth) is None
        return again(itself, file_path, ctx_class, scope) if is_one else None
    if how == "attr_of":
        step, base = _chain_parts(how, text)
        owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
        if owner is None:
            return None
        if (asked := self._method(owner, step, base, file_path)) is not None:
            return self._given_def(asked, owner) if _is_property(asked) else None
        raw, where = self.attr_hint(owner, step)
        return again((raw[0], raw[1]), where, owner, None) if raw is not None else None
    if how == "fixture":
        fixture = self._fixture((how, text))
        return self._given_def(fixture, self._class_around(fixture)) if fixture is not None else None
    if how == "await_of":
        fn, owner = self._awaited_def(_unpack(text), file_path, ctx_class, scope, depth)
    else:
        fn, owner = self._called_def((how, text), file_path, ctx_class, scope, depth)
        fn = None if fn is not None and fn.is_async else fn  # that gives a coroutine
    return self._given_def(fn, owner) if fn is not None else None


def _imported_registry_call(self: _ClassResolver, file_path: str, name: str, key: str) -> _Called | None:
    """A literal key selects its entry; a runtime key can choose any value in the imported dict."""
    for module, member in self._origins(self._value_origin(file_path, name)):
        held = self.module_hints(module).get(member)
        if held is None:
            continue
        if held[0] != "holding" or not held[1].startswith("dict["):
            return None
        if key:
            return self._registry_literal(module, member, key)
        items = _taken(("item_of", f"|{_pack(held)}"))
        if items is None:
            return None
        found: list[_Called | None] = [None]  # the key and the effective runtime mapping are unknown
        for how, label in _parts(items):
            if how != "classref" or not is_out_of_a_table(label):
                continue
            text, _ = place_of(label)
            target = _as_called(self._callee("call_attr" if "." in text else "constructor", text, module, None, None, 0))
            if target is not None:
                found.append(target)
        return self._one_called(tuple(dict.fromkeys(found)), (file_path, name))
    return None


def _registry_literal(self: _ClassResolver, module: str, member: str, key: str) -> _Called | None:
    from pipeline.frameworks.pyast import module_assignments  # pyast uses this module's syntax walker.

    root = self.tree(module)
    if root is None:
        return None
    try:
        chosen = python_literal(bytes.fromhex(key).decode())
    except (SyntaxError, ValueError, TypeError):
        return None
    tables = [value for name, value, _ in module_assignments(root) if name == member]
    if not tables or tables[-1].type != "dictionary":
        return None
    table = tables[-1]
    for mention in reversed(list(_named_at(root, member))):
        if mention.start_byte <= table.end_byte:
            break
        access = mention.parent
        if access is None:
            continue
        if access.type == "augmented_assignment" and use_of(mention).writes:
            return None
        if access.type == "attribute" and access.child_by_field_name("object") == mention:
            if name_text(access.child_by_field_name("attribute")) in {"clear", "pop", "popitem", "update", "setdefault"}:
                return None
        if access.type != "subscript" or access.child_by_field_name("value") != mention or not use_of(access).writes:
            continue
        index = access.child_by_field_name("subscript")
        try:
            changed = python_literal(name_text(index))
        except (SyntaxError, ValueError, TypeError):
            return None
        if changed != chosen:
            continue
        assignment = access.parent
        if assignment is None or assignment.type != "assignment" or assignment.parent is None or assignment.parent.parent != root:
            return None
        return self._registry_entry_call(module, member, key, assignment.child_by_field_name("right"))
    for pair in reversed(table.named_children):
        if pair.type == "comment":
            continue
        written = pair.child_by_field_name("key")
        if written is None or written.type not in _REGISTRY_KEYS:
            return None  # an unpacked or computed key could replace the entry
        try:
            entry = python_literal(name_text(written))
        except (SyntaxError, ValueError, TypeError):
            return None
        if entry != chosen:
            continue
        return self._registry_entry_call(module, member, key, pair.child_by_field_name("value"))
    return None


def _registry_entry_call(self: _ClassResolver, module: str, member: str, key: str, value: SyntaxNode | None) -> _Called | None:
    label = _written(_receiver_expr_hint(value) or _UNTYPED)
    if label is None:
        return None
    how = "call_attr" if "." in label else "constructor"
    target = _as_called(self._callee(how, label, module, None, None, 0))
    return self._one_called((None, target), (module, member, key)) if target is not None else None


def _given_def(self: _ClassResolver, fn: Node, owner: str | None) -> _Called | None:
    """The def, the class or the lambda that ``fn(...)`` gives back, whatever type is written for it."""
    return self._one_called(self._memo(self._given_defs, (fn.id, owner), (None,), self._gives_a_def, fn, owner), (fn.id, owner))


def _gives_a_def(self: _ClassResolver, fn: Node, owner: str | None) -> tuple[_Called | None, ...]:
    self._note(fn.file_path)
    hints, scope = self._returned_hints(fn)
    around = owner or self._class_over(fn)
    with self._read_from(fn.file_path, fn.start_line or 0):
        return self._any_called(
            lambda hint=hint: self._def_itself(hint, fn.file_path, around, scope, 1) if hint is not None else None for hint in hints
        )


def _any_called(self: _ClassResolver, parts: Iterable[Callable[[], _Called | None]]) -> tuple[_Called | None, ...]:
    """All that the call of a value may run that is one of several: each may be it (``_links``), and what they all give is certain."""
    answers = [self.ways.answers(part) for part in parts]
    found = tuple(dict.fromkeys(each for values, _ in answers for each in values))
    if not any(found):
        return (None,)
    self.ways.unsure = self.ways.unsure or any(unsure for _, unsure in answers)
    return found


def _held_by_name(self: _ClassResolver, name: str, file_path: str, scope: dict[str, tuple[str, str]] | None) -> tuple[str, str] | None:
    """What a name of the scope holds. None for another name of a class, and for a def or a class of the module that something else binds,
    too (its decorators, ``if not ssl: Connection = Dummy``): these are looked up as names of the module."""
    held = (scope or {}).get(name)
    if held is None or held == ("classref", name):
        return None
    of_module = self.module_hints(file_path).get(name) == held
    return None if of_module and (held[0] == "classref" or (file_path, name) in self.same_file) else held


def _held_by_attribute(self: _ClassResolver, owner: str, name: str, depth: int) -> tuple[str | None, Node | None, str | None]:
    """What the call of an attribute runs that is no method: ``self.make = outer()``, then ``self.make()``."""
    raw, where = self.attr_hint(owner, name)
    return self._callee_of((raw[0], raw[1]), where, owner, None, depth) if raw is not None else (None, None, owner)


def _callee_on(
    self: _ClassResolver,
    owner: str,
    step: str,
    base: tuple[str, str],
    file_path: str,
    depth: int,
) -> tuple[str | None, Node | None, str | None]:
    """What ``x.step()`` runs, ``x`` being an object of ``owner`` with the hint ``base``."""
    method = self._method(owner, step, base, file_path)
    return (None, method, owner) if method is not None else self._held_by_attribute(owner, step, depth)


def _callee_of(
    self: _ClassResolver,
    value: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, Node | None, str | None]:
    """``_callee`` for the call of a value: ``make()()``, ``f()`` of a parameter or a variable. What comes out of it says the ``__call__`` of
    the type that is written for the value, before the def that it is."""
    steps = depth + 1 if value[0] != "fixture" else 0  # that is worked out by itself, however long the chain is that asks
    typed = self.called_value(value, file_path, ctx_class, scope, steps, by_type=True)
    is_method = typed is not None and typed[0].endswith(_CALL_METHOD)
    return self._as_callee(typed if is_method else self.called_value(value, file_path, ctx_class, scope, steps))


def _as_callee(self: _ClassResolver, found: _Called | None) -> tuple[str | None, Node | None, str | None]:
    """What ``called_value`` finds as ``_callee`` says it."""
    if found is None:
        return None, None, None
    target, owner, _ = found
    if target == _NO_NODE or target.endswith(f":{NodeKind.CLASS}"):
        return target or owner, None, None
    return None, self.graph.get_node(target), owner


def _called_part(self: _ClassResolver, parts: list[str], file_path: str) -> _Called | None:
    """``called_value`` of ``type[T] | C``: T, or ``__call__`` of C where it has one; each as possible when there are several."""
    found: list[_Called | None] = []
    for part in parts:
        cls = self.class_ref(part, file_path)
        if _is_type_of(part):
            found.append((cls, None, None) if cls is not None else None)  # None: a class from outside
        elif cls is not None and (method := self.lookup(cls, "__call__")) is not None:
            found.append((method, cls, None))
    return self.ways.take(found, unsure=len(found) > 1) if any(found) else None


def _bound_method(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _Called | None:
    """The method that ``a.b`` is, no property."""
    how, text = _as_chain(hint, scope)
    if how != "attr_of":
        return None
    step, base = _chain_parts(how, text)
    owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
    method = self.lookup(owner, step) if owner is not None else None
    if method is None or _is_property(self.graph.get_node(method)):
        return None
    return method, owner, self.exact(base, file_path, ctx_class, scope, depth)


def called_attribute(self: _ClassResolver, class_id: str, name: str, on: _Exact, own: bool, *, by_type: bool = False) -> _Called | None:
    """``called_value`` of the attribute ``name`` of a ``class_id`` object, of which ``on`` says ``exact``, or the class ``name``
    nested in it. ``own``: of the method's own object, where override dispatch links each class that the attribute may hold."""
    for cid in self._lineage(class_id):
        path, qualified, _ = cid.rsplit(":", 2)
        self._note(path)
        nested = _existing(self.graph, f"{path}:{qualified}.{name}:{NodeKind.CLASS}")
        if nested is not None:
            return nested, None, None
    raw, where = self.attr_hint(class_id, name)
    if raw is None or (own and raw[0] == "annotation" and _is_type_of(_normalized_union(raw[1]))):
        return None
    if (found := self.called_value((raw[0], raw[1]), where, class_id, by_type=by_type)) is None:
        return None
    target, cls, exact = found
    return target, cls, _unless_its_own(exact, on, class_id, name)


def _name_origin(self: _ClassResolver, file_path: str, name: str) -> tuple[str, str] | None:
    """(module file, name there) of ``name`` bound in ``file_path`` by ``from m import name``. An import of a name
    with a node of its own (a constant) points at that node rather than at m's file, and one that m has from a library at that."""
    target = self.imports.get((file_path, name))
    if target is None or target.endswith((f":{NodeKind.FILE}", f":{NodeKind.EXTERNAL_MODULE}")):
        return self._imported_from(file_path, name)
    module, qualified, _ = target.rsplit(":", 2)
    return (module, qualified) if "." not in qualified else None


def _value_origin(self: _ClassResolver, file_path: str, receiver: str) -> tuple[str, str] | None:
    """(module file, name there) of ``x`` imported by ``from m import x``, or of ``m.x`` for an imported module
    m (``shop.deps`` of an ``import shop.deps`` too)."""
    head, _, attr = receiver.rpartition(".")
    if not head:
        return self._name_origin(file_path, attr) if attr.isidentifier() else None
    module_id = self.imports.get((file_path, head)) or self.module_of(head, file_path)
    if module_id is None or not module_id.endswith(f":{NodeKind.FILE}"):
        return None
    return module_id.rsplit(":", 2)[0], attr


def _imported_from(self: _ClassResolver, file_path: str, name: str) -> tuple[str, str] | None:
    """(module file, name there) of ``from m import x`` binding ``name`` in ``file_path``, else None."""
    chosen = self.imports.choice((file_path, name))
    for imp, original in self._naming_it(file_path, name):
        if chosen is None and imp.get("deferred"):
            continue  # another function's own
        if (chosen is None or chosen["module"] == _taken_from(imp)) and (module := self._import_target(file_path, imp)) is not None:
            return module, original
    source = self._star_source(file_path, name)
    return (source, name) if source is not None else None


def _naming_it(self: _ClassResolver, file_path: str, name: str) -> Sequence[tuple[PyImport, str]]:
    """The imports of a file that call something ``name``, in source order, each with its name in the module, as
    ``imported_name`` says it. Sorted by name once a file: a file has a hundred imports, and thousands of names are asked for."""
    if file_path not in self._naming:
        naming = self._naming[file_path] = {}
        for imp in records(self.graph.get_node(_file_id(file_path))):
            own: dict[str, str] = {}
            for there, alias in imp.get("names") or ():
                if there is not None:
                    own.setdefault(alias or there, there)
            for here, there in own.items():
                naming.setdefault(here, []).append((imp, there))
    return self._naming[file_path].get(name, ())


def _origin_when_asked(self: _ClassResolver, module_file: str, name: str) -> tuple[str, str] | None:
    """(module file, name there) of a value that the module gives for a name that it lacks (``_given_when_asked``)."""
    modules = {choice["module"] for choice in self._asked_for(module_file, name)}
    given = [
        (module, original)
        for imp, original in self._naming_it(module_file, name)
        if imp.get("deferred") and _taken_from(imp) in modules and (module := self._import_target(module_file, imp)) is not None
    ]
    return self.ways.take([*dict.fromkeys(given), None], unsure=True) if given else None


def _import_target(self: _ClassResolver, file_path: str, imp: Mapping[str, Any]) -> str | None:
    """The repository file that an import of ``file_path`` takes its names from (its module File edge)."""
    module_path, dots = imp.get("module_path"), imp.get("dot_count") or 0
    if not module_path and dots:  # ``from . import app``: the package itself, whose link has its name
        folders = PurePosixPath(file_path).parents
        package = f"{folders[dots - 1] / '__init__.py'}" if dots <= len(folders) else ""
        return package if self.graph.get_node(f"{package}:__init__.py:{NodeKind.FILE}") is not None else None
    if self._imports_by_file is None:
        self._imports_by_file = {}
        for edge in import_edges(self.graph):
            self._imports_by_file.setdefault(edge.source_id.rsplit(":", 2)[0], []).append(edge)
    for edge in self._imports_by_file.get(file_path, ()):
        if (edge.metadata or {}).get("import_path") == module_path and edge.target_id.endswith(f":{NodeKind.FILE}"):
            return edge.target_id.rsplit(":", 2)[0]
    return None


def class_object(self: _ClassResolver, receiver: str, file_path: str) -> str | None:
    """The class ``receiver`` names when it is the class object itself (``Cart.empty()``, ``cart.Cart.empty()``):
    one defined in ``file_path`` or imported there. A subscript or call receiver is no class object."""
    return self._named_class(receiver, file_path) if all(p.isidentifier() for p in receiver.split(".")) else None


def is_class_object(
    self: _ClassResolver, hint: tuple[str, str], file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None
) -> bool:
    """Whether a value is a class, no object of it: ``k = Cart``, or one whose type is ``type[Cart]``."""
    found = (scope or {}).get(hint[1], hint) if hint[0] == "name" else hint
    if found[0] in ("classref", "local_class"):
        return True
    texts, _ = self.ways.answers(lambda: self._declared_text(found, file_path, ctx_class, scope, 0)[0])
    members = [m for text in texts for m in (_union_members(_unwrap_optional(text)) if text else [""]) if m != "None"]
    return bool(members) and all(map(_is_type_of, members))


def _named_class(self: _ClassResolver, ann: str, file_path: str, local: Mapping[str, str] | None = None) -> str | None:
    """The class one (non-union) type text names: ``C``, ``mod.C``, ``Optional[C]``, ``C[X]``."""
    name = _normalize_annotation(ann)
    if name is None:
        return None
    if local is not None:
        head, dot, tail = name.partition(".")
        if (owner := local.get(head)) is not None:
            return _existing(self.graph, f"{owner.rsplit(':', 1)[0]}.{tail}:{NodeKind.CLASS}") if dot else owner
    if "." in name:
        own = f"{file_path}:{name}:{NodeKind.CLASS}"  # ``Cart.Item``, a class nested in one of the file's
        if (file_path, name.split(".", 1)[0]) not in self.imports and self.graph.get_node(own) is not None:
            return own
        member = self.behind(self._dotted(name, file_path))
        return member if member is not None and member.endswith(f":{NodeKind.CLASS}") else None
    target = self.behind(self._bound_in(file_path, name) or self.star_member(file_path, name))
    return target if target is not None and target.endswith(f":{NodeKind.CLASS}") else None


def _bound_in(self: _ClassResolver, file_path: str, name: str) -> str | None:
    """What an import, a def, a class or an assignment of the module binds as ``name``."""
    return self.imports.get((file_path, name)) or self.same_file.get((file_path, name)) or self.constant(file_path, name)


def _called_by_name(base: tuple[str, str], step: str, scope: dict[str, tuple[str, str]] | None) -> str | None:
    """``shop.views.View`` of ``shop.views.View()``; None when it starts at a value of the scope, or not at a name."""
    written = _written(base)
    return f"{written}.{step}" if written is not None and written.partition(".")[0] not in (scope or {}) else None


def _dotted(self: _ClassResolver, name: str, file_path: str) -> str | None:
    """What ``shop.views.View`` names: from the longest part that an import of the file binds (``import shop.views``, ``from shop
    import views``) on, step by step, a module's member, a module it imports or that lies in its folder, or a class nested in a class. The
    last of them can be another name for something (``behind``)."""
    parts = name.split(".")
    at = next((n for n in range(len(parts) - 1, 0, -1) if (file_path, ".".join(parts[:n])) in self.imports), 0)
    found = self.imports.get((file_path, ".".join(parts[:at]))) if at else self.constant(file_path, parts[0])
    for part in parts[at or 1 :]:
        found = self.behind(found)  # ``impl = slow``, ``impl.View``
        if found is None:
            return None
        path, qualified, kind = found.rsplit(":", 2)
        if kind == NodeKind.FILE:
            imported = self.imports.get((path, part)) or ""
            found = self.module_member(found, part) or (imported if imported.endswith(f":{NodeKind.FILE}") else self._submodule(path, part))
        else:
            found = _existing(self.graph, f"{path}:{qualified}.{part}:{NodeKind.CLASS}") if kind == NodeKind.CLASS else None
    return found


def module_of(self: _ClassResolver, name: str, file_path: str) -> str | None:
    """The module that ``shop.auth`` is where the file imports ``shop`` alone; None when it is something else."""
    found = self.behind(self._dotted(name, file_path)) if "." in name else None
    return found if found is not None and found.endswith(f":{NodeKind.FILE}") else None


def _submodule(self: _ClassResolver, package: str, name: str) -> str | None:
    """The module ``name`` in the folder of ``package``, an ``__init__.py`` that does not bind the name itself: Python puts it there when
    any file loads it (``from .auth import Token`` in the package, too). Where none does, ``shop.auth`` is an error."""
    folder, _, file = package.rpartition("/")
    scope = read_module_scope(self.repo_path / package) if file == "__init__.py" and self.repo_path is not None else None
    if scope is None or name in scope.names or name in scope.imports or self._star_source(package, name) is not None:
        return None
    found = None
    for path in (f"{folder}/{name}.py", f"{folder}/{name}/__init__.py"):  # with both, Python takes the folder
        self._note(path)  # it can come later
        found = _existing(self.graph, f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}") or found
    if found is None:
        return None
    module = found.rsplit(":", 2)[0]
    loader = self._loaders.get(module)
    self._note(loader or waits_for(module))
    return found if loader is not None else None


@functools.cached_property
def _loaders(self: _ClassResolver) -> dict[str, str]:
    return loaders(self.graph)


def module_member(self: _ClassResolver, module_id: str | None, name: str) -> str | None:
    """``m.<name>`` for the module ``module_id`` (``_module_member``), its file noted: a re-export there decides."""
    if module_id is None:
        return None
    module_file = module_id.rsplit(":", 2)[0]
    self._note(module_file)
    found = _module_member(module_id, name, self.same_file, self.imports) or self.star_member(module_file, name)
    if found is None and module_id.endswith(f":{NodeKind.FILE}"):
        found = self.constant(module_file, name) or self._given_when_asked(module_file, name)
    return found


def _given_when_asked(self: _ClassResolver, module_file: str, name: str) -> str | None:
    """What the module gives for a name that it lacks. Possible, never certain: the name that it is asked for decides there."""
    given = list(dict.fromkeys(choice["target"] for choice in self._asked_for(module_file, name) if choice["target"] is not None))
    return self.ways.take([*given, None], unsure=True) if given else None


def _method__asked_for(self: _ClassResolver, module_file: str, name: str) -> list[ImportChoice]:
    """What the module's own ``__getattr__`` (PEP 562), or a function of the file that this one calls, imports under the name."""
    asked = self.graph.get_node(f"{module_file}:__getattr__:{NodeKind.FUNCTION}")
    body = self._defs(module_file).get(asked.start_line or 0) if asked is not None else None
    called = [n.child_by_field_name("function") for n in _scope_nodes(body, ("call",))] if body is not None else []
    names = ["__getattr__", *sorted({name_text(f) for f in called if f is not None and f.type == "identifier"})] if body is not None else []
    seen = [self.own_imports.seen_from(f"{module_file}:{each}:{NodeKind.FUNCTION}").names.get(name, ()) for each in names]
    return [choice for choices in seen for choice in choices]


def at_path(self: _ClassResolver, path: str) -> str | None:
    """The definition at a path, found as ``pkgutil.resolve_name`` finds it: the modules as far as there are any, or exactly
    the one before a colon, then attributes. Every place where a module of the path may stand is a file read: one that
    appears there decides."""
    before, colon, _ = path.partition(":")
    parts = path.replace(":", ".").split(".")
    module = None
    for n in [before.count(".") + 1] if colon else range(1, len(parts)):
        places = self._module_files.places(".".join(parts[:n]))
        for place in places:
            self._note(place)
        found = next((place for place in places if self.graph.get_node(_file_id(place)) is not None), None)
        if found is not None:
            module = (found, n)
    if module is None:
        return None
    file_path, n = module
    target = self.module_member(_file_id(file_path), parts[n])
    for name in parts[n + 1 :]:
        if target is None or not target.endswith(f":{NodeKind.CLASS}"):
            return None
        target = self.lookup(target, name)
    return target


def star_member(self: _ClassResolver, file_path: str, name: str) -> str | None:
    """The def, class or constant a star import binds as ``name`` in ``file_path``."""
    source = self._star_source(file_path, name)
    if source is None:
        return None
    return self.same_file.get((source, name)) or self.imports.get((source, name)) or self.constant(source, name)


def constant(self: _ClassResolver, file_path: str, name: str) -> str | None:
    """The constant ``name`` of a module, unless a star import after it takes the name over."""
    found = _existing(self.graph, f"{file_path}:{name}:{NodeKind.CONSTANT}")
    return found if found is not None and self._star_source(file_path, name) in (None, file_path) else None


@functools.cached_property
def named(self: _ClassResolver) -> _Named:
    """What anything of the repository is called, where it stands and where it is imported."""
    alone = {n.name.rpartition(".")[2] for n in self.graph.iter_nodes() if n.kind in _USED and n.kind != NodeKind.METHOD}
    alone |= {name for _, name in self.imports} | self.own_imports.every_name() | self.names_of_variables
    members = {n.name for n in self.graph.iter_nodes() if n.kind in (NodeKind.METHOD, NodeKind.FIELD)}
    return _Named(frozenset(name.encode() for name in alone), frozenset(name.encode() for name in alone | members))


def is_bound_again(self: _ClassResolver, constant: str) -> bool:
    """An import binds the name, too: which of the two runs no type can say."""
    path, name, _ = constant.rsplit(":", 2)
    return self.imports.is_bound_again((path, name))


def behind(self: _ClassResolver, target: str | None) -> str | None:
    """What a constant is another name for (``Old = Order``, ``insert = models.add``), through further ones: a class, a function, a
    method or a module; ``target`` itself when it is no constant. None: it holds something else."""
    if target is None or not target.endswith(f":{NodeKind.CONSTANT}"):
        return target
    return self._memo(self._behind_cache, target, None, self._behind, target)


def _behind(self: _ClassResolver, constant: str) -> str | None:
    path, name, _ = constant.rsplit(":", 2)
    self._note(path)
    alias = self._aliases_of(path).get(name)
    values, sure = alias.held_later() if alias is not None else ([], True)
    found = []
    for value, *_ in _by_their_words(values):
        how = "constructor" if value.type == "identifier" else "call_attr"
        cls, fn, _ = self._callee(how, name_text(value), path, None, self.module_hints(path), 0)  # ``save = store.save``, too
        found.append(cls if cls is not None else fn.id if fn is not None else self.module_bound(path, name_text(value)))
    if self.is_bound_again(constant):
        sure = False
        found.insert(0, self.behind(self.imports.imported((path, name))))
    return self.ways.take(found, unsure=not sure) if found else None


def module_bound(self: _ClassResolver, file_path: str, name: str) -> str | None:
    """The module that a name of the file is: one that it imports, or one behind another name (``impl = slow``)."""
    found = self.behind(self.imports.get((file_path, name)) or self.constant(file_path, name))
    return found if found is not None and found.endswith(f":{NodeKind.FILE}") else self.module_of(name, file_path)


def _aliases_of(self: _ClassResolver, file_path: str) -> dict[str, _Alias]:
    if file_path not in self._module_names:
        tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
        self._module_names[file_path] = {} if tree.root_node.has_error else _module_aliases(tree.root_node)
    return self._module_names[file_path]


def _star_source(self: _ClassResolver, file_path: str, name: str) -> str | None:
    """The module whose own statement binds the ``name`` that a star import brings into ``file_path``. The last
    star import that has it wins; for a name the file binds itself, only those after that."""
    if file_path not in self._module_files.with_stars:
        return None
    return self._memo(self._star_cache, (file_path, name), None, self._find_star_source, file_path, name)


def ways_to(self: _ClassResolver, file_path: str, name: str) -> list[tuple[str, str] | None]:
    """What may have bound the name of a variable last: None for the file's own statement, else the file and the name there that an import
    takes; both empty for one that leads to no file of the graph (``from ._version import version``, which a build writes)."""
    own: list[tuple[str, str] | None] = [None]
    if file_path not in self._module_files.with_stars and not self.import_binds(file_path, name):
        return own
    return self._memo(self._ways_cache, (file_path, name), own, self._find_ways_to, file_path, name)


def _find_ways_to(self: _ClassResolver, file_path: str, name: str) -> list[tuple[str, str] | None]:
    if file_path not in self._binders:
        try:
            self._binders[file_path] = Binders(python_tree(self._source(file_path)))
        except (SyntaxError, ValueError):
            self._binders[file_path] = None
    binders = self._binders[file_path]
    if binders is None:
        return [None]
    found: list[tuple[str, str] | None] = []
    for source, runs in binders.ways_to(name):
        way = None
        if source is not None:
            dots, module, there = source
            at = self._module_files.find(file_path, dots, module)
            if there == "*" and at is not None:
                if (at := self._from_stars(file_path, [(dots, module)], name)) is None:
                    continue  # it lacks the name
                there = name
            elif at is None:
                if there == "*" and not dots and not _library_may_give(module, name):
                    continue
                runs = runs and there != "*"
            way = (at, there) if at is not None else ("", "")
        found += [way] if way not in found else []
        if runs:
            break
    return found or [None]


def _find_star_source(self: _ClassResolver, file_path: str, name: str) -> str | None:
    scope = self._scope(file_path)
    if scope is None:
        return None
    stars = scope.after.get(name, ()) if self._own_name(file_path, scope, name) else scope.stars
    return self._from_stars(file_path, stars, name)


def _own_name(self: _ClassResolver, file_path: str, scope: ModuleScope, name: str) -> bool:
    return name in scope.names or name in scope.imports or self.imports.is_choice((file_path, name))


def _from_stars(self: _ClassResolver, file_path: str, stars: Sequence[tuple[int, str]], name: str) -> str | None:
    """The module whose own statement binds the ``name`` that these star imports of the file bring."""
    todo, seen = self._giving(file_path, stars, name), {file_path}
    while todo:
        here = todo.pop()
        scope = self._scope(here)
        if here in seen or scope is None:
            continue
        seen.add(here)
        if self._own_name(here, scope, name):
            return self._star_source(here, name) or here
        todo += self._giving(here, scope.stars, name)
    return None


def _giving(self: _ClassResolver, file_path: str, stars: Sequence[tuple[int, str]], name: str) -> list[str]:
    """The modules of these star imports that hand ``name`` on; the last one is the one that counts."""
    found = []
    for dots, module in stars:
        source = self._module_files.find(file_path, dots, module)
        if source is None:
            continue
        self._note(source)
        inner = self._scope(source)
        if inner is not None and inner.gives(name):
            found.append(source)
    return found


def is_replaced(self: _ClassResolver, target: str, asking: str) -> bool:
    """Whether another module than ``asking`` has the definition from a star import and then binds its name to something else.
    There pyrefly's reports name the star's still (``exports()`` puts the stars last, wherever they stand); Python takes the
    last statement, and what that binds is found by our own rules."""
    _, name, _ = target.rsplit(":", 2)
    for module in self._replacing.get(name, ()):
        scope = self._scope(module)
        source = self._from_stars(module, scope.stars[: scope.replaced[name]], name) if scope is not None and module != asking else None
        if source is not None and target in (self.same_file.get((source, name)), self.imports.get((source, name))):
            self._note(module)
            return True
    return False


@functools.cached_property
def _replacing(self: _ClassResolver) -> dict[str, list[str]]:
    """Name -> the modules that bind it after a star import."""
    out: dict[str, list[str]] = {}
    for file_path in sorted(self._module_files.with_stars):
        for name in scope.replaced if (scope := self._scope(file_path)) is not None else ():
            out.setdefault(name, []).append(file_path)
    return out


def _scope(self: _ClassResolver, file_path: str) -> ModuleScope | None:
    if file_path not in self._module_scopes:
        self._module_scopes[file_path] = read_module_scope(self.repo_path / file_path) if self.repo_path is not None else None
    return self._module_scopes[file_path]


def _method(self: _ClassResolver, owner: str, name: str, on: tuple[str, str] | None = None, file_path: str = "") -> Node | None:
    """``name`` as an object of ``owner`` has it. ``on``: the hint of what it is taken from, in ``file_path``; from ``super()`` it is
    that of the classes after the one that says ``super()``, from ``Base.name(self)`` that of ``Base``."""
    if on is not None and on[0] == "above":
        around, _, base = on[1].partition("|")
        named = self.class_ref(base, file_path) if base else None
        found = (
            self.lookup(named, name)
            if named is not None
            else None
            if base
            else self.lookup_bases(f"{file_path}:{around}:{NodeKind.CLASS}", name)
        )
        return self.graph.get_node(found or "")
    return self.graph.get_node(self.lookup(owner, name) or "")
