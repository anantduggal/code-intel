"""Where a TypeScript or JavaScript file still uses a name that another file no longer has.

A name is followed through the imports and re-exports that bring it, with ``require`` and ``module.exports`` too, until a file defines it.
Where an import that is not relative leads (an alias of the project's configuration, a package of the repository), the graph says. A
property of an object is not followed: such a use is unclear. So is a name that ``require`` brings and nothing gives any more: a module
can set what it exports in ways that no text shows.
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from functools import cache, partial
from pathlib import PurePosixPath
from typing import Any, Literal

from code_intel.constants import NodeKind
from code_intel.models import Node
from code_intel.review.checks import qual_of
from pipeline.languages.of_file import as_text_says, suffix
from pipeline.languages.ts_builtins import SAME_MEMBERS
from pipeline.ts_components import COMPONENT_EXTENSIONS
from pipeline.ts_file_walker import _TS_EXTENSIONS, _is_declaration
from pipeline.ts_modules import relative_import
from pipeline.ts_parser import parse_file
from pipeline.ts_scopes import FUNCTIONS, binder, is_rebound, parameters, pattern_names

Answer = Literal["broken", "unclear", "found"]
#: What a name leads to; "value": a number, a text, a list or an object, which only a call of it breaks on.
Found = Literal["broken", "unclear", "found", "value"]
_NAMES = frozenset({"identifier", "type_identifier", "shorthand_property_identifier"})
#: Nodes whose field ``name`` declares a name in the scope around them.
_DECLARES = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration",
    "interface_declaration", "type_alias_declaration", "enum_declaration", "variable_declarator", "function_signature",
    "internal_module", "function_expression", "class", "type_parameter",
})  # fmt: skip
#: What declares something with members, and where that says what it is made of
_TYPES = frozenset(
    {"interface_declaration", "type_alias_declaration", "class_declaration", "abstract_class_declaration", "enum_declaration"}
)
_OF_WHAT = frozenset({"interface_body", "class_body", "enum_body", "extends_type_clause", "class_heritage"})
_MADE_OF = frozenset(
    {"union_type", "intersection_type", "parenthesized_type", "readonly_type", "extends_type_clause", "class_heritage", "extends_clause"}
)
#: What declares a type and no value
_ONLY_TYPES = frozenset({"interface_declaration", "type_alias_declaration"})
#: Where a name is written as a value is and is none: handed on as whatever it is, and the word before a part of a tuple, ``[Cart: number]``
_NO_VALUE = frozenset({"export_statement", "export_specifier", "tuple_parameter", "optional_tuple_parameter"})
#: Values that no call can be made of.
_NO_FUNCTION = frozenset({"number", "string", "template_string", "null", "undefined", "true", "false", "array", "object", "regex"})
#: What stands around a value and changes nothing of it.
_AROUND = frozenset({"parenthesized_expression", "await_expression", "as_expression", "satisfies_expression", "non_null_expression"})
#: Nodes that hold patterns: every plain name in one is declared.
_PATTERNS = frozenset({"object_pattern", "array_pattern", "required_parameter", "optional_parameter", "catch_clause", "rest_pattern"})
#: What stands between a name at the top of a file and the file: ``export const { rate = 1 } = shop``, ``export declare class Cart``.
_IN_A_STATEMENT = frozenset({
    "variable_declarator", "object_pattern", "array_pattern", "pair_pattern", "rest_pattern", "assignment_pattern", "object_assignment_pattern",
    "lexical_declaration", "variable_declaration", "export_statement", "ambient_declaration", "expression_statement", "function_declaration",
    "generator_function_declaration", "function_signature", "class_declaration", "abstract_class_declaration", "interface_declaration",
    "type_alias_declaration", "enum_declaration", "internal_module", "module",
})  # fmt: skip


@dataclass
class _File:
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)  # local name -> (specifier, name there; "*": the module)
    exports: dict[str, tuple[str, str]] = field(default_factory=dict)  # exported name -> (specifier or "", name there)
    stars: list[str] = field(default_factory=list)  # the specifiers of ``export * from``, of ``module.exports = require(...)``
    given: set[str] = field(default_factory=set)  # exported where it is defined: ``export function f``, ``exports.f = ...``
    declared: dict[str, list[Any]] = field(
        default_factory=lambda: defaultdict(list)
    )  # name -> where a statement or a parameter declares it
    required: dict[str, list[tuple[Any, str]]] = field(
        default_factory=lambda: defaultdict(list)
    )  # name -> (where, the specifier of the ``require`` or ``import()`` that gives it)
    taken: dict[str, list[tuple[Any, str]]] = field(
        default_factory=lambda: defaultdict(list)
    )  # `const { rate } = shop`, `shop["rate"]`: (where, object)
    named: list[tuple[int, str, str]] = field(default_factory=list)  # (line, name, the import, export or specifier it is in)
    default: Any = None  # the value or the declaration behind ``export default``
    modules: dict[str, list[tuple[Any, str]]] = field(
        default_factory=lambda: defaultdict(list)
    )  # name -> (where, the specifier of the ``require`` or ``import()`` whose whole module it is)
    defaults: list[tuple[int, str]] = field(default_factory=list)  # (line, specifier) of ``const { default: run } = await import("./run")``
    handed_on: list[tuple[int, str, bool]] = field(
        default_factory=list
    )  # (line, specifier, under a key) of ``lazy(() => import("./run"))``
    set_to: dict[str, Any] = field(default_factory=dict)  # exported name -> the value in ``exports.f = ...``
    used: dict[str, list[tuple[Any, str | None]]] = field(default_factory=lambda: defaultdict(list))  # name -> (where, object)
    asked: dict[str, list[int]] = field(
        default_factory=lambda: defaultdict(list)
    )  # name -> the lines that ask an object for it by a text: ``"rate" in shop``, ``shop.hasOwnProperty("rate")``
    says_all: bool = False  # it has an ``export`` or ``import`` statement: then those say all that others can take (ECMAScript modules)
    sets_more: bool = False  # ... but for ``module.exports``, ``exports.price`` and ``export = run``


#: The name under which a file gives what an import takes that says no name: ``import Card from "./card"``.
DEFAULT = "default"


@dataclass
class TsFiles:
    files: set[str]
    text: Callable[[str], str]
    leads: Callable[[str, str], str | None] = lambda _path, _specifier: None  # (file, specifier) -> the file, for one that is not relative
    extensions: frozenset[str] = _TS_EXTENSIONS
    _read: dict[str, _File] = field(default_factory=dict)
    _before: dict[str, _File] = field(default_factory=dict)

    def was_the_default(self, gone: Node, before: str) -> bool:
        """Whether the file of *gone* gave it as its default, as that was *before*."""
        file = self._read_before(f"{gone.file_path} on the old side", before)
        said = file.default.child_by_field_name("name") if file.default is not None and file.default.type != "identifier" else file.default
        return _text(said) == gone.name or file.exports.get(DEFAULT) == ("", gone.name)

    def uses(
        self,
        path: str,
        gone: Node,
        home: str,
        had_it: frozenset[str] = frozenset(),
        *,
        given_as: frozenset[str] = frozenset(),
        with_names: bool = False,
    ) -> Iterator[tuple[int, Answer]]:
        """The lines of the file at *path* that use *gone*, which the file *home* lost, or have what took its place. *had_it*: the files that
        passed the name on and do no more. *given_as*: it was the default of its file, and these are the names that others can take it by,
        ``DEFAULT`` and those of :meth:`passes_on`: they have whatever is the default there now, the same one wrapped, or another. *with_names*:
        the file gave names beside it."""
        name, homes, names = gone.name, had_it | {home}, {gone.name} | given_as
        if not self.reads(path):
            return
        file = self._file(path)
        member = gone.kind == NodeKind.METHOD
        follow = partial(self._follow, declarations=gone.kind == NodeKind.CONSTANT and home not in self.files)
        if not member:
            for line, there, specifier in file.named:
                if there in names:
                    yield from self._answer(line, follow(path, specifier, there, homes))
            if DEFAULT in names:  # taken off the module itself
                for line, specifier in file.defaults:
                    yield from self._answer(line, follow(path, specifier, DEFAULT, homes))
                for (
                    line,
                    specifier,
                    under_a_key,
                ) in file.handed_on:  # who gets it reads its default, if anything: no other name is said here
                    if under_a_key and with_names:
                        continue  # a router reads names it knows itself: ``{ path: "/", lazy: () => import("./page") }``
                    if follow(path, specifier, DEFAULT, homes) in ("broken", "value"):
                        yield line, "unclear"
                for at, _on in file.used.get(DEFAULT, ()):
                    if specifier := _module_read(file, at):
                        yield from self._answer(
                            at.start_point[0] + 1, follow(path, specifier, DEFAULT, homes), called=_is_called(at.parent)
                        )
        for local, (specifier, there) in file.imports.items():
            if there in names and not member:
                for at, on in file.used.get(local, ()):
                    line = at.start_point[0] + 1
                    if on is None and (line, specifier) not in file.defaults:
                        found = follow(path, specifier, there, homes)
                        in_doubt = found in ("broken", "value") and local in file.declared
                        yield from self._answer(line, "unclear" if in_doubt else found, called=_is_called(at))
        for each, line, on in ((one, *use) for one in sorted(names - {DEFAULT}) for use in _lines(file, one)):
            if on is not None:
                specifier, there = file.imports.get(on, ("", ""))
                if member or not specifier:
                    yield from self._answer(line, "unclear" if member else None)
                elif there == "*":
                    found = follow(path, specifier, each, homes)
                    yield from self._answer(line, "unclear" if found == "broken" and on in file.declared else found)
            elif each == name and name not in file.imports and not member and path == home and name not in file.declared:
                yield line, "unclear"  # the platform or a declaration file may give a global of that name

    def passes_on(self, path: str, names: frozenset[str], home: str) -> frozenset[str]:
        """The names by which the file at *path* gives what *home*, which has it no more, gave as one of *names*:
        ``export { default as Card } from "./Card"``."""
        file, out = self._file(path), set[str]()
        for name, (specifier, there) in file.exports.items():
            if not specifier and there in file.imports:
                specifier, there = file.imports[there]
            if specifier and there in names and self._lost(path, specifier, there, home):
                out.add(name)
        return frozenset(out | {name for name in names - {DEFAULT} if any(self._lost(path, star, name, home) for star in file.stars)})

    def imports_in(self, path: str) -> set[int]:
        """The lines that take a name from another file, or give it on from there."""
        file = self._file(path)
        return {line for line, *_ in (*file.named, *file.defaults)}

    def hands_on(self, path: str) -> set[int]:
        """The lines that give a module to somebody else, whole."""
        return {line for line, *_ in self._file(path).handed_on}

    def gave_names(self, old_path: str, before: str) -> bool:
        """Whether the file gave more than a default when it was *before*."""
        old = self._read_before(f"{old_path} on the old side", before)
        own = old.default.child_by_field_name("name") if old.default is not None and old.default.type != "identifier" else None
        return bool(old.stars or (old.given | old.exports.keys()) - {DEFAULT, _text(own)})

    def exported_no_more(self, path: str, old_path: str, before: str) -> Iterator[tuple[str, int]]:
        """The names that the file exported when it was *before*, at *old_path*, and does not now, each with its old line."""
        old = _read_file(old_path, before.encode())
        new = self._file(path) if path in self.files and path == old_path else _File()
        lines = {name: line for line, name, _ in reversed(old.named)}
        for name, (_, there) in old.exports.items():
            if name not in new.exports and name not in new.given and not (name == DEFAULT and new.sets_more):
                yield name, lines.get(there) or min((line for line, _ in _lines(old, there)), default=1)
        # ``export default``; of a file that sets ``module.exports`` or has ``export = run``, that is what an import of the default gets
        gone = DEFAULT in old.given and DEFAULT not in new.exports and DEFAULT not in new.given and not new.sets_more
        in_vain = (
            DEFAULT in new.given and _is_nothing_to_call(new) and DEFAULT in old.given | old.exports.keys() and not _is_nothing_to_call(old)
        )
        if gone or in_vain:  # what is there now can be a list, on which only a call fails
            yield DEFAULT, old.default.start_point[0] + 1 if old.default is not None else 1

    def gives_a_default(self, path: str) -> bool:
        return path in self.files and DEFAULT in self._file(path).given

    def named(self, path: str, gone: Node, home: str, before: str) -> dict[int, bool | None]:
        """The lines whose code has the name of *gone*, and whether it can be that one. False: another thing gives the name there, and did not in
        *before*, the text of the file as it was: an import from elsewhere, a declaration. None: the code does not say, as for a name that is
        taken out of an object, or a property of one."""
        name, file, was, out = gone.name, self._file(path), self._read_before(path, before), dict[int, bool | None]()
        for line, there, specifier in file.named:
            if there == name:
                as_it_was = any((n, s) == (there, specifier) for _line, n, s in was.named)
                out[line] = either(out.get(line, False), self._lost(path, specifier, name, home) or (None if as_it_was else False))
        brought = {local for local, (specifier, there) in file.imports.items() if there == name and self._lost(path, specifier, name, home)}
        of_the_file = any(not is_rebound(at) for at in file.declared.get(name, ()))
        in_another = "." in qual_of(gone.id)  # a member of a class or a namespace
        said = gone.metadata or {}
        in_a_function = bool(said.get("nested_in")) and not said.get("member")  # an object has it only if its holder hands it out
        for local in {name, *brought}:
            for at, on in (*file.used.get(local, ()), *file.taken.get(local, ())):
                if on is not None and local != name:
                    continue
                giver = local if on is None else on
                if on is not None and in_a_function:
                    can_be = None
                elif source := _brought_by(file, giver, at, imports=on is not None):
                    can_be = self._is_ours(source) if in_another else self._lost(path, source, name, home)
                    if not can_be and source in _specifiers(was, giver):
                        can_be = None
                elif on is None and (is_rebound(at) or (of_the_file and local not in brought)):
                    can_be = _declared_anew(file, was, giver, at)
                elif on is None:
                    can_be = (
                        local in brought or name not in file.imports or (None if file.imports[name] == was.imports.get(name) else False)
                    )
                else:  # one of a class or a namespace is known by its last name alone
                    can_be = in_another or None
                line = at.start_point[0] + 1
                out[line] = either(out.get(line, False), can_be)
        return out

    def meant(self, path: str, gone: Node, home: str) -> dict[int, bool | None]:
        """The lines whose code has the name of *gone*, and whether it is that one, by the file as it is now. False: a declaration around it or an
        import gives the name, and that one is there. True: what gave it is gone. None: a member of an object that nobody typed."""
        name, file, out = gone.name, self._file(path), dict[int, bool | None]()
        is_member = "." in qual_of(gone.id)

        def lost(specifier: str, there: str) -> bool:
            return not is_member and there == name and self._lost(path, specifier, name, home)

        def add(line: int, says: bool | None) -> None:
            out[line] = either(out.get(line, False), says)

        @cache
        def of_the_file(local: str) -> bool:
            return any(not is_rebound(at) for at in file.declared.get(local, ()))

        for line, there, specifier in file.named:
            if there == name:
                add(line, lost(specifier, there))
        for local in {name} | {local for local, (specifier, there) in file.imports.items() if lost(specifier, there)}:
            for at, on in (*file.used.get(local, ()), *file.taken.get(local, ())):
                line = at.start_point[0] + 1
                if on is None and (is_rebound(at) or (local not in file.required and of_the_file(local))):
                    add(line, False)
                elif on is None and local in file.imports:
                    add(line, lost(*file.imports[local]))
                elif on is None:
                    source = _brought_by(file, local, at, imports=False)
                    # nothing in the file gives it: a name of the whole project, or the file cannot be read as far as that
                    add(line, lost(source, local) if source else False if is_member else path == home or None)
                elif local == name:
                    source = _brought_by(file, on, at, imports=True) if on else ""
                    says = (
                        lost(source, name)
                        if source and not is_member
                        else None
                        if is_member and (not source or self._is_ours(source))
                        else False
                    )
                    add(line, True if says is None and is_member and _asks_by_a_pattern(file, at) else says)
        if is_member and name in file.asked:  # an untyped object that is read beside such a question is one of those that had it
            out |= {line: True for line, says in out.items() if says is None}
            out |= dict.fromkeys(file.asked[name], True)
        return out

    def can_have(self, path: str, of: str, member: str, seen: frozenset[tuple[str, str]] = frozenset()) -> bool:
        """Whether the type *of* can have a *member*: it says so, or it takes any key, or it is made of something that is not read here: a type of a
        package, ``z.infer<typeof shop>``, one of its parameters."""
        if (path, of) in seen:
            return False
        if not (found := [n.parent for n in self.declared(path, of) if n.parent is not None and n.parent.type in _TYPES]):
            specifier, there = self.imported(path, of)
            home = self.home_of(path, specifier, there) if specifier else ("", "")
            return home[0] not in self.files or self.can_have(*home, member, seen | {(path, of)})
        todo = [part for each in found for part in each.named_children if part.type in _OF_WHAT] + [
            value for each in found if (value := each.child_by_field_name("value")) is not None
        ]
        while todo:
            part = todo.pop()
            if part.type in ("interface_body", "object_type", "class_body", "enum_body"):
                names = [n.child_by_field_name("name") for n in part.named_children]
                if any(n.type == "index_signature" for n in part.named_children) or member in {_text(n).strip("'\"") for n in names}:
                    return True
            elif part.type in _MADE_OF:
                todo += part.named_children
            elif part.type in ("type_identifier", "identifier"):
                if self.can_have(path, _text(part), member, seen | {(path, of)}):
                    return True
            elif part.type == "generic_type" and _text(part.child_by_field_name("name")) in SAME_MEMBERS:
                todo += part.child_by_field_name("type_arguments").named_children[:1]
            elif part.type == "generic_type":
                todo.append(part.child_by_field_name("name"))
            elif part.type not in ("literal_type", "type_arguments", "comment", "implements_clause"):
                return True
        return False

    def is_only_a_type(self, path: str, name: str) -> bool:
        """Whether a file declares the name, and no value by it: ``interface Cart`` can stand beside ``const Cart``."""
        return bool(at := self.at_the_top(path, name)) and all(one.parent.type in _ONLY_TYPES for one in at)

    def as_a_value(self, path: str, name: str, home: str) -> set[int]:
        """The lines where a file uses as a value what *home* declares as *name*. As a type, ``x: Cart`` or ``implements Cart``, it is another kind of
        word to the grammar; an export hands on both."""
        file = self._file(path)
        brought = {local: self.home_of(path, said, name if there == "*" else there) for local, (said, there) in file.imports.items()}
        locals_ = (
            {name} if path == home else {local for local, of in brought.items() if of == (home, name) and file.imports[local][1] != "*"}
        )
        modules = {local for local, of in brought.items() if of == (home, name) and file.imports[local][1] == "*"}
        found = [at for local in locals_ for at, on in file.used.get(local, ()) if on is None and at.type != "type_identifier"]
        found = [at for at in found if at.parent.type not in _NO_VALUE and not is_rebound(at)]
        members = [at for at, on in file.used.get(name, ()) if on in modules and at.type == "property_identifier"]
        found += [at for at in members if not is_rebound(at.parent.child_by_field_name("object"))]
        return {at.start_point[0] + 1 for at in found}

    def taken_by_a_pattern(self, path: str, gone: Node) -> dict[int, set[int]]:
        """Where a pattern takes the member out of an object, and the lines that use what it gives under its name there: not one that something further
        inside binds anew."""
        out: dict[int, set[int]] = defaultdict(set)
        file = self._file(path) if "." in qual_of(gone.id) else _File()
        for part, _ in file.taken.get(gone.name, ()):
            given: set[str] = set()
            pattern_names(part, given)
            for name in given:
                home = binder(part, name)
                uses = {
                    at.start_point[0] + 1
                    for at, on in file.used.get(name, ())
                    if on is None and home is not None and binder(at, name) == home
                }
                out[part.start_point[0] + 1] |= uses - {part.start_point[0] + 1}
        return out

    def _is_ours(self, specifier: str) -> bool:
        """Whether it can name a file of the repository."""
        return bool(specifier) and (specifier.startswith(".") or not self._outside(specifier))

    @staticmethod
    def _answer(line: int, found: Found | None, *, called: bool = False) -> Iterator[tuple[int, Answer]]:
        if found is not None:
            yield line, found if found != "value" else "broken" if called else "unclear"

    def _follow(
        self, path: str, specifier: str, name: str, homes: frozenset[str], seen: frozenset[str] = frozenset(), *, declarations: bool = False
    ) -> Found | None:
        """What *name* is in the module that *specifier* names in *path*: "found" where it leads to a definition or out of the
        repository, "broken" where it came from one of *homes* and nothing gives it any more, None where neither is known."""
        if specifier.startswith("."):
            target = relative_import(specifier, self._with_ending(path), self.files)
        elif (target := self.leads(path, specifier)) is None:
            return "found" if self._outside(specifier) else "unclear"
        if target is None:
            if not any(self._meant(path, specifier, home) for home in homes):
                return None
            return "unclear" if declarations and self._declaration_offers(path, specifier, name) else "broken"
        if target in seen:
            return None
        file, seen = self._file(target), seen | {target}
        if name in file.exports:
            onward, there = file.exports[name]
            if not onward and there in file.imports:
                onward, there = file.imports[there]
            if onward:
                return "found" if there == "*" else self._follow(target, onward, there, homes, seen, declarations=declarations)
            return "found" if there in file.declared else None
        if name in file.given:
            return "value" if name == DEFAULT and _is_nothing_to_call(file) else "found"
        if name == DEFAULT and file.sets_more:
            return "found"  # what the file sets as a whole
        stars = file.stars if name != DEFAULT else ()  # a star gives all but the default
        found = [self._follow(target, star, name, homes, seen, declarations=declarations) for star in stars]
        if "found" in found:
            return "found"
        if "value" in found:
            return "value"
        if target in homes:
            here = name in file.declared or any(on is None for _, on in file.used.get(name, ()))  # ``tax.rate`` is no name of this file
            here = here and (file.sets_more or not file.says_all)
            return "unclear" if here or "unclear" in found else "broken"
        return "broken" if "broken" in found else "unclear" if "unclear" in found else None

    def _declaration_offers(self, path: str, specifier: str, name: str) -> bool:
        """A tracked declaration absent from the runtime graph can describe the source that Git lost."""
        there = posixpath.normpath(posixpath.join(posixpath.dirname(path), specifier))
        stem, ending = posixpath.splitext(there)
        if _is_declaration(there):
            paths = (there,)
        elif ending in (".js", ".jsx", ".ts", ".tsx"):
            paths = (f"{stem}.d.ts",)
        elif ending in (".mjs", ".mts", ".cjs", ".cts"):
            paths = (f"{stem}.d.{ending[1]}ts",)
        elif specifier.endswith("/"):
            paths = (f"{there}/index.d.ts",)
        else:
            paths = (f"{there}.d.ts", f"{there}/index.d.ts")
        for declaration in paths:
            file = self._file(declaration)
            if name in file.given or name in file.exports or (name != DEFAULT and file.stars):
                return True
            if any(map(_is_at_the_top, file.declared.get(name, ()))):
                return True
        return False

    def imported(self, path: str, name: str) -> tuple[str, str]:
        """What a file has by an import under a name: the specifier, and the name in that module, "*" for the module itself. Nothing: "" for both."""
        return self._file(path).imports.get(name, ("", ""))

    def declared(self, path: str, name: str) -> list[Any]:
        """Where a file declares a name, in any scope."""
        return self._file(path).declared.get(name, [])

    def states(self, path: str, name: str) -> bool:
        """Whether a file of the project declares a name at its top; of ``Status.On`` the ``Status``."""
        return bool(self.at_the_top(path, name))

    def at_the_top(self, path: str, name: str) -> list[Any]:
        """Where it does."""
        return [at for at in self.declared(path, name.partition(".")[0]) if _is_at_the_top(at)] if path in self.files else []

    def home_of(self, path: str, specifier: str, name: str, seen: frozenset[tuple[str, str]] = frozenset()) -> tuple[str, str]:
        """Where a thing comes from that an import brings: the file that declares it, or what the import says where that leads to no file here; and
        its name there. "*" is all of a module."""
        there = posixpath.normpath(posixpath.join(posixpath.dirname(path), specifier)) if specifier.startswith(".") else specifier
        if specifier.startswith("."):
            says_types = (file for file in (f"{there}.d.ts", f"{there}/index.d.ts") if file in self.files)
            target = relative_import(specifier, self._with_ending(path), self.files) or next(says_types, None)
        else:
            target = self.leads(path, specifier)
        if target is None or name == "*" or (target, name) in seen:
            return target or there, name
        file, seen = self._file(target), seen | {(target, name)}
        if name in file.exports or name in file.given:
            of = file.default if name == DEFAULT else None
            named = of if of is None or of.type == "identifier" else of.child_by_field_name("name")
            onward, local = file.exports.get(name) or ("", _text(named) or name)
            onward, beyond = (onward, local) if onward else file.imports.get(local, ("", ""))
            return self.home_of(target, onward, beyond, seen) if onward else (target, local)
        homes = (self.home_of(target, star, name, seen) for star in file.stars if name != DEFAULT)
        return next((home for home in homes if self.states(*home)), (target, name))

    def _lost(self, path: str, specifier: str, name: str, home: str) -> bool:
        """Whether an import can have brought *name* from *home*, which no longer has it."""
        return self._follow(path, specifier, name, frozenset({home})) in ("broken", "unclear", "value")

    def _outside(self, specifier: str) -> bool:
        """No folder or file of the repository has the last part of the name a non-relative import writes."""
        last = PurePosixPath(specifier).name
        return last not in self._parts

    @property
    def _parts(self) -> set[str]:
        if not hasattr(self, "_known"):
            self._known = {x for p in self.files for x in (*PurePosixPath(p).parts, PurePosixPath(p).stem)}
        return self._known

    def _meant(self, path: str, specifier: str, home: str) -> bool:
        """The import named *home*, a file that is gone."""
        return home not in self.files and relative_import(specifier, self._with_ending(path), {home}) == home

    def reads(self, path: str) -> bool:
        """Whether the file is TypeScript or JavaScript, a program without an ending, too."""
        return suffix(self._with_ending(path)) in self.extensions

    def _with_ending(self, path: str) -> str:
        return path if suffix(path) else as_text_says(path, self.text(path))

    def _read_before(self, path: str, text: str) -> _File:
        if path not in self._before:
            self._before[path] = _read_file(path, text.encode())
        return self._before[path]

    def _file(self, path: str) -> _File:
        if path not in self._read:
            self._read[path] = _read_file(path, self.text(path).encode())
        return self._read[path]


OthersRead = Callable[[str], _File]


def files_once(read: Callable[[str], str]) -> OthersRead:
    """What files import, export and declare, each read once for as long as the answer is kept. *read*: the text of one."""
    return cache(lambda at: _read_file(at, read(at).encode()))


def packages_behind(path: str, text: str, names: Collection[str], others: OthersRead, leads: Callable[[str, str], str | None]) -> set[str]:
    """The packages that a file has its *names* from, by one of them or as one of them, ``{ test as setup }``, and "" for a global: a name that it
    uses and nothing in it gives. *leads*: (file, specifier) -> the file of the project that an import is, None for a package. So ``test`` of
    ``./fixtures`` is ``base.extend({})`` there, and ``base`` is of ``@playwright/test``. *others*: :func:`files_once`, since a hundred tests share
    their fixtures."""
    out: set[str] = set()
    seen: set[tuple[str, str, bool]] = set()
    first = _read_file(path, text.encode())

    def is_new(at: str, name: str, given: bool) -> bool:
        is_first = (at, name, given) not in seen
        seen.add((at, name, given))
        return is_first

    def in_file(at: str, name: str) -> None:
        """What a *name* in a file is."""
        file = first if at == path else others(at)
        if name in file.imports:
            onward(at, *file.imports[name])
        elif is_new(at, name, False):
            for each in file.declared.get(name, ()):
                in_file(at, _starts_with(_value(each), file))

    def onward(at: str, specifier: str, name: str) -> None:
        """What the module *specifier* gives a file as *name*."""
        target = leads(at, specifier)
        if target is None:
            out.add(specifier)
        if target is None or not is_new(target, name, True):
            return
        file = first if target == path else others(target)
        if name in file.exports:
            module, there = file.exports[name]
            onward(target, module, there) if module else in_file(target, there)
        elif name in file.set_to or (name == DEFAULT and file.default is not None):
            in_file(target, _starts_with(file.set_to.get(name, file.default), file))
        elif name in file.given:
            in_file(target, name)
        else:
            for star in file.stars:
                onward(target, star, name)

    for name in {*names, *(local for local, (_, there) in first.imports.items() if there in names)}:
        in_file(path, name)
    for name in names:
        used = {on for _, on in first.used.get(name, ())}
        if None in used and not any(name in given for given in (first.imports, first.declared, first.required)):
            out.add("")
        for on in {on for on in used if on is not None and on in first.imports}:  # ``pw.test(...)``
            onward(path, first.imports[on][0], name)
    return out


def _starts_with(value: Any, file: _File) -> str:
    """The name that a value is made from: ``base`` in ``base.extend<Shop>({})``, "" where there is none."""
    while value is not None and value.type != "identifier" and _text(value) not in file.imports:
        value = (
            value.child_by_field_name("function")
            or value.child_by_field_name("object")
            or (next(iter(value.named_children), None) if value.type in _AROUND else None)
        )
    return _text(value)


def _bound_in(pattern: Any) -> Iterator[Any]:
    """The names that ``{ price, tax: levy }`` binds."""
    for part in pattern.named_children if pattern is not None else ():
        inner = part.child_by_field_name("value") if part.type == "pair_pattern" else part
        yield from [inner] if inner.type in ("identifier", "shorthand_property_identifier_pattern") else _bound_in(inner)


def either(one: bool | None, other: bool | None) -> bool | None:
    """What is known of a line with two uses of a name, whether one of them can be the removed one."""
    return True if one or other else None if one is None or other is None else False


def _brought_by(file: _File, name: str, at: Any, *, imports: bool) -> str:
    """The specifier of the ``require`` or ``import()`` that gives a name its meaning where it is read, or of the import statement if those
    count as well; "" where none does."""
    if name not in file.required and not (imports and name in file.imports):
        return ""
    around = binder(at, name)
    required = (specifier for declared, specifier in file.required.get(name, ()) if binder(declared, name) == around)
    return next(required, file.imports.get(name, ("",))[0] if imports and around is None else "")


def _module_read(file: _File, read: Any) -> str:
    """The specifier of the module that a property is *read* from: ``all.default``, ``require("./run").default``; "" for one of any other object."""
    on = read.parent.child_by_field_name("object") or read.parent.child_by_field_name("module")
    if on is None or on.type != "identifier":
        return _whole_module(on)
    name = _text(on)
    around = binder(on, name)
    given = next((specifier for declared, specifier in file.modules.get(name, ()) if binder(declared, name) == around), "")
    specifier, there = file.imports.get(name, ("", ""))
    return given or (specifier if there == "*" and around is None else "")


def _specifiers(file: _File, name: str) -> set[str]:
    """What the imports of a file, and each ``require`` or ``import()``, bring a name from."""
    return {specifier for _declared, specifier in file.required.get(name, ())} | {
        file.imports[name][0] for _ in (1,) if name in file.imports
    }


def _declared_anew(file: _File, was: _File, name: str, at: Any) -> bool | None:
    """False: the file declares the name for where it is read, and did not declare it so before. None: it did, or the name is taken out of
    something, `const { rate } = useShop()`, which says nothing of what it is. True: it is called there, and what has the name now is a number."""
    around, before = binder(at, name), {_declared_as(each) for each in was.declared.get(name, ())}
    declared = [each for each in file.declared.get(name, ()) if binder(each, name) == around]
    there = [_declared_as(each) for each in declared]
    if not there or None in there or not before.isdisjoint(there):
        return None
    called = at.parent.type == "call_expression" and at.parent.child_by_field_name("function") == at
    return called and all(_is_no_function(_value(each)) for each in declared)


def _value(declared: Any) -> Any:
    return declared.parent.child_by_field_name("value") if declared.parent.type == "variable_declarator" else None


def _is_no_function(value: Any) -> bool:
    return value is not None and value.type in _NO_FUNCTION


def _is_called(name: Any) -> bool:
    """``run(1)``, ``new Run()``, ``<Run />``, ``class Fast extends Run``: only a function or a class can be what has the name."""
    at = name.parent
    if at.type in ("call_expression", "new_expression"):
        return name in (at.child_by_field_name("function"), at.child_by_field_name("constructor"))
    if at.type in ("jsx_self_closing_element", "jsx_opening_element"):
        return name == at.child_by_field_name("name") and not _text(name)[:1].islower()  # in small letters it is an element of the page
    return at.type in ("class_heritage", "extends_clause")


def _is_nothing_to_call(file: _File) -> bool:
    """What the file gives as its default is a number, a text, a list or an object, or a name of one, or a name that nothing in it gives."""
    if file.default is None or file.default.type != "identifier":
        return _is_no_function(file.default)
    name = _text(file.default)
    return (
        name not in file.imports
        and name not in file.required
        and all(_is_no_function(_value(each)) for each in file.declared.get(name, ()))
    )


def _declared_as(name: Any) -> tuple[str, str] | None:
    """How a name is declared, but for where: by the kind of the declaration, with the value of a variable or the name of the function that has the
    parameter. None: it is taken out of something."""
    node = name.parent
    while node is not None and (node.type in _PATTERNS or node.type in ("pair_pattern", "assignment_pattern", "object_assignment_pattern")):
        if node.type in ("object_pattern", "array_pattern"):
            return None
        node = node.parent
    if node is None:
        return None
    if node.type == "variable_declarator":
        return node.type, _text(node.child_by_field_name("value"))
    of = node.parent if node.type == "formal_parameters" else node
    named = of.child_by_field_name("name") or (of.parent.child_by_field_name("name") if of.parent is not None else None)
    return node.type, _text(named) if node.type == "formal_parameters" or of.type == "arrow_function" else ""


def _lines(file: _File, name: str) -> list[tuple[int, str | None]]:
    return [(at.start_point[0] + 1, on) for at, on in file.used.get(name, ())]


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _read_file(path: str, source: bytes) -> _File:
    out = _File()
    todo: list[tuple[Any, bool]] = [(parse_file(path, source).tree.root_node, False)]
    while todo:
        node, pattern = todo.pop()
        kind = node.type
        specifier = _text(node.child_by_field_name("source")).strip("'\"`") if kind in ("import_statement", "export_statement") else ""
        if kind == "import_statement":
            out.says_all = True
            _read_import(node, specifier, out)
            continue
        if kind == "export_statement":
            out.says_all = True
            out.sets_more = out.sets_more or any(part.type == "=" for part in node.children)
            _read_export(node, specifier, out)
            if specifier:
                continue
        elif kind == "variable_declarator":
            _read_require(node, out)
        elif kind == "assignment_expression":
            _read_module_exports(node, out)
        elif kind == "call_expression" and (to := _handed_to(node)):
            out.handed_on.append((node.start_point[0] + 1, module_in(node), to == "pair"))
        name = node.child_by_field_name("name") if kind in _DECLARES else None
        for pattern_of, brought, module in _brought(node):
            given: set[str] = set()
            pattern_names(pattern_of, given)
            for each in given:
                out.required[each].append((pattern_of, brought))
            if module and pattern_of.type == "identifier":
                out.modules[_text(pattern_of)].append((pattern_of, module))
            for part in pattern_of.named_children if module and pattern_of.type == "object_pattern" else ():
                if part.type == "pair_pattern" and _text(part.child_by_field_name("key")).strip("'\"") == DEFAULT:
                    out.defaults.append((part.start_point[0] + 1, module))
        if name is not None and name.type in _NAMES:
            out.declared[_text(name)].append(name)
        elif kind == "member_expression":
            on = node.child_by_field_name("object")
            read = node.child_by_field_name("property")
            if required := _required(on):  # ``require('./run').price``: the module has no name here
                out.imports[_text(on)] = (required, "*")
                out.declared[_text(on)].append(on)
            out.used[_text(read)].append((read, _text(on) if required or on.type == "identifier" else ""))
            todo.append((on, False))
            continue
        elif kind == "nested_type_identifier":
            read = node.child_by_field_name("name")
            out.used[_text(read)].append((read, _text(node.child_by_field_name("module"))))
            continue
        elif kind == "shorthand_property_identifier_pattern" or (pattern and kind == "identifier"):
            out.declared[_text(node)].append(node)
            if kind != "identifier":
                out.taken[_text(node)].append((node, _taken_from(node)))
        elif kind == "pair_pattern":
            out.taken[_text(node.child_by_field_name("key"))].append((node, _taken_from(node)))
        elif kind == "subscript_expression":
            out.taken[_text(node.child_by_field_name("index")).strip("'\"`")].append((node, _text(node.child_by_field_name("object"))))
        elif kind in _NAMES:
            out.used[_text(node)].append((node, None))
        elif kind == "string" and _asks_for_a_member(node):
            out.asked[_text(node).strip("'\"")].append(node.start_point[0] + 1)
        for i, child in enumerate(node.children):
            if (child == name and child.type in _NAMES) or (kind == "export_statement" and child.type == "export_clause"):
                continue
            part = node.field_name_for_child(i)
            holds = kind in _PATTERNS or (pattern and kind in ("pair_pattern", "assignment_pattern"))
            holds = holds or (kind == "variable_declarator" and part == "name") or (kind == "arrow_function" and part == "parameter")
            todo.append(
                (child, (holds and part not in ("value", "right", "type", "body", "key")) or (kind == "pair_pattern" and part == "value"))
            )
    if PurePosixPath(path).suffix in COMPONENT_EXTENSIONS:  # it is the default of its file, whatever its script says
        out.exports.pop(DEFAULT, None)
        out.given.add(DEFAULT)
        out.default = None
    return out


def _asks_for_a_member(text: Any) -> bool:
    """``"rate" in shop``, ``shop.hasOwnProperty("rate")``, ``Object.hasOwn(shop, "rate")``: the three ways of the language to ask whether an object has
    a member."""
    at = text.parent
    if at.type == "binary_expression":
        return _text(at.child_by_field_name("operator")) == "in" and at.child_by_field_name("left") == text
    called = at.parent.child_by_field_name("function") if at.type == "arguments" else None
    return called is not None and _text(called.child_by_field_name("property")) in ("hasOwnProperty", "hasOwn")


def _is_at_the_top(name: Any) -> bool:
    """Whether a statement at the top of the file declares the name, and nothing in a function, a class or a block."""
    around = name.parent
    while around.type in _IN_A_STATEMENT:
        around = around.parent
    return around.type == "program"


def _taken_from(part: Any) -> str:
    """The object that a part of ``const { rate } = shop`` is taken from; "" where it has no name."""
    while part is not None and part.type != "variable_declarator":
        part = (
            part.parent
            if part.type in ("shorthand_property_identifier_pattern", "object_assignment_pattern", "pair_pattern", "object_pattern")
            else None
        )
    value = part.child_by_field_name("value") if part is not None else None
    return _text(value) if value is not None and value.type == "identifier" else ""


def _asks_by_a_pattern(file: _File, part: Any) -> bool:
    """Whether a pattern takes the member out of an object whose type nobody wrote: ``({ state }) => ...``, ``const { state } = ctx``. That asks the
    object for it by its name, as ``"state" in ctx`` does."""
    if part.type not in ("shorthand_property_identifier_pattern", "pair_pattern"):
        return False
    while part.type in (
        "shorthand_property_identifier_pattern",
        "object_assignment_pattern",
        "assignment_pattern",
        "pair_pattern",
        "object_pattern",
    ):
        part = part.parent
    if part.child_by_field_name("type") is not None:
        return False
    if part.type != "variable_declarator":
        return part.type in ("formal_parameters", "required_parameter", "optional_parameter")
    value = part.child_by_field_name("value")
    if value is None or value.type != "identifier":  # what a call gives has the type that the function says
        return False
    return not any(at.parent.child_by_field_name("type") is not None for at in file.declared.get(_text(value), ()))


def _brought(node: Any) -> Iterator[tuple[Any, str, str]]:
    """The names that a node gives to what a ``require`` or ``import()`` brings, and its specifier: ``const { rate } = require("./shop")``,
    ``import("./shop").then((shop) => ...)``. The specifier once more where they stand for the whole module, "" where for a part of one."""
    if node.type == "variable_declarator":
        named, value = node.child_by_field_name("name"), node.child_by_field_name("value")
    elif node.type == "call_expression" and (called := node.child_by_field_name("function")).type == "member_expression":
        first = next(iter(node.child_by_field_name("arguments").named_children), None)
        if _text(called.child_by_field_name("property")) != "then" or first is None or first.type not in FUNCTIONS or not parameters(first):
            return
        [taken, *_] = parameters(first)
        named, value = taken.child_by_field_name("pattern") or taken, called.child_by_field_name("object")
    else:
        return
    if specifier := module_in(value):
        yield named, specifier, _whole_module(value)


def module_in(value: Any) -> str:
    """The specifier in ``require("./shop")``, ``await import("./shop")`` or a part of one; "" for any other value."""
    while value is not None and value.type in ("member_expression", "await_expression", "parenthesized_expression"):
        value = value.child_by_field_name("object") or next(iter(value.named_children), None)
    if value is None or value.type != "call_expression" or _text(value.child_by_field_name("function")) not in ("require", "import"):
        return ""
    return _text(next(iter(value.child_by_field_name("arguments").named_children), None)).strip("'\"`")


def _handed_to(call: Any) -> str:
    """How somebody else gets the module of an ``import()``, whole: "arguments" for ``lazy(() => import("./Card"))``, "pair" for
    ``{ component: () => import("./Card") }``. "" where nobody does, or the file itself reads what comes back, behind an ``await`` or a dot."""
    if _text(call.child_by_field_name("function")) != "import":
        return ""
    at = call
    while at.parent.type in ("parenthesized_expression", "await_expression"):
        at = at.parent
    function = at.parent.parent.parent if at.parent.type == "return_statement" else at.parent
    if function is None or function.type not in FUNCTIONS or (function == at.parent and function.child_by_field_name("body") != at):
        return ""
    given = function.parent
    read_here = given.type == "arguments" and given.parent.parent.type in ("await_expression", "member_expression")
    return given.type if given.type in ("arguments", "pair") and not read_here else ""


def _whole_module(value: Any) -> str:
    """The specifier in ``require("./shop")`` or ``(await import("./shop"))``; "" for a part of one, and for any other value."""
    while value is not None and value.type in ("await_expression", "parenthesized_expression"):
        value = next(iter(value.named_children), None)
    return module_in(value) if value is not None and value.type == "call_expression" else ""


def _read_import(node: Any, specifier: str, out: _File) -> None:
    clause = next((c for c in node.children if c.type == "import_clause"), None)
    for part in clause.children if clause is not None else ():
        if part.type == "identifier":
            out.imports[_text(part)] = (specifier, DEFAULT)
            out.named.append((part.start_point[0] + 1, DEFAULT, specifier))
        elif part.type == "namespace_import":
            out.imports[_text(part.named_children[-1])] = (specifier, "*")
        elif part.type == "named_imports":
            for spec in (s for s in part.children if s.type == "import_specifier"):
                name = _text(spec.child_by_field_name("name"))
                out.imports[_text(spec.child_by_field_name("alias")) or name] = (specifier, name)
                out.named.append((spec.start_point[0] + 1, name, specifier))


def _required(node: Any) -> str:
    """The specifier of ``require('./run')``; "" for anything else."""
    if node is None or node.type != "call_expression" or _text(node.child_by_field_name("function")) != "require":
        return ""
    given = node.child_by_field_name("arguments").named_children
    return _text(given[0]).strip("'\"`") if len(given) == 1 and given[0].type == "string" else ""


def _read_require(node: Any, out: _File) -> None:
    """``const run = require('./run')``, ``const { price, tax: levy } = require('./run')``."""
    name, specifier = node.child_by_field_name("name"), _required(node.child_by_field_name("value"))
    if not specifier:
        return
    if name.type == "identifier":
        out.imports[_text(name)] = (specifier, "*")
    for part in name.named_children if name.type == "object_pattern" else ():
        local = part.child_by_field_name("value") if part.type == "pair_pattern" else part
        there = _text(part.child_by_field_name("key")) if part.type == "pair_pattern" else _text(part)
        if local.type in ("identifier", "shorthand_property_identifier_pattern"):
            out.imports[_text(local)] = (specifier, there)
            out.used[_text(local)].append((part, None))


def _read_module_exports(node: Any, out: _File) -> None:
    """``module.exports = { price, tax: levy }``, ``module.exports = require('./run')``, ``exports.price = ...``."""
    written, right = _text(node.child_by_field_name("left")), node.child_by_field_name("right")
    if written != "module.exports":
        on, _, name = written.rpartition(".")
        if on in ("module.exports", "exports"):
            out.sets_more = True
            _give(name, right, out)
        return
    out.sets_more = True
    if specifier := _required(right):
        out.stars.append(specifier)
    for part in right.named_children if right.type == "object" else ():
        if part.type == "shorthand_property_identifier":
            out.exports[_text(part)] = ("", _text(part))
        elif part.type == "pair":
            _give(_text(part.child_by_field_name("key")), part.child_by_field_name("value"), out)
        elif part.type == "method_definition":
            out.given.add(_text(part.child_by_field_name("name")))
        elif part.type == "spread_element" and (specifier := _required(part.named_children[0])):
            out.stars.append(specifier)


def _give(name: str, value: Any, out: _File) -> None:
    if value.type == "identifier":
        out.exports[name] = ("", _text(value))
    elif value.type == "member_expression" and (specifier := _required(value.child_by_field_name("object"))):
        out.exports[name] = (specifier, _text(value.child_by_field_name("property")))
    else:
        out.given.add(name)
        out.set_to[name] = value


def _read_export(node: Any, specifier: str, out: _File) -> None:
    """``export { price } from './run'``, ``export * from``, ``export function price``, ``export default``."""
    if any(part.type == "default" for part in node.children):
        out.given.add(DEFAULT)
        out.default = node.child_by_field_name("value") or node.child_by_field_name("declaration")
    declared = node.child_by_field_name("declaration")
    for part in (
        (declared, *(declared.named_children if declared.type in ("lexical_declaration", "variable_declaration") else ()))
        if declared
        else ()
    ):
        name = part.child_by_field_name("name")
        out.given.update(_text(n) for n in ([name] if name is not None and name.type in _NAMES else _bound_in(name)))
    for part in node.children:
        if part.type == "*":
            out.stars.append(specifier)
        elif part.type == "namespace_export":  # ``export * as shop from "./shop"``: the module under one name
            out.given.add(_text(part.named_children[-1]))
        elif part.type == "export_clause":
            for spec in (s for s in part.children if s.type == "export_specifier"):
                name = _text(spec.child_by_field_name("name"))
                out.exports[_text(spec.child_by_field_name("alias")) or name] = (specifier, name)
                if specifier:
                    out.named.append((spec.start_point[0] + 1, name, specifier))
                else:
                    out.used[name].append((spec.child_by_field_name("name"), None))
