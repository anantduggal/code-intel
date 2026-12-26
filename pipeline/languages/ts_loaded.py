"""A component that is loaded when it is shown: ``const Editor = lazy(() => import("./editor"))``, and then ``<Editor />``.

The tag shows what the function gives that the call gets: the default export of a module, ``import("./editor")``, or one of its other
names, ``import("./editor").then((all) => all.Editor)``. Whoever asks who shows that component has to find the tag. For a call that is
documented to show what its function loads (:data:`SHOWS_WHAT_IT_LOADS`) that is certain, for any other it may be so: ``retried(() =>
import("./editor"))`` of the project. A call of such a constant, ``load()``, shows nothing.
"""

from __future__ import annotations

import weakref
from collections.abc import Iterator
from typing import TYPE_CHECKING, NamedTuple

from tree_sitter import Node

from code_intel.constants import MAY_RUN
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_scopes import member_key, parameters
from pipeline.ts_shown import may_have_a_type, returned_by, shows_what_it_loads

if TYPE_CHECKING:
    from pipeline.languages.ts_calls import Module, TsCallTracer, _Walker

SHOWS_WHAT_IT_LOADS = frozenset(
    {
        ("react", "lazy"),  # https://react.dev/reference/react/lazy
        ("next/dynamic", "default"),  # https://nextjs.org/docs/app/guides/lazy-loading
        ("vue", "defineAsyncComponent"),  # https://vuejs.org/guide/components/async
        ("@loadable/component", "default"),  # https://loadable-components.com/docs/api-loadable-component
        ("@loadable/component", "lazy"),
    }
)
# The option of a call that picks what is shown out of the loaded module, ``loadable(load, { resolveComponent: (all) => all.Editor })``.
PICKS_WITH = {how: "resolveComponent" for how in SHOWS_WHAT_IT_LOADS if how[0] == "@loadable/component"}
SHOWS_WHAT_IT_GETS = frozenset({("react", "memo")})  # ``memo(lazy(...))``: https://react.dev/reference/react/memo
SHOWS_ITS_FIRST_ARGUMENT = frozenset({("react", "createElement"), ("vue", "h")})  # as a tag does: ``createElement(Editor, { a: 1 })``
_SHOWS_BY_A_CALL = frozenset(package for package, _ in SHOWS_ITS_FIRST_ARGUMENT)
_MAX_STEPS = 6  # calls and names from one to the next
_FAILED = {"then": 1, "catch": 0}  # of a promise: which argument is the function that gives something else when it failed


class _Given(NamedTuple):
    """What a loader gives: a module, or what it exports by a name."""

    module: Module
    name: str = ""


class _All(NamedTuple):
    """What ``Promise.all([import("./editor"), wait(300)])`` gives: a list, each part of which can be one of several."""

    parts: tuple[list[_Given | _All | None], ...]


_What = _Given | _All | None  # None for what cannot be followed


