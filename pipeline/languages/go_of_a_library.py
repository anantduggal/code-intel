"""Which words of Go code belong to a library, though the project has a symbol of that name as well.

`req.Header.Set(..)` in a project with a method `Context.Header`: whoever asks for the callers of that method finds the word and has to look
at the line, though the build has worked out that `req` is an `http.Request`. So the build notes such words with their file, by the names
that the project itself declares: name -> whose it is, how, and where it stands (:data:`NOTES`).

A word is settled where neither the thing that it names, nor the value on which it stands, nor what a call of it gives back can be a function
of the project. That one can be in the field of a struct does not count: there it has another name, and that is the word. Where one can, there
stand the symbols of the project with it that can be behind it (:func:`with_what_can_run`), and for any other of its name it is settled:

- "fixed": none. A type or a function of a library's package (`http.Header`), a method of a value whose type is a library's struct, and a
  field or a variable of a library whose type can hold no function;
- "interface": a method of a library's interface, or of `error`: the methods of the project with its signature, and what "value" has but
  for other methods and types: `h.ServeHTTP(w, r)` runs the function `ServeHTTP` where `h` is `http.HandlerFunc(ServeHTTP)`;
- "value": a library's field or variable that can hold a function (`req.GetBody()`, `flag.Usage()`, `srv.Handler.ServeHTTP(w, r)`), a
  method of a library's function type, and a function that gives one back (`cmd.HelpFunc()(cmd, args)`): each symbol of the project that can
  be a function or hold one. It can come there in too many ways to tell that none is taken: through an interface, a list, an `any`. Only
  what holds none itself, a field `Body string`, cannot be behind `resp.Body`.

A word whose type is not known is not noted, nor where it is not known that the package is a library's.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping
from typing import TYPE_CHECKING, Any

from code_intel.constants import NodeKind
from pipeline.languages.engine import text
from pipeline.languages.go_types import ERROR, TYPE_PARAMETER, EitherOf, FuncOf, GoType, ListOf, StructOf, TypeRef

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.go import GoPlugin, _CallWalker

#: File node metadata: {name: [[whose, "fixed", "interface" or "value", [[line, column], ...]], ...]}, with the ids of the project's symbols
#: that can run there behind the places, if any can
NOTES = "of_a_library"
NOTED_IN = ".go"  # the files that can have them
Notes = dict[str, list[list[Any]]]
_HELD = {NodeKind.FUNCTION, NodeKind.FIELD, NodeKind.CONSTANT}  # what is a function by its name alone, or can hold one
_AROUND = ("index_expression", "type_instantiation_expression", "generic_type", "parenthesized_expression")  # `far.Get[func()]`, `(x.Get)`
_CALLS = {"call_expression": "function", "type_conversion_expression": "type"}  # the grammar takes `far.Get[Hook](x)` for a conversion
#: The statements that do nothing with the result of a call but to keep it, hand it back or drop it (Go spec, "Statements")
_LEAVES_IT = {
    *("expression_statement", "go_statement", "defer_statement", "return_statement"),
    *("short_var_declaration", "assignment_statement", "var_spec"),
}
_LAST = {"selector_expression": ("operand", "field"), "qualified_type": ("package", "name")}


class OfALibrary:
    """The words of one file, seen by the walker that visits it."""

    def __init__(self, walker: _CallWalker) -> None:
        self.w, self.p = walker, walker.p
        self._found: dict[str, dict[tuple[str, str], set[tuple[int, int]]]] = defaultdict(lambda: defaultdict(set))

    def visit(self, n: Node | None) -> None:
        """``n``: `x.Name`, an expression or a type."""
        if n is None or n.type not in _LAST:
            return
        on, last = (n.child_by_field_name(part) for part in _LAST[n.type])
        name = text(last, self.w.src) if last is not None else ""
        if name not in self.p.own_names or last is None:
            return
        package, _name = self.w._qualified(n)
        if package:
            if self._is_outside(package):
                self._note(package, name, "fixed" if self._is_fixed(package, name, n) else "value", last)
        elif n.type == "selector_expression" and (whose := self._whose(self.w.infer(on), name, n)) is not None:
            self._note(*whose, last)

    def key(self, t: GoType | None, key: Node) -> None:
        """`Header: h` in a literal of the type ``t``."""
        name, t = text(key, self.w.src), self.p.unaliased(t)
        if name in self.p.own_names and isinstance(t, TypeRef) and self._is_outside(t.pkg):
            can = any(can_hold_a_function(self.p, found.type, found.plain) for found in self.p.select(t, name, self.w.gf))
            self._note(f"{t.pkg}.{t.name}", name, "value" if can else "fixed", key)

    def notes(self) -> Notes:
        return {
            name: [[whose, how, [list(at) for at in sorted(places)]] for (whose, how), places in sorted(found.items())]
            for name, found in sorted(self._found.items())
        }

    def _is_fixed(self, path: str, name: str, at: Node) -> bool:
        """Whether nothing can be behind `package.Name` but the library's own, in each package that the import can mean and in each build."""
        for package in path.split("|"):
            known = self.p.package(package, name)
            if known is None or not (
                name in known.types or name in known.func_types or name in known.var_types or name in known.var_values
            ):
                return False
            if name in known.func_types and self._gives_one(at, known.func_types[name]):
                return False
            if (name in known.var_types or name in known.var_values) and can_hold_a_function(self.p, self.p.var_type(package, name)):
                return False
        return True

    def _gives_one(self, called: Node, t: GoType | None) -> bool:
        """Whether `x.name`, a function of a library, is called, and something is done at the same place with a result that can be a function:
        `cmd.HelpFunc()(cmd, args)`, `srv.Handler().ServeHTTP(w, r)`, `for range all.Values()`. Not for an `error`."""
        call = called.parent
        while call is not None and call.type in _AROUND and call.named_children[0] == called:  # `far.Get[func()]()`
            called, call = call, call.parent
        if call is None or call.type not in _CALLS or call.child_by_field_name(_CALLS[call.type]) != called:
            return False
        up = call.parent
        if up is not None and up.type == "expression_list":
            up = up.parent
        if up is None or up.type in _LEAVES_IT:
            return False
        return not isinstance(t, FuncOf) or any(can_hold_a_function(self.p, r, r is None and t.plain, errors=False) for r in t.results)

    def _is_outside(self, package: str) -> bool:
        return package not in ("", TYPE_PARAMETER) and all(map(self.p.is_of_a_library, package.split("|")))

    def _whose(self, t: GoType | None, name: str, at: Node) -> tuple[str, str, str] | None:
        """The type that has the name, the name, and how, for `x.name` with an x of the type ``t``; None where that can be the project's own, or is not known."""
        whose: set[tuple[str, str]] = set()
        for found in self.p.select(t, name, self.w.gf) if t is not None else ():
            of = self._declared_by(self.p.unaliased(found.of), name) if found.node is None else None
            if of is None:
                return None
            ways = (
                [of]
                if of == ERROR or self.p.is_interface(of)
                else [e for e in self.p._embedded_in(of) if self.p._has_from_outside(e, name)]
            )
            if len(ways) > 1 or self.p.may_bring(of, name):
                return None
            for interface in ways:  # its own, or what a struct has from one that it embeds
                how = "value" if self._gives_one(at, found.type) else "interface"
                whose.add((interface.name if interface == ERROR else f"{interface.pkg}.{interface.name}", how))
            if not ways:
                if not found.found:
                    return None
                if found.is_field:
                    can = can_hold_a_function(self.p, found.type, found.plain)
                else:
                    can = can_hold_a_function(self.p, of) or self._gives_one(at, found.type)
                whose.add((f"{of.pkg}.{of.name}", "value" if can else "fixed"))
        if len(whose) != 1:
            return None
        ((whole, how),) = whose
        return whole, name, how

    def _declared_by(self, t: GoType | None, name: str) -> TypeRef | None:
        """The library's type that a value of the type ``t`` has the name from: its own, or one that a type of the project embeds."""
        if not isinstance(t, TypeRef) or t == ERROR or self._is_outside(t.pkg):
            return t if isinstance(t, TypeRef) else None
        if t.pkg == TYPE_PARAMETER or self.w.uses._field(t, name) is not None or self.p.may_bring(t, name):
            return None
        outside = (e for e in self.p._embedded_in(t) if self._is_outside(e.pkg))
        return next((e for e in outside if any(found.found for found in self.p.select(e, name, self.w.gf))), None)

    def _note(self, whose: str, name: str, how: str, at: Node) -> None:
        line, column = self.w.place(at)
        self._found[name][f"{whose}.{name}", how].add((line, column))


