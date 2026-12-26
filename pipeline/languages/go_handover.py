"""Where Go code hands a value over as an interface: `return &NotFound{}` as an `error`, `serve(store)` for a `Store`.

The place stops compiling when the type no longer has the methods the interface asks for, so it depends on each of them:
a REFERENCES link to the method, and a USES_TYPE link to the interface's own, whose shape it needs and which it does not run, for each
place, with the interface in ``via_interface``. Where the type surely has no such method, which Go refuses, the second link names it in
``lacks``, with its package in ``lacks_of``; an interface that is not the module's has no symbol, so there the link goes to the type itself and
has the method in ``asks_for``. The places are
those where the language assigns a value to a type (Go spec, "Assignability"), asserts one or satisfies a constraint. An
interface of another module is left out, unless it is the standard library's: its methods cannot be seen.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from itertools import product
from typing import TYPE_CHECKING, ClassVar

from code_intel.constants import EdgeType
from pipeline.languages.engine import text
from pipeline.languages.go_parse import instantiated
from pipeline.languages.go_types import (
    ERROR,
    TYPE_PARAMETER,
    EitherOf,
    FuncOf,
    GoType,
    InterfaceOf,
    ListOf,
    ParamOf,
    StructOf,
    TypeRef,
    in_each_build,
    substitute,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.go import _CallWalker


class Handover:
    """The handing over in one file, seen by the walker that visits it."""

    def __init__(self, walker: _CallWalker) -> None:
        self.w, self.p = walker, walker.p
        self._results: list[tuple[GoType | None, ...]] = []  # of the functions being walked, innermost last
        self._done: set[tuple[str, str, int]] = set()  # (user, method, the byte where the place begins)

    def visit(self, n, user: str) -> None:
        look = self.PLACES.get(n.type)
        if look is not None:
            look(self, n, user)

    def enter(self, function: GoType | None) -> None:
        self._results.append(function.results if isinstance(function, FuncOf) else ())

    def leave(self) -> None:
        self._results.pop()

    def give(self, given: GoType | None, wanted: GoType | None, user: str, n, *, twin: bool = False, possible: bool = False) -> None:
        """A value of type ``given``, in one build (``twin``) or in all, stands where one of type ``wanted`` is expected. ``possible``: nobody
        can tell whether the place asks for anything."""
        if isinstance(wanted, TypeRef) and wanted.pkg == TYPE_PARAMETER:  # it takes its own values only: `T(x)` asks for no method
            return
        named = given, wanted
        given, wanted = self.p.unaliased(given), self.p.unaliased(wanted)
        if isinstance(given, EitherOf) or isinstance(wanted, EitherOf):
            all_given, all_wanted = (in_each_build(t, self.p.unaliased) for t in named)
            for each, asks in product(all_given, all_wanted):
                self.give(each, asks, user, n, twin=True, possible=possible)
            return
        interface, wanted = wanted, self.p.underlying(wanted) if self._asks(wanted) else None
        if not isinstance(given, TypeRef) or given == wanted or not isinstance(wanted, (TypeRef, InterfaceOf)):
            return
        via = interface.written.lstrip(".") if isinstance(interface, TypeRef) else "interface"
        for name, signature in self.p.method_set(wanted).items():
            hidden_in = self.p.package_of_hidden(wanted, name)
            offered, asked = self.w.meant(given, name, of_package=hidden_in), self.w.meant(wanted, name)
            own = {method for method, _sure, _twin in offered}
            itself = None if asked else self.p.type_node(given.pkg, given.name)
            is_refused = bool(asked or itself) and not (twin or possible) and self.p.lacks(given, name, signature, self.w.gf, hidden_in)
            lacks = {"lacks": given.name.partition("#")[0], "lacks_of": given.pkg} if is_refused else {}
            if itself and is_refused:
                self.w.method_reference(user, itself, 1.0, n, kind=EdgeType.USES_TYPE, via_interface=via, asks_for=name, **lacks)
            for method, sure, _twin in [*offered, *asked] if offered != asked else ():
                if (user, method, n.start_byte) not in self._done:
                    self._done.add((user, method, n.start_byte))
                    same = sure and (not twin or any(method == m for m, _sure, _twin in asked))
                    # which method of the value it is, is worked out; that the place needs the interface as it is, stands there
                    kind, most = (EdgeType.REFERENCES, 0.8) if method in own else (EdgeType.USES_TYPE, 1.0)
                    certain, twin_of = most if same and not possible else 0.5, {} if same else {"build_twin": True}
                    self.w.method_reference(
                        user, method, certain, n, kind=kind, via_interface=via, **twin_of, **({} if method in own else lacks)
                    )

    def _compared(self, a: GoType | None, b: GoType | None, user: str, n) -> None:
        """One of two compared values must be assignable to the type of the other (Go spec, "Comparison operators")."""
        for given, wanted in (a, b), (b, a):
            interface = self.p.underlying(wanted) if self._asks(wanted) else None
            if given is not None and isinstance(interface, (TypeRef, InterfaceOf)):
                asked = self.p.method_set(interface)
                is_a_type = isinstance(given, TypeRef) and self.p.is_type(given) and not self.p.may_be_an_interface(given)
                if is_a_type or all(self.p.member_type(given, name, self.w.gf) is not None for name in asked):
                    return self.give(given, wanted, user, n)

    def _asks(self, t: GoType | None) -> bool:
        """Whether a type is an interface whose methods are known, in one build at least."""
        if t is None:
            return False
        made_of = self.p.underlying(t)
        each = in_each_build(t, self.p.underlying) if isinstance(made_of, EitherOf) else (made_of,)
        return any(one == ERROR or self.p.is_interface(one) for one in each)

    def _values(self, exprs: list, wanted: Sequence[GoType | None], user: str) -> None:
        """Values given to places of the wanted types; one call may give them all."""
        if not any(self._asks(t) for t in wanted):
            return
        if len(exprs) == len(wanted):
            for expr, t in zip(exprs, wanted, strict=True):
                if self._asks(t):
                    self.give(self.w.infer(expr), t, user, expr)
        elif len(exprs) == 1:
            for given, t in zip(self.w.infer_all(exprs[0]), wanted, strict=False):
                self.give(given, t, user, exprs[0])

    def _return(self, n, user: str) -> None:
        if self._results:
            self._values(_items(n.named_children[0]) if n.named_children else [], self._results[-1], user)

    def _assignment(self, n, user: str) -> None:
        self._values(_items(n.child_by_field_name("right")), [self.w.infer(e) for e in _items(n.child_by_field_name("left"))], user)

    def _variable(self, n, user: str) -> None:
        if n.child_by_field_name("type") is not None and n.child_by_field_name("value") is not None:
            wanted = self.w.type_of(n.child_by_field_name("type"))
            self._values(_items(n.child_by_field_name("value")), [wanted] * len(n.children_by_field_name("name")), user)

    def _range(self, n, user: str) -> None:
        if any(c.type == "=" for c in n.children):
            for given, name in zip(self.w.ranged(n), _items(n.child_by_field_name("left")), strict=False):
                self.give(given, self.w.infer(name), user, n)

    def _received(self, n, user: str) -> None:
        if any(c.type == "=" for c in n.children):
            self.give(self.w.infer(n.child_by_field_name("right")), self.w.infer(_items(n.child_by_field_name("left"))[0]), user, n)

    def _index(self, n, user: str) -> None:
        over = self.p.underlying(self.w.infer(n.child_by_field_name("operand")))
        if isinstance(over, ListOf):
            self._values([n.child_by_field_name("index")], [over.key], user)

    def _comparison(self, n, user: str) -> None:
        if n.child_by_field_name("operator").type in ("==", "!="):
            right = self.w.infer(n.child_by_field_name("right"))
            if right is not None:
                self._compared(self.w.infer(n.child_by_field_name("left")), right, user, n)

    def _case(self, n, user: str) -> None:
        switched = n.parent.child_by_field_name("value")
        for value in _items(n.child_by_field_name("value")) if switched is not None else ():
            self._compared(self.w.infer(value), self.w.infer(switched), user, value)

    def _instance(self, n, user: str) -> None:
        """`Cache[*Disk]`: each type argument satisfies its constraint."""
        t = self.w.type_of(n)
        if isinstance(t, TypeRef):
            for given, bound in zip(t.args, self.p.bounds(t), strict=False):
                self.give(given, substitute(bound, t.args, t.keys), user, n)  # `[T any, M Maker[T]]`: a maker of this T

    def _send(self, n, user: str) -> None:
        channel = self.p.underlying(self.w.infer(n.child_by_field_name("channel")))
        if isinstance(channel, ListOf):
            self._values([n.child_by_field_name("value")], [channel.elem], user)

    def _assertion(self, n, user: str) -> None:
        self.asserted(self.w.type_of(n.child_by_field_name("type")), self.w.infer(n.child_by_field_name("operand")), user, n)

    def asserted(self, to: GoType | None, operand: GoType | None, user: str, n) -> None:
        """``x.(T)``, or a case of a type switch. A type has to have the methods of x's interface; an interface or a type parameter asks for
        nothing, as something in x may have the methods of both (Go spec, "Type assertions")."""
        named, to = to, self.p.unaliased(to)
        if isinstance(to, EitherOf):
            for each in in_each_build(named, self.p.unaliased):
                self.asserted(each, operand, user, n)
        elif to == ERROR or self.p.is_interface(to):
            self._shared(to, operand, user, n)
        elif isinstance(to, TypeRef) and to.pkg != TYPE_PARAMETER:
            unknown = self.p.may_be_an_interface(to)
            if unknown or self.p.is_type(to):  # `case nil` names no type
                self.give(to, operand, user, n, possible=unknown)

    def _shared(self, a: GoType | None, b: GoType | None, user: str, n) -> None:
        """Two interfaces that one value is to fit: the methods that both ask for need one shape, or no type can have both (``go vet``)."""
        a, b = (self.p.underlying(self.p.unaliased(t)) if t != ERROR else t for t in (a, b))
        if not isinstance(a, (TypeRef, InterfaceOf)) or not isinstance(b, (TypeRef, InterfaceOf)) or a == b or not self._asks(b):
            return
        both = self.p.method_set(a).keys() & self.p.method_set(b).keys()
        for name in sorted(both):
            for asked in (a, b):
                via = asked.written.lstrip(".") if isinstance(asked, TypeRef) else "interface"
                for method, _sure, _twin in self.w.meant(asked, name):
                    if (user, method, n.start_byte) not in self._done:
                        self._done.add((user, method, n.start_byte))
                        self.w.method_reference(user, method, 0.5, n, kind=EdgeType.USES_TYPE, via_interface=via)

    def _literal(self, n, user: str) -> None:
        self._elements(self.w.type_of(n.child_by_field_name("type")), n.child_by_field_name("body"), user)

    def _elements(self, t: GoType | None, body, user: str) -> None:
        """What a composite literal's braces hold; a nested one may leave its type out."""
        self.w.built(t, body, user)
        shape = self.p.underlying(t)
        fields = shape.fields if isinstance(shape, StructOf) else ()
        if not fields and not isinstance(shape, ListOf):
            return
        for i, element in enumerate(_items(body)):
            key, value = element.child_by_field_name("key"), element.child_by_field_name("value")
            if key is not None and isinstance(shape, ListOf):
                self._element(shape.key, key, user)
            if fields:
                wanted = dict(fields).get(text(key, self.w.src)) if key is not None else fields[i][1] if i < len(fields) else None
            else:
                wanted = shape.elem if isinstance(shape, ListOf) else None
            self._element(wanted, value if key is not None else element, user)

    def _element(self, wanted: GoType | None, element, user: str) -> None:
        inner = element.named_children[0] if element is not None and element.named_children else None
        if inner is not None and inner.type == "literal_value":
            self._elements(wanted, inner, user)
        elif inner is not None:
            self._values([inner], [wanted], user)

    def _call(self, n, user: str) -> None:
        fn, args, written = (
            n.child_by_field_name("function"),
            _items(n.child_by_field_name("arguments")),
            n.child_by_field_name("type_arguments"),
        )
        if fn is None or not (args or written):
            return
        converted = self.w.conversion(fn)
        if converted is not None:
            for value in args:
                self.w.uses.converted(value, converted[0], user)
            return self._values(args, converted, user)
        if fn.type == "identifier" and self.w.is_builtin(fn):
            name = text(fn, self.w.src)
            if name == "new" and args and args[0].type != "pointer_type":  # ``new(*Leaf)``: room for a pointer, and no Leaf
                self.w.built(self.w.type_of(args[0]), n, user)
            first = self.p.underlying(self.w.infer(args[0])) if name in ("append", "delete") and args else None
            if isinstance(first, ListOf):
                each = [value for value in args[1:] if value.type != "variadic_argument"]  # `append(all, more...)` takes a list as it is
                self._values(each, [first.elem if name == "append" else first.key] * len(each), user)
            return
        if (of_list := self.w.out_of_a_list(n)) is not None:
            return self._arguments(of_list, args, [], user)
        types = _items(written)
        called = self.p.underlying(self.w.infer(fn.child_by_field_name("operand") if fn.type == "index_expression" else fn))
        if fn.type == "index_expression":
            types = [fn.child_by_field_name("index")] if isinstance(called, FuncOf) else []
            called = called if isinstance(called, FuncOf) else self.p.underlying(self.w.infer(fn))
        self._arguments(called, args, types, user)

    def _generic_call(self, n, user: str) -> None:
        """`f[T](x)`, which reads as a conversion."""
        if (of_list := self.w.out_of_a_list(n)) is not None:
            return self._arguments(of_list, [n.child_by_field_name("operand")], [], user)
        called, written = self.w.called_as_conversion(n), instantiated(n)
        if called is not None and written is not None:
            types = _items(written.child_by_field_name("type_arguments"))
            self._arguments(self.p.underlying(self.w.infer(called)), [n.child_by_field_name("operand")], types, user)
        else:
            value, to = n.child_by_field_name("operand"), self.w.type_of(n.child_by_field_name("type"))
            self.w.uses.converted(value, to, user)
            self._values([value], [to], user)

    def _arguments(self, called: GoType | None, args: list, written: list, user: str) -> None:
        if not isinstance(called, FuncOf):
            return
        chosen = [self.w.type_argument(node) for node in written]
        for node, t, constraint in zip(written, chosen, called.type_params, strict=False):
            self.give(t, constraint, user, node)
        expected = [*chosen, *called.type_params[len(chosen) :]]

        def asked(t: GoType | None) -> GoType | None:
            return expected[t.index] if isinstance(t, ParamOf) and t.index < len(expected) else t

        wanted = [asked(t) for t in called.params]
        spread = bool(args) and args[-1].type == "variadic_argument"
        if called.variadic and wanted and not spread:
            last = called.params[-1]
            given = len(self.w.infer_all(args[0])) if len(args) == 1 else len(args)  # one call may give all the values
            wanted = [*wanted[:-1], *[asked(last.elem) if isinstance(last, ListOf) else None] * max(0, given - len(wanted) + 1)]
        self._values(args, wanted, user)

    PLACES: ClassVar[dict[str, Callable[[Handover, Node, str], None]]] = {
        "return_statement": _return,
        "assignment_statement": _assignment,
        "var_spec": _variable,
        "send_statement": _send,
        "type_assertion_expression": _assertion,
        "composite_literal": _literal,
        "call_expression": _call,
        "type_conversion_expression": _generic_call,
        "range_clause": _range,
        "receive_statement": _received,
        "index_expression": _index,
        "binary_expression": _comparison,
        "expression_case": _case,
        "generic_type": _instance,
    }


def _items(n) -> list:
    return [c for c in n.named_children if c.type != "comment"] if n is not None else []