class LoadedWhenShown:
    """Follows the constant that a tag names to the component that it loads."""

    def __init__(self, tracer: TsCallTracer) -> None:
        self.tr: TsCallTracer = weakref.proxy(tracer)  # its owner, see Requests

    def by(self, walker: _Walker, name: Node) -> dict[str, float]:
        """The components that a tag of this name shows, by symbol, each with how sure that is."""
        at = self.tr.requests.declared(walker.m, name)
        return self._shown_by(type(walker)(self.tr, at[0]), at[1], 0) if at is not None else {}

    def shows_its_first_argument(self, walker: _Walker, call: Node, function: Node) -> bool:
        """Whether a call shows what it is given first, as a tag does. The first name of its *function* answers for most calls of a file."""
        begins = self.tr.requests.begins_with(walker, function)
        if begins is None or (begins and begins not in _SHOWS_BY_A_CALL):
            return False
        package, way = walker.origin(call) or ("", "")
        return (package, way.removeprefix("default.")) in SHOWS_ITS_FIRST_ARGUMENT

    def _shown_by(self, there: _Walker, value: Node | None, steps: int) -> dict[str, float]:
        value = unwrap_expression(value)
        if value is not None and value.type == "ternary_expression":
            ends = (self._shown_by(there, value.child_by_field_name(end), steps + 1) for end in ("consequence", "alternative"))
            return {symbol: MAY_RUN for end in ends for symbol in end}
        if value is None or value.type != "call_expression" or steps > _MAX_STEPS:
            return {}
        package, way = there.origin(value) or ("", "")
        how = (package, way.removeprefix("default."))
        if how in SHOWS_WHAT_IT_GETS:
            arguments = value.child_by_field_name("arguments")
            return (
                self._shown_by(there, next((c for c in arguments.named_children if c.type != "comment"), None), steps + 1)
                if arguments
                else {}
            )
        given = [each for m, function in self._loaders(there, value) for each in self._given_by(there, m, function, 0)]
        if how in PICKS_WITH:
            given = self._picked(there, value, PICKS_WITH[how], given)
        shown: dict[str, float] = {}
        for each in given:
            shown |= self._component(there, each, steps) if isinstance(each, _Given) else {}
        is_sure = how in SHOWS_WHAT_IT_LOADS and len(shown) == 1 and None not in given
        return {symbol: sure if is_sure else MAY_RUN for symbol, sure in shown.items()}

    def _component(self, there: _Walker, given: _Given, steps: int) -> dict[str, float]:
        """What a module exports by this name, or what that loads in its turn: ``export default lazy(...)``."""
        bound = self.tr.resolve_export(given.module, given.name or "default")
        symbol = there.node_of(bound)[0]
        if symbol is not None or bound is None or bound[0] != "local":
            return {symbol: 1.0} if symbol is not None else {}
        return self._shown_by(type(there)(self.tr, bound[1]), bound[1].variables.get(bound[2], (None, None))[1], steps + 1)

    def _functions(self, walker: _Walker, value: Node) -> list[tuple[Module, Node | None]]:
        """The functions that a value can be where it is read, None for one that cannot be followed: ``let load = a; if (beta) load = b``.
        Nothing for what is no function."""
        ways = self.tr.requests.ways({}, walker.m, value) if value.type in ("identifier", "member_expression") else None
        found: list[tuple[Module, Node | None]] = []
        for way in ways if ways is not None else [(walker.m, value)]:
            there = walker if way is None or way[0] is walker.m else type(walker)(self.tr, way[0])
            functions = [(m, f) for m, f in there.given_functions(way[1]) if f is not None] if way is not None else []
            found += functions or ([(walker.m, None)] if ways is not None else [])
        return found if any(f is not None for _, f in found) else []

    def _loaders(self, walker: _Walker, call: Node) -> list[tuple[Module, Node | None]]:
        """The function that a call gets to load with: its first one, or ``loader`` of an object in front, ``{ loader: () => import(...) }``."""
        arguments = call.child_by_field_name("arguments")
        for number, argument in enumerate(c for c in arguments.named_children if c.type != "comment") if arguments is not None else ():
            value: Node | None = argument
            if argument.type == "object":
                parts = {member_key(p.child_by_field_name("key") or p.child_by_field_name("name")): p for p in argument.named_children}
                loader = parts.get("loader") if number == 0 else None
                value = loader.child_by_field_name("value") if loader is not None and loader.type == "pair" else loader
            if value is not None and value.type == "method_definition":
                return [(walker.m, value)]
            if value is not None and (functions := self._functions(walker, value)):
                return functions
        return []

    def _picked(self, there: _Walker, call: Node, option: str, given: list[_What]) -> list[_What]:
        """What such an *option* of the call picks of what it loads, that itself without the option, and None beside it where nobody can tell
        whether there is one: ``loadable(load, options)``."""
        arguments = call.child_by_field_name("arguments")
        options = [c for c in arguments.named_children if c.type != "comment"][1:2] if arguments is not None else []
        if not options:
            return given
        if options[0].type != "object" or any(part.type == "spread_element" for part in options[0].named_children):
            return [*given, None]
        parts = {member_key(p.child_by_field_name("key") or p.child_by_field_name("name") or p): p for p in options[0].named_children}
        if (picks := parts.get(option)) is None:
            return given
        by = picks.child_by_field_name("value") or picks
        functions = [(there.m, picks)] if picks.type == "method_definition" else self._functions(there, by)
        return [each for m, f in functions for each in self._given_by(there, m, f, 0, self._names(f, given))] or [None]

    def _given_by(
        self, walker: _Walker, m: Module, function: Node | None, steps: int, known: dict[str, list[_What]] | None = None
    ) -> list[_What]:
        """What a function returns. Of a body behind a written type others see only what it loads: an update would not know of the rest."""
        if function is None or (function.child_by_field_name("return_type") is not None and not shows_what_it_loads(function)):
            return [None]
        gives = [value for value in returned_by(function) if may_have_a_type(value)]  # ``null`` shows nothing
        return [each for value in gives for each in self._given(walker, m, value, steps + 1, known or {})]

    def _given(self, walker: _Walker, m: Module, value: Node | None, steps: int, known: dict[str, list[_What]]) -> list[_What]:
        """What an expression in a loader gives, None for what cannot be followed. *known*: what the names of a callback stand for."""
        value = unwrap_expression(value)
        while value is not None and value.type == "await_expression":
            value = unwrap_expression(value.named_children[0])
        if value is None or steps > _MAX_STEPS:
            return [None]
        if value.type == "ternary_expression":
            ends = (value.child_by_field_name(end) for end in ("consequence", "alternative"))
            return [each for end in ends for each in self._given(walker, m, end, steps + 1, known)]
        if value.type == "object":  # ``{ default: all.Editor }``: a module as ``lazy`` asks for it
            pairs = (p for p in value.named_children if p.type == "pair" and member_key(p.child_by_field_name("key")) == "default")
            return [each for p in pairs for each in self._given(walker, m, p.child_by_field_name("value"), steps + 1, known)] or [None]
        if value.type == "member_expression":
            name = member_key(value.child_by_field_name("property"))
            return [self._part(each, name) for each in self._given(walker, m, value.child_by_field_name("object"), steps + 1, known)]
        if value.type == "identifier":
            return known.get(member_key(value)) or self._named(walker, m, value, steps, known)
        return self._called(walker, m, value, steps, known) if value.type == "call_expression" else [None]

    @staticmethod
    def _part(given: _What, name: str) -> _What:
        return _Given(given.module, name) if isinstance(given, _Given) and not given.name else None

    def _called(self, walker: _Walker, m: Module, call: Node, steps: int, known: dict[str, list[_What]]) -> list[_What]:
        called, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
        given = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
        if called is None:
            return [None]
        if called.type == "import":
            module = (
                self.tr.target(m, member_key(given[0]).strip("'\"`"), "import")
                if given and given[0].type in ("string", "template_string")
                else None
            )
            return [_Given(module)] if module is not None else [None]
        how = member_key(called.child_by_field_name("property")) if called.type == "member_expression" else ""
        if how == "all" and member_key(called.child_by_field_name("object")) == "Promise" and given and given[0].type == "array":
            parts = [c for c in given[0].named_children if c.type != "comment"]
            return [_All(tuple(self._given(walker, m, part, steps + 1, known) for part in parts))]
        there = type(walker)(self.tr, m)
        if (how == "then" and given) or how in ("catch", "finally"):
            found = before = self._given(walker, m, called.child_by_field_name("object"), steps + 1, known)
            if how == "then":
                named = [(at, f, known | self._names(f, before)) for at, f in self._functions(there, given[0])]
                found = [each for at, f, names in named for each in self._given_by(walker, at, f, steps, names)] or [None]
            failed = given[_FAILED[how] : _FAILED[how] + 1] if how in _FAILED else []  # one that throws again gives nothing
            for at, f in (one for by in failed for one in self._functions(there, by) or [(m, None)]):
                found = [*found, *self._given_by(walker, at, f, steps, known)]
            return found
        # ``retried(() => import("./editor"))`` in the loader itself
        inner = [each for at, f in self._loaders(there, call) for each in self._given_by(walker, at, f, steps + 1, known)]
        return [*inner, None] if any(inner) else [None]

    def _names(self, function: Node | None, given: list[_What]) -> dict[str, list[_What]]:
        """The names of a callback's first parameter: ``(all) => ...``, ``({ Editor }) => ...``."""
        first = next(iter(parameters(function)), None) if function is not None else None
        pattern = first.child_by_field_name("pattern") or first if first is not None else None
        return dict(self._bound(pattern, given)) if pattern is not None else {}

    def _bound(self, pattern: Node, given: list[_What]) -> Iterator[tuple[str, list[_What]]]:
        if pattern.type == "identifier":
            yield member_key(pattern), given
        number = 0
        for part in pattern.children if pattern.type == "array_pattern" else ():
            number += part.type == ","  # ``[, second]``
            if part.is_named and part.type != "comment":
                lists = [each.parts[number] if isinstance(each, _All) and number < len(each.parts) else [None] for each in given]
                yield from self._bound(part, [one for each in lists for one in each])
        for part in pattern.named_children if pattern.type == "object_pattern" else ():
            key, name = part.child_by_field_name("key") or part, part.child_by_field_name("value") or part
            if name.type in ("identifier", "shorthand_property_identifier_pattern"):
                yield member_key(name), [self._part(each, member_key(key)) for each in given]

    def _named(self, walker: _Walker, m: Module, name: Node, steps: int, known: dict[str, list[_What]]) -> list[_What]:
        """What a variable of the loader holds where it is read: ``const { Editor } = await import("./editor")``."""
        scope, found = self.tr.scope_of(m, name), list[_What]()
        held = self.tr.variable(m, member_key(name), scope).at(name) if scope is not None else None
        for each in sorted(held or (), key=lambda one: one.node.start_byte if one.node is not None else -1):
            if each.how == "set":
                found += self._given(walker, m, each.node, steps + 1, known)
            elif each.how == "declared" and each.node is not None and each.node.type == "variable_declarator":
                given = self._given(walker, m, each.node.child_by_field_name("value"), steps + 1, known)
                pattern = each.node.child_by_field_name("name")
                found += dict(self._bound(pattern, given)).get(member_key(name), [None]) if pattern is not None else [None]
            else:
                found.append(None)
        return found or [None]
