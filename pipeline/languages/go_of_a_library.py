"""Which words of Go code belong to a library, though the project has a symbol of that name as well.

`req.Header.Set(..)` in a project with a method `Context.Header`: whoever asks for the callers of that method finds the word and has to look
at the line, though the build has worked out that `req` is an `http.Request`. So the build notes such words with their file, by the names
that the project itself declares: name -> whose it is, how, and where it stands (:data:`NOTES`).

A word is noted only where no code of the project can run there or be meant:

- "fixed": a type or a function of a library's package (`http.Header`), a method of a value whose type is a library's concrete one, and a
  field or a variable of a library whose type cannot hold a function;
- "interface": a method of a library's interface, or of `error`: with it stand the methods of the project that can run there, those with its
  signature (:func:`with_what_can_run`). For any other symbol of that name the word is settled.

A library's field or variable that can hold a function is not noted (`req.GetBody()`, `flag.Usage()`): what runs there can be one of the
project, and it can come there in too many ways to tell that none is taken (through an interface, a list, an `any`). Nor is a word whose
type is not known, or where it is not known that the package is a library's.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, Any

from pipeline.languages.engine import text
from pipeline.languages.go_types import ERROR, TYPE_PARAMETER, EitherOf, FuncOf, GoType, ListOf, ParamOf, TypeRef

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.go import _CallWalker

#: File node metadata: {name: [[whose, "fixed" or "interface", [[line, column], ...]], ...]}, for "interface" with the ids
#: of the methods that can run there behind the places, if any can
NOTES = "of_a_library"
NOTED_IN = ".go"  # the files that can have them
Notes = dict[str, list[list[Any]]]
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
            if self._is_outside(package) and self._is_fixed(package, name):
                self._note(package, name, "fixed", last)
        elif n.type == "selector_expression" and (whose := self._whose(self.w.infer(on), name)) is not None:
            self._note(*whose, last)

    def key(self, t: GoType | None, key: Node) -> None:
        """`Header: h` in a literal of the type ``t``."""
        name, t = text(key, self.w.src), self.p.unaliased(t)
        if name in self.p.own_names and isinstance(t, TypeRef) and self._is_outside(t.pkg):
            if not any(self._can_hold(found.type, found.plain) for found in self.p.select(t, name, self.w.gf)):
                self._note(f"{t.pkg}.{t.name}", name, "fixed", key)

    def notes(self) -> Notes:
        return {
            name: [[whose, how, [list(at) for at in sorted(places)]] for (whose, how), places in sorted(found.items())]
            for name, found in sorted(self._found.items())
        }

    def _is_fixed(self, package: str, name: str) -> bool:
        """Whether it is known to be a type, a function or a variable that holds none, in each package that the import can mean."""
        known = [(path, self.p.package(path, name)) for path in package.split("|")]
        return all(
            each is not None and (name in each.types or name in each.funcs or not self._can_hold(self.p.var_type(path, name)))
            for path, each in known
        )

    def _can_hold(self, t: GoType | None, plain: bool = False) -> bool:
        """Whether a field or a variable of the type can hold a function that is called by its name, itself or in a list (`hooks["x"]()`). An
        interface can hold one, too, but nobody can call that by the name. ``plain``: it is a type of Go itself."""
        todo, seen = [(t, plain)], set[TypeRef]()
        while todo:
            t, plain = todo.pop()
            if plain or t in seen:
                continue
            if isinstance(t, TypeRef):
                seen.add(t)
            made_of = self.p.underlying(t)
            if isinstance(made_of, EitherOf):
                todo += [(each, False) for each in made_of.types]
            elif isinstance(made_of, ListOf):
                todo.append((made_of.elem, made_of.plain))
            elif made_of is None or isinstance(made_of, (FuncOf, ParamOf)):
                return True
            elif isinstance(made_of, TypeRef) and made_of.pkg != "" and not self.p._is_known(made_of):
                return True
        return False

    def _is_outside(self, package: str) -> bool:
        return package not in ("", TYPE_PARAMETER) and all(map(self.p.is_of_a_library, package.split("|")))

    def _whose(self, t: GoType | None, name: str) -> tuple[str, str, str] | None:
        """The type that has the name, the name, and how; None where that can be the project's own, or is not known."""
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
                whose.add((interface.name if interface == ERROR else f"{interface.pkg}.{interface.name}", "interface"))
            if not ways:
                if (found.is_field or not found.found) and self._can_hold(found.type, found.plain):
                    return None
                whose.add((f"{of.pkg}.{of.name}", "fixed"))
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


def with_what_can_run(notes: Iterable[Notes], of_an_interface: Callable[[TypeRef, str], list[str]]) -> Iterator[Notes]:
    """The notes with the methods of the project that can run at each interface's method today behind its places. For the notes of all files,
    also of those that an update took over: a method that has nothing to do with a file can come to fit."""
    known: dict[str, list[list[str]]] = {}

    def run(whose: str) -> list[list[str]]:
        if whose not in known:
            interface, _, method = whose.rpartition(".")
            package, _, name = interface.rpartition(".")
            found = sorted(of_an_interface(TypeRef(package, name), method))
            known[whose] = [found] if found else []
        return known[whose]

    for by_name in notes:
        yield {name: [[*note[:3], *(run(note[0]) if note[1] == "interface" else ())] for note in found] for name, found in by_name.items()}
