"""Where Go code hands a value over as an interface: `return &NotFound{}` as an `error`, `serve(store)` for a `Store`.

The place stops compiling when the type no longer has the methods the interface asks for, so it depends on each of them:
a REFERENCES link to the method, and a USES_TYPE link to the interface's own, whose shape it needs and which it does not run, for each
place, with the interface in ``via_interface``. Where the type surely has no such method, which Go refuses, the second link names it in
``lacks``. The places are
those where the language assigns a value to a type (Go spec, "Assignability"), asserts one or satisfies a constraint. An
interface of another module is left out, unless it is the standard library's: its methods cannot be seen.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import product
from typing import TYPE_CHECKING, ClassVar

from code_intel.constants import EdgeType
from pipeline.languages.engine import text
from pipeline.languages.go_parse import Asking, instantiated, settled
from pipeline.languages.go_types import (
    ERROR,
    TYPE_PARAMETER,
    EitherOf,
    FuncOf,
    GoType,
    InterfaceOf,
    ListOf,
    ParamOf,
    Signature,
    StructOf,
    TypeRef,
    in_each_build,
    substitute,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.go import Local, _CallWalker


@dataclass(frozen=True)
class FactoryValue:
    """Possible local factory bodies and the bindings that still justify them."""

    factories: tuple[int, ...]
    bindings: tuple[Local, ...] = ()
    asserted: tuple[TypeRef | InterfaceOf, ...] = ()


class Handover:
    """The handing over in one file, seen by the walker that visits it."""

    def __init__(self, walker: _CallWalker) -> None:
        self.w, self.p = walker, walker.p
        self._results: list[tuple[Node, tuple[GoType | None, ...]]] = []  # innermost function last
        self._return_paths: dict[int, ReturnPaths] = {}
        self._factories: dict[str, int] = {}
        self._receivers: dict[int, list[TypeRef]] = {}
        self._factory_calls: list[tuple[FactoryValue, str, Node, Node]] = []
        self._done: set[tuple[str, str, int]] = set()  # (user, method, the byte where the place begins)

    def visit(self, n, user: str) -> None:
        look = self.PLACES.get(n.type)
        if look is not None:
            look(self, n, user)
        if self.w.scopes.has_factory and n.type in ("identifier", "selector_expression", "index_expression"):
            self._invalidate_written(n)

    def index_factories(self, root: Node) -> None:
        self._factories = {
            text(name, self.w.src): decl.start_byte
            for decl in root.named_children
            if decl.type == "function_declaration" and (name := decl.child_by_field_name("name")) is not None
        }

    def enter(self, function: GoType | None, declaration: Node) -> None:
        self._results.append((declaration, function.results if isinstance(function, FuncOf) else ()))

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
            is_refused = bool(asked) and not (twin or possible) and self.p.lacks(given, name, signature, self.w.gf, hidden_in)
            lacks = {"lacks": given.name.partition("#")[0]} if is_refused else {}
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
                if all(self.p.member_type(given, name, self.w.gf) is not None for name in asked):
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
        if not self._results:
            return
        factory, wanted = self._results[-1]
        values = _items(n.named_children[0]) if n.named_children else []
        self._values(values, wanted, user)
        if len(values) == len(wanted) == 1 and self._asks(wanted[0]):
            value = _unparenthesized(values[0])
            # Ordinary inference erases pointer syntax. Only a proven pointer
            # value may use the full method set during an interface assertion.
            if value is not None and value.type == "unary_expression" and value.children[0].type == "&":
                made = _unparenthesized(value.child_by_field_name("operand"))
                if made is not None and made.type == "composite_literal":
                    receiver = self.w.infer(made)
                    if isinstance(receiver, TypeRef) and self.p.is_type(receiver) and not self.p.is_interface(receiver):
                        site = factory.start_byte
                        paths = self._return_paths.get(site)
                        if paths is None:
                            paths = self._return_paths[site] = ReturnPaths(factory, self.w.src)
                        if paths.can_reach(n):
                            self._receivers.setdefault(site, []).append(receiver)

    @property
    def frame(self) -> int | None:
        return self._results[-1][0].start_byte if self._results else None

    def _invalidate_written(self, node: Node) -> None:
        base = node
        while base is not None and base.type in ("selector_expression", "index_expression"):
            base = _unparenthesized(base.child_by_field_name("operand"))
        if base is None or base.type != "identifier":
            return
        binding = self.w.scopes.get(text(base, self.w.src))
        if binding is not None and (binding.factory_value is not None or binding.factory_fields):
            written, _how = self.w.uses.written(node)
            if written is not None:
                binding.changed = True
            elif binding.factory_fields:
                parent = base.parent
                if parent is None or parent.type != "selector_expression":
                    binding.changed = True
                elif node.type == "selector_expression" and node.child_by_field_name("operand") == base:
                    name = text(node.child_by_field_name("field"), self.w.src)
                    if not any(place.is_field for place in self.p.select(binding.type, name, self.w.gf)):
                        binding.changed = True  # A method value may keep a pointer to the row.

    def range_factories(self, node: Node, item: GoType | None) -> dict[str, tuple[int, ...]] | None:
        """Resolve function-literal values in the fields of an inline struct table."""
        table = node.child_by_field_name("right")
        if table is None or table.type != "composite_literal":
            return None
        shape = self.p.underlying(item, self.w.gf)
        if not isinstance(shape, StructOf):
            return None
        fields = {name for name, t in shape.fields if isinstance(self.p.underlying(t), FuncOf)}
        if not fields:
            return None
        found: dict[str, list[int]] = {}
        for entry in _items(table.child_by_field_name("body")):
            row = _inner(entry.child_by_field_name("value") if entry.type == "keyed_element" else entry)
            if row is None:
                continue
            body = row.child_by_field_name("body") if row.type == "composite_literal" else row
            for name, _wanted, value in _struct_items(shape, _items(body), self.w.src):
                literal = _inner(value)
                if name in fields and literal is not None and literal.type == "func_literal":
                    found.setdefault(name, []).append(literal.start_byte)
        return {name: tuple(values) for name, values in found.items()} or None

    def freeze_factory_value(self, node: Node) -> FactoryValue | None:
        """Read bindings in this activation now. A captured binding can change before the closure runs."""
        value = self._factory_value(node)
        if value is None or any(binding.changed for binding in value.bindings):
            return None
        return replace(value, bindings=tuple(binding for binding in value.bindings if binding.factory_frame != self.frame))

    def _factory_value(self, node: Node | None) -> FactoryValue | None:
        expression = _unparenthesized(node)
        conditions: list[TypeRef | InterfaceOf] = []
        while expression is not None and expression.type == "type_assertion_expression":
            iface = self.p.unaliased(self.w.type_of(expression.child_by_field_name("type")))
            if not isinstance(iface, (TypeRef, InterfaceOf)) or not self._asks(iface):
                return None
            conditions.append(iface)
            expression = _unparenthesized(expression.child_by_field_name("operand"))
        if expression is None:
            return None
        if expression.type == "identifier":
            binding = self.w.scopes.get(text(expression, self.w.src))
            if binding is not None and not binding.changed and (value := binding.factory_value) is not None:
                return replace(value, bindings=(*value.bindings, binding), asserted=(*value.asserted, *conditions))
        if expression.type != "call_expression":
            return None
        function = _unparenthesized(expression.child_by_field_name("function"))
        if function is None:
            return None
        asserted = tuple(conditions)
        if function.type == "identifier":
            name = text(function, self.w.src)
            factory = self._factories.get(name)
            if factory is not None and self.w.scopes.get(name) is None and self.w.gf.home(name) == self.w.pkg.import_path:
                return FactoryValue((factory,), asserted=asserted)
        if function.type == "func_literal":
            return FactoryValue((function.start_byte,), asserted=asserted)
        if function.type == "selector_expression":
            operand = _unparenthesized(function.child_by_field_name("operand"))
            field = function.child_by_field_name("field")
            if operand is not None and operand.type == "identifier" and field is not None:
                binding = self.w.scopes.get(text(operand, self.w.src))
                if binding is not None and not binding.changed and binding.factory_fields:
                    if factories := binding.factory_fields.get(text(field, self.w.src)):
                        return FactoryValue(factories, (binding,), asserted)
        return None

    def factory_call(self, operand: Node, caller: str, member: Node, call: Node) -> None:
        # Factory bodies may occur later in the file, and a captured binding
        # may be assigned later than the appearance of the closure's call.
        if (value := self.freeze_factory_value(operand)) is not None and value.asserted:
            self._factory_calls.append((value, caller, member, call))

    def link_factory_calls(self) -> None:
        for value, caller, member, call in self._factory_calls:
            if any(binding.changed for binding in value.bindings):
                continue
            name = text(member, self.w.src)
            asks = self._asserted_methods(value.asserted)
            if asks is None or name not in asks:
                continue
            candidates = dict.fromkeys(receiver for site in value.factories for receiver in self._receivers.get(site, ()))
            there = tuple(place for iface in value.asserted for place in self.p._there(iface))
            if self.w.gf.condition:
                there += ((0, (self.w.gf.condition,)),)
            for receiver in candidates:
                if any(
                    self.p.package_of_hidden(iface, method) not in ("", receiver.pkg)
                    for iface in value.asserted
                    for method in asks
                    if not method[0].isupper()
                ):
                    continue
                if methods := self.p._in_one_build(receiver, asks, (*self.p._there(receiver), *there)):
                    for target in methods[name]:
                        self.w._link(caller, target, "receiver_method", 0.5, call, member)

    def _asserted_methods(self, interfaces: tuple[TypeRef | InterfaceOf, ...]) -> dict[str, Signature] | None:
        asked: dict[str, Signature] = {}
        for iface in interfaces:
            for method, signature in self.p.method_set(iface).items():
                if asked.setdefault(method, signature) != signature:
                    return None
        return asked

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
        elements = _items(body)
        if isinstance(shape, StructOf):
            if positional_elements(elements):
                self.w.positional_struct(t, body, user)
            if shape.fields:
                for _name, wanted, value in _struct_items(shape, elements, self.w.src):
                    self._element(wanted, value, user)
        elif isinstance(shape, ListOf):
            for element in elements:
                key = element.child_by_field_name("key")
                if key is not None:
                    self._element(shape.key, key, user)
                value = element.child_by_field_name("value") if key is not None else element
                self._element(shape.elem, value, user)

    def _element(self, wanted: GoType | None, element, user: str) -> None:
        inner = _inner(element)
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
        if fn is not None and fn.type == "selector_expression":
            self._invalidate_written(fn)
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


_SEQUENCES = frozenset({"block", "statement_list", "expression_case", "type_case", "communication_case", "default_case"})
_JUMPS = frozenset({"return_statement", "break_statement", "continue_statement", "goto_statement", "fallthrough_statement"})
_FUNCTIONS = frozenset({"function_declaration", "method_declaration", "func_literal"})


class ReturnPaths:
    """Exclude returns that a preceding terminating statement makes unreachable."""

    def __init__(self, function: Node, source: bytes) -> None:
        self.function = function
        self.source = source
        self._targets: set[str] | None = None
        self._ends: dict[Node, bool] = {}
        self._reached: dict[Node, bool] = {}
        self._blocked: dict[Node, bool] = {}

    def _jump_targets(self) -> set[str]:
        targets: set[str] = set()
        pending = list(self.function.named_children)
        while pending:
            node = pending.pop()
            if node.type == "goto_statement":
                targets.add(self._label(node))
            elif node.type not in _FUNCTIONS:
                pending.extend(node.named_children)
        return targets

    def _label(self, node: Node) -> str:
        label = node.child_by_field_name("label")
        if label is None and node.named_children:
            label = node.named_children[0]
        return text(label, self.source)

    def _entry(self, node: Node) -> bool:
        if node.type != "labeled_statement":
            return False
        if self._targets is None:
            self._targets = self._jump_targets()
        return self._label(node) in self._targets

    def can_reach(self, statement: Node) -> bool:
        node = statement
        path: list[Node] = []
        reached = True
        while node not in self._reached:
            path.append(node)
            parent = node.parent
            if parent is None or parent == self.function or self._entry(parent):
                break
            if parent.type in _SEQUENCES:
                if node not in self._blocked:
                    self._scan(parent)
                if self._blocked[node]:
                    reached = False
                    break
            node = parent
        else:
            reached = self._reached[node]
        for place in path:
            self._reached[place] = reached
        return reached

    def _scan(self, sequence: Node) -> None:
        """A jump into a label bypasses earlier exits, but not an exit in the label itself."""
        blocked = False
        for child in sequence.named_children:
            self._blocked[child] = blocked
            if not blocked or self._entry(child):
                blocked = settled(self._ends_at(child))

    def _ends_at(self, node: Node) -> Asking[bool]:
        if node in self._ends:
            return self._ends[node]
        if node.type in _JUMPS:
            result = True
        elif node.type in _SEQUENCES:
            result = False
            for statement in node.named_children:
                if not result or self._entry(statement):
                    result = yield self._ends_at(statement)
        elif node.type == "labeled_statement" and len(node.named_children) > 1:
            result = yield self._ends_at(node.named_children[-1])
        elif node.type == "if_statement":
            consequence = node.child_by_field_name("consequence")
            alternative = node.child_by_field_name("alternative")
            result = (
                consequence is not None
                and alternative is not None
                and (yield self._ends_at(consequence))
                and (yield self._ends_at(alternative))
            )
        else:
            result = False
        self._ends[node] = result
        return result


def _struct_items(shape: StructOf, elements: Iterable[Node], source: bytes) -> Iterator[tuple[str, GoType | None, Node | None]]:
    fields = dict(shape.fields)
    for index, element in enumerate(elements):
        key = element.child_by_field_name("key")
        if key is not None:
            name = text(key, source)
            yield name, fields.get(name), element.child_by_field_name("value")
        elif index < len(shape.fields):
            name, wanted = shape.fields[index]
            yield name, wanted, element


def _inner(node: Node | None) -> Node | None:
    return node.named_children[0] if node is not None and node.named_children else None


def _unparenthesized(node: Node | None) -> Node | None:
    while node is not None and node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    return node


def _items(n) -> list:
    return [c for c in n.named_children if c.type != "comment"] if n is not None else []


def positional_elements(elements: list) -> bool:
    return bool(elements) and all(element.type == "literal_element" for element in elements)


def positional_count(body) -> int | None:
    """The number of unnamed values in a nonempty, entirely positional composite literal."""
    elements = _items(body)
    return len(elements) if positional_elements(elements) else None
