"""Call tracing: resolver returns."""

from __future__ import annotations

import functools
import re
import sys
from typing import TYPE_CHECKING

from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from code_intel.models import Node, is_property
from pipeline._call_tracing.bindings import (
    _SELF_TYPES,
    _as_chain,
    _built_in,
    _collect_receiver_hints,
    _decorator_result_hint,
    _hints_at,
    _seen_inside,
)
from pipeline._call_tracing.expressions import (
    _ENTERS,
    _around,
    _defs_around,
    _given_by_pytest,
    _in_class_body,
    _name_in_scope,
    _returned_hint,
    _returned_values,
    _scope_around,
)
from pipeline._call_tracing.scope_syntax import (
    _BUILT_IN,
    _CHAIN_HOWS,
    _GATHER,
    _STEPLESS,
    _TAKES,
    _UNTYPED,
    _as_falsy,
    _binding_nodes,
    _chain_parts,
    _collect_local_bindings,
    _given_to,
    _names_bound_by,
    _one_of,
    _options,
    _unpack,
    _value_alternatives,
)
from pipeline._call_tracing.type_text import (
    _MAKE_MANAGERS,
    _OVER_A_DEF,
    _awaited_type,
    _container_method_type,
    _element_type,
    _entered_type,
    _normalize_annotation,
    _slices_to_itself,
    _union_members,
    _with_any,
)
from pipeline._call_tracing.walk import _existing, _file_id, _with_defs
from pipeline.class_scope import names_in_full
from pipeline.py_declared_types import call_hint as _declared_call_hint
from pipeline.py_declared_types import holds_class as _is_type_of
from pipeline.py_declared_types import is_out_of_a_table, name_text, place_of
from pipeline.py_declared_types import unparenthesized as _unparenthesized
from pipeline.py_imports import bound_by_record, imported_as, imported_name, records
from pipeline.py_reaching import reaching
from pipeline.py_wrappers import hands_on

if TYPE_CHECKING:
    from pipeline._call_tracing.bindings import _Rebound
    from pipeline._call_tracing.resolver import _ClassResolver


_NATIVE_PROPERTY_CONSTRUCTORS = frozenset({"property", "builtins.property", "functools.cached_property"})
_DecoratorArm = tuple[str, int, tuple[str, str] | None]


def _name_hint(name: str, scope: dict[str, tuple[str, str]] | None) -> tuple[str, str] | None:
    """The scope hint of a chain's head name. None for ``self``/``cls`` (the enclosing class), an unknown
    name, and a class object (``Cart.first`` is the property object, not a ``Line``)."""
    found = (scope or {}).get(name) if name not in ("self", "cls") else None
    return found if found is not None and found[0] != "classref" else None