def can_hold_a_function(plugin: GoPlugin, t: GoType | None, plain: bool = False, *, errors: bool = True) -> bool:
    """Whether a value of the type can be a function, or have one in it that is reached without another name (`hooks["x"]()`). Of the types
    that Go has (spec, "Types") these are a function, an interface (`http.HandlerFunc(f)` is an `http.Handler`), a list, a map, a channel or a
    pointer of one (the key of a map is never a function), and a struct that embeds one; a type that is not known can be any. ``plain``: it is a type like `int`. ``errors``: whether an `error` can."""
    todo: list[tuple[GoType | None, bool]] = [(t, plain)]
    seen: dict[TypeRef, tuple[object, ...]] = {}  # with its type arguments
    while todo:
        t, plain = todo.pop()
        if plain or (t == ERROR and not errors):
            continue
        if isinstance(t, StructOf):
            todo += [(each, False) for each in t.embedded]  # its methods and its call need no other name
        elif isinstance(t, EitherOf):
            todo += [(each, False) for each in t.types]
        elif isinstance(t, ListOf):
            todo.append((t.elem, t.plain))
        elif isinstance(t, TypeRef) and t != ERROR and t not in seen:
            seen[t] = t.args, t.keys
            todo += [(each, False) for each in plugin.declared_as(t)]
        elif not isinstance(t, TypeRef) or t == ERROR or seen[t] != (t.args, t.keys):
            return True
    return False


def with_what_can_run(
    notes: Collection[Notes],
    of_an_interface: Callable[[TypeRef, str], list[str]],
    can_be_a_value: Callable[[Collection[str]], Mapping[str, list[str]]],
) -> Iterator[Notes]:
    """The notes with the symbols of the project that can run at each place today behind the places. For the notes of all files, also of those
    that an update took over: a method or a field that has nothing to do with a file can come to fit."""
    values = can_be_a_value({name for by_name in notes for name, found in by_name.items() if any(note[1] != "fixed" for note in found)})
    known: dict[str, list[str]] = {}

    def run(name: str, whose: str, how: str) -> list[str]:
        if how != "interface":
            return values[name] if how == "value" else []
        if whose not in known:
            interface, _, method = whose.rpartition(".")
            package, _, type_name = interface.rpartition(".")
            held = (symbol for symbol in values[name] if symbol.rpartition(":")[2] in _HELD)
            known[whose] = sorted({*of_an_interface(TypeRef(package, type_name), method), *held})
        return known[whose]

    for by_name in notes:
        yield {
            name: [[whose, how, places, *([ids] if (ids := run(name, whose, how)) else [])] for whose, how, places, *_ids in found]
            for name, found in by_name.items()
        }