def _declared_text(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """The declared type text behind a hint, and the file it is to be read in: an annotation,
    a callee's return annotation, or an attribute's annotation (``self.<attr>``, a chain's last step)."""
    how, text = _as_chain(hint, scope)
    if how == "annotation":
        return text, file_path
    if how in _TAKES and (held := self._out_of((how, text), file_path, ctx_class, scope, depth)) is not None:
        return self._declared_text(*held, depth=depth + 1)
    if how == "elem":  # an element of one declared type (a union's members may have different elements)
        ann, where = self._declared_text(_unpack(text), file_path, ctx_class, scope, depth + 1)
        members = _union_members(ann) if ann else []
        return self._element_text(members[0], where) if len(members) == 1 else (None, file_path)
    if how in _CHAIN_HOWS:
        return self._step(self._chain_declared_text, (None, file_path), (how, text), file_path, ctx_class, scope, depth)
    if how in ("constructor", "call_attr"):
        _, fn, _ = self._callee(how, text, file_path, ctx_class, scope, depth)
        return self._return_text(fn, file_path)
    if how == "handed":
        name, given = self._handed_on(hint, file_path)
        return self._declared_text(given[0], file_path, ctx_class, scope, depth) if name != _GATHER else (None, file_path)
    if how == "given":
        return self._step(self._given_text, (None, file_path), (how, text), file_path, ctx_class, scope, depth)
    if how == "stepped":
        return self._declared_text(_options(hint)[0], file_path, ctx_class, scope, depth)
    if how == "one_of":  # each text that one of them is declared with
        found = [
            self.ways.answers(lambda part=part: self._declared_text(part, file_path, ctx_class, scope, depth))
            for part in _options(hint)
            if part[0] not in ("builtin", "holding", "falsy")
        ]
        texts = list(dict.fromkeys(text for texts, _ in found for text in texts))
        if texts:
            return self.ways.take(texts, unsure=any(unsure for _, unsure in found))  # several may name the same class
    return None, file_path


def _chain_declared_text(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """``_declared_text`` of a chain: the head name's own hint, or the last step's declared attribute,
    return or item type text (``cart.lines`` -> ``list[Line]``, ``rows[-1]`` -> ``tuple[A, B]``)."""
    if how == "name":
        found = self._name_hint(text, scope)
        return self._declared_text(found, file_path, ctx_class, scope, depth + 1) if found and depth < 4 else (None, file_path)
    step, base = _chain_parts(how, text)
    if how == "called":
        return self._return_text(self._callee_of(base, file_path, ctx_class, scope, depth)[1], file_path)
    if how == "await_of":
        fn, _ = self._awaited_def(base, file_path, ctx_class, scope, depth)
        if fn is not None:
            return self._return_text(fn, file_path)
        return self._awaitable_text(base, file_path, ctx_class, scope, depth)
    if how == "item_of" or how in _STEPLESS:
        return self._subscripted_text(how, base, file_path, ctx_class, scope, depth)
    owner = self._chain_owner(base, file_path, ctx_class, scope, depth - (step in _ENTERS))
    if owner is None:
        return self._container_call_text(how, step, base, file_path, ctx_class, scope, depth)
    if how == "attr_of":
        raw, where = self.attr_hint(owner, step)
        if raw is None or depth >= 4:
            return None, file_path
        return self._declared_text((raw[0], raw[1]), where, owner, None, depth + 1)
    return self._return_text(self._callee_on(owner, step, base, file_path, depth)[1], file_path)


def _awaited_def(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[Node | None, str | None]:
    """The ``async def`` whose coroutine ``hint`` is, and the class it is called on: awaiting it gives what the def
    returns. (None, None) for any other value."""
    fn, owner = self._called_def(hint, file_path, ctx_class, scope, depth)
    return (fn, owner) if fn is not None and fn.is_async else (None, None)


def _called_def(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[Node | None, str | None]:
    """The def whose call made ``hint``'s value, and the class it is called on: ``f(...)``, ``a.b.f(...)``, or a
    name that holds one (``task = a.f()``)."""
    how, text = _as_chain(hint, scope)
    if how == "name":
        found = self._name_hint(text, scope)
        return self._called_def(found, file_path, ctx_class, scope, depth + 1) if found and depth < 4 else (None, None)
    if how == "given":
        return self._called_def(_options(hint)[0], file_path, ctx_class, scope, depth)
    if how == "handed":
        name, given = self._handed_on(hint, file_path)
        return self._called_def(given[0], file_path, ctx_class, scope, depth) if name != _GATHER else (None, None)
    if how in ("constructor", "call_attr"):
        return self._callee(how, text, file_path, ctx_class, scope, depth)[1:]
    if how == "called":
        return self._callee_of(_unpack(text), file_path, ctx_class, scope, depth)[1:]
    if how != "returns_of":
        return None, None
    step, base = _chain_parts(how, text)
    owner = self._chain_owner(base, file_path, ctx_class, scope, depth - (step in _ENTERS))
    return self._callee_on(owner, step, base, file_path, depth)[1:] if owner is not None else (None, None)


def _awaitable_text(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """``await x`` of an x declared ``Awaitable[T]`` (``_awaited_type``): T, and the file to read it in."""
    ann, where = self._declared_text(hint, file_path, ctx_class, scope, depth + 1)
    return (_awaited_type(ann, functools.partial(self.outside_name, where)) if ann else None, where)


def _entered_class(
    self: _ClassResolver,
    owner: str | None,
    step: str,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """What entering a value gives. The class ``owner`` itself where the body of its ``step`` (``__enter__``, ``__aenter__``) returns
    ``self``, whatever is written (``-> Any``, ``-> "Base"``), and where the project does not hold it (a base's outside); otherwise what
    is written, else what the body gives. No class: ``_entered_text``, or what a ``@contextmanager`` without a
    written type yields."""
    if owner is not None:
        method = self._method(owner, step, base, file_path)
        if method is None or self._gives_itself(method, owner):
            return owner
        return self._returns(method, owner) or self._body_gives(method, owner)
    fn, on = self._called_def(base, file_path, ctx_class, scope, depth)
    if fn is None or not self._makes_a_manager(fn):
        return self._text_class(*self._entered_text(base, file_path, ctx_class, scope, depth))
    ret = self._return_type(fn)
    if ret is None:
        return self._memo(self._yielded_cache, (fn.id, on), None, self._yielded, fn, on)
    given = _element_type(ret)
    return on if given is not None and given.strip("'\"") in _SELF_TYPES else self._text_class(given, fn.file_path)


def _entered_text(
    self: _ClassResolver,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """The type text of what entering a value of no project class gives, and its file: T of the ``Iterator[T]`` that a
    ``@contextmanager`` is declared to return, and of a value declared ``ContextManager[T]``."""
    fn, _ = self._called_def(base, file_path, ctx_class, scope, depth)
    if fn is not None and self._makes_a_manager(fn):
        return _element_type(self._return_type(fn) or ""), fn.file_path
    ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
    return (_entered_type(ann, functools.partial(self.outside_name, where)) if ann else None), where


def _makes_a_manager(self: _ClassResolver, fn: Node) -> bool:
    return any(self.outside_name(fn.file_path, d.lstrip("@").split("(")[0].strip()) in _MAKE_MANAGERS for d in fn.decorators or ())


def _yielded(self: _ClassResolver, fn: Node, owner: str | None) -> str | None:
    hints, scope = self._returned_hints(fn, yields=True)
    yielded = _one_of(hints)
    return self.from_hint(yielded, fn.file_path, ctx_class=owner, scope=scope, depth=1) if yielded is not None else None


def outside_name(self: _ClassResolver, file_path: str, written: str) -> str | None:
    """The full name of what ``written`` (``Later``, ``abc.Awaitable``) is by the absolute imports of ``file_path``
    (``collections.abc.Awaitable``); None for a name that none of them binds."""
    node = self.graph.get_node(_file_id(file_path))
    head, dot, rest = written.partition(".")
    stars = []
    for imp in ((node.metadata or {}).get("py_imports") if node is not None else None) or ():
        module = imp.get("module_path") or ""
        if imp.get("dot_count") or not module:
            continue
        if imp.get("is_star"):
            stars.append(module)
        elif imp.get("style") != "import":
            if (original := imported_name(imp, head)) is not None:
                return f"{module}.{original}{dot}{rest}"
        elif head in bound_by_record(imp):  # ``import a.b as x`` binds a.b, ``import a.b`` a
            return f"{module if imp.get('names') else head}{dot}{rest}"
    source = next((module for module in stars if hasattr(sys.modules.get(module), head)), None)
    return f"{source}.{written}" if source is not None else None


def _subscripted_text(
    self: _ClassResolver,
    how: str,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """``x[k]``: its item type text. ``x[i:j]``: x's declared type text when slicing keeps it (``list[T]``,
    ``Sequence[T]``, ``tuple[T, ...]``); a class's own ``__getitem__`` may return anything for a slice -> None."""
    if how == "item_of":
        owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
        return self._item_text(owner, base, file_path, ctx_class, scope, depth)
    ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
    return (ann, where) if ann and _slices_to_itself(ann) else (None, file_path)


def _container_call_text(
    self: _ClassResolver,
    how: str,
    step: str,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """``x.f(...)`` on an x declared as a stdlib container (no project class): ``_container_method_type``."""
    if how != "returns_of":
        return None, file_path
    if step in _ENTERS:
        return self._entered_text(base, file_path, ctx_class, scope, depth)
    ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
    found = _container_method_type(ann, step) if ann else None
    return (found, where) if found else (None, file_path)


def _text_class(self: _ClassResolver, ann: str | None, file_path: str) -> str | None:
    return self.class_ref(ann, file_path) if ann else None


def _chain_owner(
    self: _ClassResolver,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """The class a chain step is taken on: the enclosing class for ``self``/``cls``, else its base's class."""
    if base[0] == "above" or (base[0] == "name" and base[1] in ("self", "cls")):
        return ctx_class
    return self.from_hint(base, file_path, ctx_class, scope, depth + 1)


def _callee(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, Node | None, str | None]:
    """What ``text(...)`` calls: (class it constructs, or function/method node + owning class)."""
    text, line = place_of(text)
    if line is not None:
        with self._read_from(file_path, line):
            return self._callee(how, text, file_path, ctx_class, None, depth)
    if how == "constructor" and (held := self._held_by_name(text, file_path, scope)) is not None:
        if held[0] == "classref" and is_out_of_a_table(held[1]):
            return None, None, None
        if held[0] == "classref":  # ``Made = Box`` in the def around
            return self._callee("call_attr" if "." in held[1] else how, held[1], file_path, ctx_class, None, depth)
        made, fn, owner = self._callee_of(held, file_path, ctx_class, scope, depth)
        known = made is not None or (fn is not None and (self.class_ref(text, file_path) is None or self._returns(fn, owner) is not None))
        if known or held == _UNTYPED or (held[0] == "fixture" and self._fixture(held) is not None):  # the name is no def of the module
            return (
                made,
                fn,
                owner,
            )  # else ``Session = sessionmaker()``: what it gives, nobody knows, and the ``Session`` of the import is one
    if how == "constructor":
        cls_id = self.class_ref(text, file_path)
        if cls_id is not None:
            return cls_id, None, None
        if text == "cls" and ctx_class is not None:
            return ctx_class, None, None
        target = self.behind(self._bound_in(file_path, text))
        node = self.graph.get_node(target) if target else None
        if node is not None and node.kind == NodeKind.FUNCTION:
            return None, node, None
        return self._as_callee(self.called_module_value(file_path, text, depth + 1))
    cls_id = self.class_ref(text, file_path)  # module-qualified constructor ``mod.Cls(...)``
    if cls_id is not None:
        return cls_id, None, None
    head, _, attr = text.rpartition(".")
    if head == "super()":  # ``super().__new__(cls)``: that of the next class that has one, else ``object``'s, which makes one
        above = self.graph.get_node(self.lookup_bases(ctx_class, attr) or "") if ctx_class is not None else None
        return (ctx_class, None, None) if above is None else (None, above, ctx_class)
    owner = None
    if head in ("self", "cls"):
        owner = ctx_class
    else:
        owner = self.class_ref(head, file_path)
        if owner is None and scope and head in scope:
            owner = self.from_hint(scope[head], file_path, ctx_class, scope, depth + 1)
    if owner is not None:
        method = self.graph.get_node(self.lookup(owner, attr) or "")
        if method is None and attr == "__new__":  # ``cls.__new__(cls)``: ``object``'s, which makes one
            return owner, None, None
        if method is None and head in ("self", "cls"):
            # ``self.cart_class()``: an attribute holding a class (``x: type[T] = T`` / ``x = T``)
            raw, where = self.attr_hint(owner, attr)
            if raw is not None and raw[0] == "annotation" and _is_type_of(raw[1]):
                return self.class_ref(raw[1], where), None, None
        return (None, method, owner) if method is not None else self._held_by_attribute(owner, attr, depth)
    member = self.behind(self._dotted(text, file_path))
    node = self.graph.get_node(member) if member is not None and member.endswith(f":{NodeKind.FUNCTION}") else None
    return (None, node, None) if node is not None else self._as_callee(self.called_module_value(file_path, text, depth + 1))


def _return_type(self: _ClassResolver, fn: Node) -> str | None:
    """``fn``'s return annotation, its classes named as the scope of the ``def`` sees them."""
    self._doubt_what_wraps(fn)
    if not (fn.metadata or {}).get("return_type"):
        return None
    return self._memo(self._return_types, fn.id, None, self._return_type_read, fn)


def _return_type_read(self: _ClassResolver, fn: Node) -> str:
    around = self._class_around(fn)
    written = [*(text for _, (_, text, _) in self._parameters(fn) if text), *([self._class_head(around)] if around is not None else ())]
    with self._read_with(self.own_imports.seen_from(fn.id, inside=False)):  # what the functions around it import, not who asks
        ret = self._without_what_others_say((fn.metadata or {})["return_type"], written, fn)
    return self.own_imports.placed(names_in_full(self.graph, ret, fn), fn, inside=False)


def _without_what_others_say(self: _ClassResolver, text: str, written: list[str], at: Node) -> str:
    """A type without the type variables that stand in ``written``, too: the types of the arguments, ``def find(self, kind: type[T]) -> T``, or
    the head of the class, ``class Bag(dict[str, T])``. Who calls it, or has the bag, knows more than what ``T`` is bound to. Not those of a
    ``Callable[[F], F]``, which is asked with what it is given (``_handed_over``), nor one beside another class, ``Iterator[T | Order]``: there
    it is possible all the same. It is kept, so it asks nothing of the run that comes by first: a name that two imports bind may be either."""
    members = _union_members(text) if written else []
    names = (
        {name for name in re.findall(r"[^\W\d]\w*", text) if any(re.search(rf"\b{name}\b", each) for each in written)} if written else set()
    )
    for name in sorted(names):
        answers, _ = self.ways.answers(
            lambda name=name: self._is_type_variable(name, at)
            and all(self._callable_parts(member, at.file_path) is None for member in members)
        )
        if any(answers):
            text = _with_any(text, name)
    return text


def _as_field(self: _ClassResolver, how: str, text: str, cls: Node) -> list[str]:
    """The hint of an attribute of ``cls``: ``item: T`` of ``class Box(Generic[T])`` is what the box says."""
    head = self._class_head(cls.id) if how == "annotation" else ""
    return [how, self._without_what_others_say(text, [head], cls) if head else text]


def _class_head(self: _ClassResolver, class_id: str) -> str:
    """What a class takes and what it stands on, as written: ``[T](dict[str, T])``; "" where no type variable can be in it."""
    if class_id not in self._class_heads:
        node = self.graph.get_node(class_id)
        definition = self._defs(node.file_path).get(node.start_line or 0) if node is not None else None
        parts = [definition.child_by_field_name(part) for part in ("type_parameters", "superclasses")] if definition is not None else []
        head = " ".join(name_text(part) for part in parts if part is not None)
        self._class_heads[class_id] = head if "[" in head else ""
    return self._class_heads[class_id]


def _doubt_what_wraps(self: _ClassResolver, fn: Node) -> None:
    """What ``fn`` says of its result is no more than possible under a decorator of the project that may give something else."""
    if fn.decorators and not self._memo(self._handed_on_cache, fn.id, True, self._is_handed_on, fn):
        self.ways.unsure = True


def _is_handed_on(self: _ClassResolver, fn: Node) -> bool:
    """Whether each decorator of the project hands on what ``fn`` gives (``py_wrappers``). One from outside is taken to."""
    self._note(fn.file_path)
    written = self._defs(fn.file_path).get(fn.start_line or 0)
    around = written.parent if written is not None else None
    for each in around.children if around is not None and around.type == "decorated_definition" else ():
        expr = _unparenthesized(each.named_children[0]) if each.type == "decorator" and each.named_children else None
        called = expr is not None and expr.type == "call"
        name = name_text(expr.child_by_field_name("function") if called else expr) if expr is not None else ""
        if expr is None or is_property([name]) or not all(part.isidentifier() for part in name.split(".")):
            continue
        if self.fixtures.makes_fixtures(fn.file_path, name):  # a test gets what the def gives, and calls nothing
            continue
        layer = _decorator_result_hint(expr)
        if layer is not None and self._gives_back(layer, fn.file_path, None, None, 0):
            continue
        if not self._decorator_hands_on(name, int(called), fn.file_path):
            return False
    return True


def _decorator_hands_on(self: _ClassResolver, name: str, calls: int, path: str, depth: int = 0) -> bool:
    """Whether what ``name`` is in a file, called so many times (``@d``, ``@d(1)``), hands on what the def that it is given gives. A value
    is read by what it was set to: ``d = Swap()``, ``d = factory(1)``. One from outside is taken to hand it on."""
    cls, made, _ = self._callee("call_attr" if "." in name else "constructor", name, path, None, None, 0)
    if cls is None and made is None:
        starred = self.graph.get_node(self.star_member(path, name) or "") if "." not in name else None
        if starred is not None and starred.kind in (NodeKind.CLASS, NodeKind.FUNCTION):
            cls, made = (starred.id, None) if starred.kind == NodeKind.CLASS else (None, starred)
    if cls is None and made is None and (held := self._held_in_a_module(path, name)) is not None:
        hint, module = held
        if hint[0] in ("constructor", "call_attr"):
            return depth < 4 and self._decorator_hands_on(hint[1], calls + 1, module, depth + 1)
        if hint[0] == "classref":
            return depth < 4 and self._decorator_hands_on(hint[1], calls, module, depth + 1)
    if cls is None and made is None and "." in name:  # ``registry.add``: a method of an object of the project
        made = self._method_of_what_is_held(path, *name.rsplit(".", 1))
    if cls is None and made is None:
        return True
    if cls is not None:  # ``Timer()``: the object that it makes is called with the def
        if calls == 0:
            return False
        made, calls = self._method(cls, "__call__"), calls - 1
    if self._runs_it_as_it_is(made, cls, calls):
        return True
    if made is None or calls > 1 or (made.decorators and not self._memo(self._handed_on_cache, made.id, True, self._is_handed_on, made)):
        return False
    self._note(made.file_path)
    said = functools.partial(self.outside_name, made.file_path)
    bound = made.kind == NodeKind.METHOD and "@staticmethod" not in (made.decorators or ())
    written = self._each_def_of(made)
    return bool(written) and all(hands_on(func, said, called=calls == 1, bound=bound) for func in written)


def _decorated_binding(self: _ClassResolver, fn: Node, *, for_call: bool = False) -> tuple[bool, str | None]:
    """Whether the decorators pass the function on and, if replaced, which function the name holds."""
    return self._memo(self._recursive_decorator_cache, (fn.id, for_call), (True, None), self._decorator_binding, fn, for_call)


def _decorator_binding(self: _ClassResolver, fn: Node, for_call: bool) -> tuple[bool, str | None]:
    """Read decorators as the enclosing scope does when the definition executes."""
    self._note(fn.file_path)
    written = self._defs(fn.file_path).get(fn.start_line or 0)
    around = written.parent if written is not None else None
    if written is None or around is None or around.type != "decorated_definition":
        return True, None
    enclosing = _around(written)
    scope, _ = self._seen_from(fn, enclosing) if enclosing is not None else (None, frozenset())
    with self._read_from(fn.file_path, enclosing.start_point[0] + 1 if enclosing is not None else 0):
        return self._read_decorators(fn, around, scope, for_call=for_call, enclosing=enclosing)


def _decorator_names(
    expr: SyntaxNode,
    calls: int,
    statement_index: dict[SyntaxNode, list[SyntaxNode]],
    sites: dict[str, list[SyntaxNode]],
    depth: int = 0,
) -> set[_DecoratorArm | None]:
    """The decorator arms that can reach this expression, with their factory calls and written argument hints."""
    if depth > 4:
        return {None}
    if expr.type in ("conditional_expression", "boolean_operator", "named_expression"):
        return {
            arm
            for value, _ in _value_alternatives(expr, include_none=True)
            for arm in _decorator_names(value, calls, statement_index, sites, depth + 1)
        } or {None}
    called = expr.type == "call"
    target = expr.child_by_field_name("function") if called else expr
    if target is None or target.type not in ("identifier", "attribute"):
        return {None}
    name = name_text(target)
    if not all(part.isidentifier() for part in name.split(".")):
        return {None}
    layer = _decorator_result_hint(expr) if calls == 0 else None
    calls += int(called)
    if target.type != "identifier":
        return {(name, calls, layer)}
    paths = reaching(target, name.encode(), at_module=True, statement_index=statement_index) or ()
    assignments = [way.binding for way in paths if way.binding is not None]
    # Assignment reaching skips definitions and expressions in their headers. A later
    # binding there can invalidate an earlier assignment or imported decorator.
    prior = [node for node in sites.get(name, ()) if node.end_byte <= target.start_byte]
    if len(prior) > 1:
        earliest = min((node.start_byte for node in assignments), default=-1)
        if any(
            node.start_byte > earliest and node.type in ("function_definition", "class_definition", "named_expression") for node in prior
        ):
            return {None}
    if not assignments:
        return {(name, calls, layer)}
    found: set[_DecoratorArm | None] = {None} if len(assignments) < len(paths) else set()
    for binding in assignments:
        value = _unparenthesized(_given_to(binding, name))
        found.update(_decorator_names(value, calls, statement_index, sites, depth + 1) if value is not None else {None})
    return found


def _read_decorators(
    self: _ClassResolver,
    fn: Node,
    around: SyntaxNode,
    scope: dict[str, tuple[str, str]] | None,
    *,
    for_call: bool,
    enclosing: SyntaxNode | None,
) -> tuple[bool, str | None]:
    body = enclosing.child_by_field_name("body") if enclosing is not None else self.tree(fn.file_path)
    sites = _decoration_sites_for(self, body) if for_call else {}
    for each in around.children:
        expr = _unparenthesized(each.named_children[0]) if each.type == "decorator" and each.named_children else None
        if expr is None:
            continue
        effects = set()
        for candidate in _decorator_names(expr, 0, self._decorator_statement_index, sites):
            if candidate is None:
                effects.add((not for_call, None))
                continue
            name, calls, layer = candidate
            if for_call and enclosing is not None and name.partition(".")[0] not in (scope or {}):
                if (effect := self._late_module_decorator(name, calls, fn.file_path)) is not None:
                    effects.add(effect)
                    continue
            effects.add(self._decorator_effect(name, calls, fn.file_path, scope=scope, for_call=for_call, layer=layer))
        if effects != {(True, None)}:
            return next(iter(effects)) if len(effects) == 1 else (False, None)
    return True, None


def _decoration_sites_for(self: _ClassResolver, body: SyntaxNode | None) -> dict[str, list[SyntaxNode]]:
    if body is None:
        return {}
    if body not in self._decoration_sites:
        sites: dict[str, list[SyntaxNode]] = {}
        for node in _binding_nodes(body, None):
            if node.type == "assignment" and node.child_by_field_name("right") is None:
                continue
            for bound in _names_bound_by(node):
                sites.setdefault(bound, []).append(node)
        self._decoration_sites[body] = sites
    return self._decoration_sites[body]


def _late_module_decorator(self: _ClassResolver, name: str, calls: int, path: str) -> tuple[bool, str | None] | None:
    """Require agreement among the decorator values a module name can hold when the enclosing function runs."""
    head, dot, member = name.partition(".")
    sites = _decoration_sites_for(self, self.tree(path))
    bindings = sites.get(head, ())
    if (alias := self._aliases_of(path).get(head)) is not None and alias.shared:
        return False, None
    if not bindings or (len(bindings) == 1 and bindings[0].type in ("function_definition", "class_definition")):
        return None

    file = self.graph.get_node(_file_id(path))
    imports = {record.get("line"): record for record in records(file) if not record.get("deferred")}
    effects = set()
    for binding in bindings:
        if binding.type in ("import_statement", "import_from_statement"):
            record = imports.get(binding.start_point[0] + 1)
            if record is None:
                effects.add((False, None))
                continue
            dots = record.get("dot_count", 0)
            if dots:
                module = record.get("module_path", "")
                there = (imported_name(record, head) or "") + dot + member
            else:
                module, there = next(imported_as((record,), name), ("", ""))
            origin = self._module_files.find(path, dots, module) if module or dots else None
            if origin is not None and there:
                effects.add(self._decorator_effect(there, calls, origin, for_call=True))
            elif module and there and not dots:
                effects.add(self._decorator_effect(there, calls, path, for_call=True, external=f"{module}.{there}"))
            else:
                effects.add((False, None))
            continue

        value = _unparenthesized(_given_to(binding, head))
        candidates = _decorator_names(value, calls, self._decorator_statement_index, sites) if value is not None else {None}
        for candidate in candidates:
            if candidate is None:
                effects.add((False, None))
                continue
            target, times, layer = candidate
            if self._bound_in(path, target.partition(".")[0]) is None and not self.outside_name(path, target):
                effects.add((False, None))
                continue
            effects.add(self._decorator_effect(target + dot + member, times, path, for_call=True, layer=layer if not dot else None))
    return next(iter(effects)) if len(effects) == 1 else (False, None)


def _decorator_effect(
    self: _ClassResolver,
    name: str,
    calls: int,
    path: str,
    depth: int = 0,
    *,
    scope: dict[str, tuple[str, str]] | None = None,
    for_call: bool = False,
    layer: tuple[str, str] | None = None,
    external: str | None = None,
) -> tuple[bool, str | None]:
    """Whether what ``name`` is in a file, called so many times (``@d``, ``@d(1)``), hands on what the def that it is given gives. A value
    is read by what it was set to: ``d = Swap()``, ``d = factory(1)``. One from outside is taken to hand it on."""
    if external is not None:
        return not for_call or external not in _NATIVE_PROPERTY_CONSTRUCTORS, None
    if (not for_call and is_property([name])) or self.fixtures.makes_fixtures(path, name):
        return True, None
    how = "call_attr" if "." in name else "constructor"
    if layer is None and calls == 0:
        layer = how, name
    if layer is not None and self._gives_back(layer, path, None, scope, 0):
        return True, None
    cls, made, _ = self._callee(how, name, path, None, scope, 0)
    if cls is None and made is None and name.partition(".")[0] in (scope or {}):
        return False, None  # a local binding hides a same-named module or external decorator
    if cls is None and made is None:
        starred = self.graph.get_node(self.star_member(path, name) or "") if "." not in name else None
        if starred is not None and starred.kind in (NodeKind.CLASS, NodeKind.FUNCTION):
            cls, made = (starred.id, None) if starred.kind == NodeKind.CLASS else (None, starred)
    if cls is None and made is None and (held := self._held_in_a_module(path, name)) is not None:
        hint, module = held
        if hint[0] in ("constructor", "call_attr"):
            return self._decorator_effect(hint[1], calls + 1, module, depth + 1, for_call=for_call) if depth < 4 else (False, None)
        if hint[0] == "classref":
            return self._decorator_effect(hint[1], calls, module, depth + 1, for_call=for_call) if depth < 4 else (False, None)
    if cls is None and made is None and "." in name:  # ``registry.add``: a method of an object of the project
        made = self._method_of_what_is_held(path, *name.rsplit(".", 1))
    if cls is None and made is None:
        if for_call and (self.outside_name(path, name) or name) in _NATIVE_PROPERTY_CONSTRUCTORS:
            return False, None  # calling the property object does not call through to its getter
        return True, None
    if cls is not None:  # ``Timer()``: the object that it makes is called with the def
        if calls == 0:
            return False, None
        made, calls = self._method(cls, "__call__"), calls - 1
    if self._runs_it_as_it_is(made, cls, calls):
        return True, None
    if made is None or calls > 1 or (made.decorators and not self._decorated_binding(made, for_call=for_call)[0]):
        return False, None
    self._note(made.file_path)
    said = functools.partial(self.outside_name, made.file_path)
    bound = made.kind == NodeKind.METHOD and "@staticmethod" not in (made.decorators or ())
    written = self._each_def_of(made, index=for_call)
    if written and all(hands_on(func, said, called=calls == 1, bound=bound) for func in written):
        return True, None
    return False, None


def _held_in_a_module(self: _ClassResolver, path: str, name: str) -> tuple[tuple[str, str], str] | None:
    """The hint of the value that a name of a file, or ``module.name``, has, and the module that sets it, through any number of imports."""
    origin: tuple[str, str] | None = (path, name) if "." not in name else self._value_origin(path, name)
    seen = set[tuple[str, str]]()
    while origin is not None and origin not in seen:
        last = origin
        seen.add(origin)
        for module, there in self._origins(origin):
            if (hint := self.module_hints(module).get(there)) is not None:
                return hint, module
            last = module, there
        starred = self._star_source(*last)
        origin = (starred, last[1]) if starred is not None else None
    return None


def _method_of_what_is_held(self: _ClassResolver, path: str, holder: str, name: str) -> Node | None:
    held = self._held_in_a_module(path, holder)
    cls = self.from_hint(held[0], held[1], scope=self.module_hints(held[1])) if held is not None else None
    return self._method(cls, name) if cls is not None else None


def _each_def_of(self: _ClassResolver, made: Node, *, index: bool = False) -> list[SyntaxNode]:
    """The ``def`` statements that can be this one, in the branches of an ``if`` or a ``try``; no overload, which nobody calls."""
    defs = self._defs(made.file_path)
    own = defs.get(made.start_line or 0)
    if own is None or own.type != "function_definition":
        return []
    name, around = name_text(own.child_by_field_name("name")), _scope_around(own)
    if index:
        if made.file_path not in self._recursive_decorator_defs:
            groups: dict[tuple[int, str], list[SyntaxNode]] = {}
            for each in defs.values():
                if each.type == "function_definition":
                    key = _scope_around(each), name_text(each.child_by_field_name("name"))
                    groups.setdefault(key, []).append(each)
            self._recursive_decorator_defs[made.file_path] = groups
        group = self._recursive_decorator_defs[made.file_path].get((around, name), ())
        return [each for each in group if not self._is_an_overload(each, made.file_path)]
    return [
        each
        for each in defs.values()
        if each.type == "function_definition"
        and name_text(each.child_by_field_name("name")) == name
        and _scope_around(each) == around
        and not self._is_an_overload(each, made.file_path)
    ]


def _runs_it_as_it_is(self: _ClassResolver, made: Node | None, cls: str | None, calls: int) -> bool:
    """Whether a decorator is a context manager that ``contextlib`` lets stand over a def: what ``@contextmanager`` makes, when it is
    called, and an object of a class below ``ContextDecorator`` that has no ``__call__`` of its own. It enters, runs the def and leaves."""
    if made is not None or calls:
        return made is not None and calls == 1 and self._makes_a_manager(made)
    above = [self.graph.get_node(each) for each in self._lineage(cls)] if cls is not None else []
    return any(
        self.outside_name(n.file_path, b) in _OVER_A_DEF
        for n in above
        if n is not None
        for b in (n.metadata or {}).get("base_classes") or ()
    )


def _return_text(self: _ClassResolver, fn: Node | None, file_path: str) -> tuple[str | None, str]:
    """(``fn``'s return annotation text, the file to read it in), or (None, ``file_path``)."""
    ret = self._return_type(fn) if fn is not None else None
    return (ret, fn.file_path) if fn is not None and ret else (None, file_path)


def _returns(self: _ClassResolver, fn: Node | None, owner: str | None) -> str | None:
    """The class ``fn(...)`` returns: its return annotation; ``Self``/the owner; what its body returns; else, for a
    classmethod, its class."""
    if fn is None:
        return None
    self._note(fn.file_path)
    ret = self._return_type(fn)
    if ret:
        name = _normalize_annotation(place_of(ret)[0])
        if owner is not None and name is not None:
            owner_name = owner.rsplit(":", 2)[1].rsplit(".", 1)[-1]
            if name in _SELF_TYPES or name == owner_name or self._gives_its_own_type(fn, ret):
                return owner
        outer = set(self.beside)
        found = self.class_ref(ret, fn.file_path)
        if self._is_overloaded(fn):
            self.beside = outer
        return found
    return self._body_gives(fn, owner)


def _is_overloaded(self: _ClassResolver, fn: Node) -> bool:
    """Whether ``@overload`` defs stand before it: who calls it sees these, and not the wider type of the body (``Cart | Any``)."""
    path = fn.file_path
    if path not in self._overloads:
        self._overloads[path] = {
            _name_in_scope(definition) for definition in self._defs(path).values() if self._is_an_overload(definition, path)
        }
    definition = self._defs(path).get(fn.start_line or 0)
    return definition is not None and _name_in_scope(definition) in self._overloads[path]


def _is_an_overload(self: _ClassResolver, definition: SyntaxNode, path: str) -> bool:
    around = definition.parent
    decorators = (
        [c for c in around.children if c.type == "decorator"] if around is not None and around.type == "decorated_definition" else []
    )
    return any(self.typing_name(path, name_text(c.named_children[0])) == "overload" for c in decorators if c.named_children)


def _gives_itself(self: _ClassResolver, fn: Node, owner: str) -> bool:
    """Whether the body surely gives the object that ``fn`` is called on."""
    outer, self.beside = self.beside, set()
    found, unsure = self.ways.answers(lambda: self._body_gives(fn, owner))
    self.beside = outer
    return found == [owner] and not unsure


def _body_gives(self: _ClassResolver, fn: Node, owner: str | None) -> str | None:
    return self._memo(self._returned_cache, (fn.id, owner), None, self._returned, fn, owner)


def _gives_its_own_type(self: _ClassResolver, fn: Node, ret: str) -> bool:
    """``def f(self: T) -> T`` and ``def f(cls: type[T]) -> T`` with a type variable: the class it is called on (PEP 484,
    "Annotating instance and class methods")."""
    if fn.kind != NodeKind.METHOD or "@staticmethod" in (fn.decorators or ()):
        return False
    if not ret.strip("'\"").isidentifier() or self._named_class(ret.strip("'\""), fn.file_path) is not None:
        return False
    func = self._defs(fn.file_path).get(fn.start_line) if fn.start_line is not None else None
    params = func.child_by_field_name("parameters") if func is not None else None
    first = params.named_children[0] if params is not None and params.named_children else None
    ann = first.child_by_field_name("type") if first is not None and first.type == "typed_parameter" else None
    written = name_text(ann).strip("'\"") if ann is not None else ""
    m = re.match(r"^(?:[\w.]*\.)?(?:type|Type)\[(\w+)\]$", written)
    return (m[1] if m is not None else written) == ret.strip("'\"")


def _returned(self: _ClassResolver, fn: Node, owner: str | None) -> str | None:
    """The class an unannotated def returns, read from its body: every value its ``return`` statements give,
    typed in its own scope and those around it, is one class. Disagreeing or unknown values, a generator -> None. ``cls(...)`` in a
    classmethod needs none of them, and what nobody can type there (``cls._all[name]``) may be one of its class."""
    hints, scope = self._returned_hints(fn)
    with self._read_from(fn.file_path, fn.start_line or 0):
        return self._one_returned(fn, owner or self._class_over(fn), hints, scope)


def _one_returned(
    self: _ClassResolver,
    fn: Node,
    owner: str | None,
    hints: list[tuple[str, str] | None],
    scope: dict[str, tuple[str, str]],
) -> str | None:
    own = owner if self._may_give_its_own(fn) else None
    if own is None:
        returned = _one_of(hints)
        return self.from_hint(returned, fn.file_path, ctx_class=owner, scope=scope, depth=1) if returned is not None else None

    def given(hint: tuple[str, str] | None) -> str | None:
        found = self.from_hint(hint, fn.file_path, ctx_class=owner, scope=scope, depth=1) if hint else None
        return self.ways.take([own], unsure=True) if found is None else found

    written = {hint for hint in hints if hint is not None and hint[0] in _BUILT_IN}
    self.beside.update(map(_built_in, written))
    values = [hint for hint in hints if hint not in written]
    return self._the_one(lambda h=h: given(h) for h in (values if hints else [None]))


def _may_give_its_own(self: _ClassResolver, fn: Node) -> bool:
    """Whether ``fn`` is a classmethod that gives something back: a factory, for all that can be read of it. Not one that
    ends without a value, or a generator that no other decorator turns into something else."""
    if "@classmethod" not in (fn.decorators or []):
        return False
    func = self._defs(fn.file_path).get(fn.start_line) if fn.start_line is not None else None
    values = _returned_values(func) if func is not None else None
    return bool(values) or (values is None and (func is None or len(fn.decorators or []) > 1))


def _returned_hints(
    self: _ClassResolver, fn: Node, *, yields: bool = False
) -> tuple[list[tuple[str, str] | None], dict[str, tuple[str, str]]]:
    """What each ``return`` of an unannotated def gives, *yields*: each ``yield``, too, and the scope to read it in; none where
    that can't be read."""
    self._doubt_what_wraps(fn)
    func = self._defs(fn.file_path).get(fn.start_line) if fn.start_line is not None else None
    # without a decorator it is no fixture, and that is known without the list of all of them in the project
    yields = yields or (bool(fn.decorators) and self.fixtures.is_one(fn))
    values = _returned_values(func, yields=yields) if func is not None else None
    if func is None or not values:
        return [], {}
    if "@classmethod" in (fn.decorators or []) and all(_declared_call_hint(value) == ["constructor", "cls"] for value, _ in values):
        return [("constructor", "cls")], {}
    scope, rebound, bound = self._inside(fn, func)
    return [_as_falsy(_returned_hint(value, scope | _hints_at(rebound, value), bound), falsy) for value, falsy in values], scope


def _inside(self: _ClassResolver, fn: Node, func: SyntaxNode) -> tuple[dict[str, tuple[str, str]], dict[str, _Rebound], frozenset[str]]:
    """The hints of a def's own scope and of the defs around it, as ``_trace_def_scope`` has them, those of its parameters that are
    assigned again, and the names that all these defs bind."""
    around = _around(func)
    outer, bound = self._seen_from(fn, around) if around is not None else (self.module_hints(fn.file_path), frozenset())
    local, imports = _collect_local_bindings(func)
    outer = _seen_inside(func, outer, imports)
    rebound: dict[str, _Rebound] = {}
    scope = _collect_receiver_hints(func, outer=outer, scope=(self.graph, fn), rebound=rebound)
    scope = _given_by_pytest(func, fn) | scope
    if around is not None:
        scope = {name: hint for name, hint in outer.items() if name not in local} | scope
    there = fn.id.rpartition(":")[0]
    ids = {name: _existing(self.graph, *(f"{there}.{name}:{kind}" for kind in (NodeKind.FUNCTION, NodeKind.CLASS))) for name in local}
    inner = {name: nid for name, nid in ids.items() if nid is not None}
    return _with_defs(scope, inner, func.child_by_field_name("body")), rebound, bound - imports | local


def _seen_from(self: _ClassResolver, fn: Node, around: SyntaxNode) -> tuple[dict[str, tuple[str, str]], frozenset[str]]:
    """What a def that stands in the def ``around`` sees of that one: its hints, ``_UNTYPED`` for a name of which nothing is known, so
    that none of the module is taken for it, and the names."""
    key = (fn.file_path, around.start_byte)
    if key not in self._around_defs:
        names = [name_text(each.child_by_field_name("name")) for each in _defs_around(around)]
        in_class = _in_class_body(around)
        holder = Node(
            id=f"{fn.file_path}:{'.'.join(names)}:{NodeKind.METHOD if in_class else NodeKind.FUNCTION}",
            name=names[-1],
            kind=NodeKind.METHOD if in_class else NodeKind.FUNCTION,
            file_path=fn.file_path,
        )
        scope, _, bound = self._inside(self.graph.get_node(holder.id) or holder, around)
        self._around_defs[key] = dict.fromkeys(bound, _UNTYPED) | scope, bound
    return self._around_defs[key]


def _class_over(self: _ClassResolver, fn: Node) -> str | None:
    """The class whose object ``self`` is in a def: that of its method, or of the method that it stands in."""
    path, qualified, _ = fn.id.rsplit(":", 2)
    while qualified:
        if (method := self.graph.get_node(f"{path}:{qualified}:{NodeKind.METHOD}")) is not None:
            return self._class_around(method)
        qualified = qualified.rpartition(".")[0]
    return None
