r"""The source of a crate that a project depends on, read as text and never run: which methods does this type have itself?

A type is found where the path leads, through the modules and each `pub use` on the way. It is known to have no method of a name only if its source
shows all that it has: no macro can have written an `impl` for it, no derive and no attribute of another crate stands on it, no build makes a file.
What a `cfg` leaves out of the build that the project gets is not there; where nobody here can say, the method is only a likely one."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterator
from functools import cached_property
from pathlib import Path
from typing import NamedTuple

from pipeline.languages.rust_heads import STD, WITHIN, Head, Impl, Method, closing, head_of, parts_of

_DERIVES = frozenset({"Clone", "Copy", "Debug", "Default", "Eq", "Hash", "Ord", "PartialEq", "PartialOrd"})
_ATTRIBUTES = frozenset(
    {"allow", "cfg", "deny", "deprecated", "derive", "doc", "expect", "forbid", "inline", "must_use", "non_exhaustive", "repr", "warn"}
)
_TOOLS = ("clippy::", "rustfmt::", "diagnostic::")  # their attributes write no code (Rust Reference, tool attributes)
_SKIPPED = re.compile(
    r'//[^\n]*|/\*(?:[^*]|\*(?!/))*\*/|b?r(#*)".*?"\1|b?"(?:\\.|[^"\\])*"|b?\'(?:\\.[^\']*|[^\'\\])\'',
    re.DOTALL,
)
_ATTRIBUTE = re.compile(r"#\s*!?\s*\[\s*")
_INNER = re.compile(r"\s*#\s*!\s*\[")
_PUBLIC = re.compile(r"\bpub\b(?!\s*\()")
_FUNCTION = re.compile(r"\bfn\s+[\w$]")
#: What stands before the bracket of a macro's call or of its rules.
_MACRO = re.compile(r"\b(\w+)\s*!\s*\w*\s*$")
_WITHIN_THE_CRATE = ("crate", "$crate", "self", "super")
_IN_THE_PRELUDE = frozenset({"Box", "Option", "Result", "String", "Vec"})
_MOST_STEPS = 8  # from one `pub use` to the next

Path_ = tuple[str, ...]
Holds = Callable[[str], bool | None]  # whether the build that the project gets has what stands under a `cfg(..)`; None where nobody can say


class _Type(NamedTuple):
    """Where a type is written."""

    file: SourceFile
    at: int
    name: str
    module: Path_


def files_of(folder: Path) -> list[SourceFile]:
    """The files of a crate, empty where one of them cannot be read."""
    found, top = [], folder / "src"
    for path in sorted(top.rglob("*.rs")):
        try:
            found.append(SourceFile(path.read_text(encoding="utf-8", errors="replace"), path.relative_to(top)))
        except OSError:
            return []
    return found


class Lead(NamedTuple):
    """Where a path of a crate leads that is no type of its own."""

    path: Path_  # in this crate, or in another one, whose name is first then
    is_outside: bool
    args: tuple[int | None, ...] | None  # for each argument there which one it is here, None for another; None where all are handed on


class CrateSource:
    def __init__(self, files: list[SourceFile], holds: Holds) -> None:
        self._files, self._holds = files, holds
        self._found: dict[tuple[Path_, str], list[tuple[Impl, ...]] | None] = {}
        self._defined: dict[Path_, list[_Type]] = {}
        self._called: dict[str, dict[str, tuple[bool, set[Path_]]]] = {}
        self._modules: dict[Path_, bool] = {}
        # where a name in a module leads, and the types that the module gives under it, so many `pub use` behind the first one: many ways lead there
        self._led: dict[tuple[Path_, str, int], Path_ | None] = {}
        self._given: dict[tuple[Path_, str, int], list[_Type] | None] = {}
        self._own_names: dict[str, bool] = {}
        self._all_shown: dict[_Type, bool] = {}
        self._built: dict[Path_, bool | None] = {(): True}
        # a crate can have thousands of modules in as many files: what each of them holds and uses is picked out once
        self._in_files: dict[Path_, list[SourceFile]] = {}
        self._used: dict[tuple[Path_, str, bool], list[Path_]] = {}
        self._types_in: dict[tuple[SourceFile, str], list[_Type]] = {}

    def impls(self, path: Path_, name: str) -> list[tuple[Impl, ...]] | None:
        """For each type that ``path`` can be (one, unless a `cfg` chooses) its impls with a method ``name``, none where it has none; None where the
        source does not show all that one of them has."""
        key = path, name
        if key not in self._found:
            if path not in self._defined:
                self._defined[path] = self._types_at(path)
            each = [self._impls(of, name) for of in self._defined[path]]
            self._found[key] = [one for one in each if one is not None] if each and None not in each else None
        return self._found[key]

    def has_a_type(self, path: Path_) -> bool | None:
        """Whether a type is at a path that another crate can write; None where nobody can say. One that is another name of std's type of the same
        name, `pub type Result<T> = std::result::Result<T, Error>;`, is none of its own. A name that no macro can make one of is none if none is seen."""
        module = self._module((), path[:-1])
        given = self._exported(module, path[-1]) if module is not None else None
        found = [of for of in given or () if _PUBLIC.search(of.file.before(of.at))]
        if given is not None and not found and self._is_all_here:
            return None if self._is_in_a_macro(path[-1]) else False
        name = re.escape(path[-1])
        same = re.compile(rf"type\s+{name}\b\s*(?:<[^;]*>)?\s*=\s*(?:(?:std|core|alloc)\s*::\s*(?:\w+\s*::\s*)*)?{name}\b")
        return not all(same.match(of.file.text, of.at) for of in found) if found else None

    def _is_in_a_macro(self, name: str) -> bool:
        """Whether a name stands in the words or in the rules of a macro that can write a type."""
        word = re.compile(rf"\b{re.escape(name)}\b")
        return any(
            macro not in self._hands_on and word.search(file.text, bracket, file.end_of(bracket)) is not None
            for file in self._files
            if name in file.whole
            for macro, _at, bracket in file.item_macros
        )

    def leads_to(self, path: Path_) -> Lead | None:
        """Where a path of this crate leads that is no type of its own: by `pub type Request<T = Body> = http::Request<T>;`, by a `pub use url::Url` or a
        `pub use http`; None for any other."""
        if (alias := self._alias(path)) is not None:
            return alias
        out = self._way_out(path, (), 0)
        return Lead(out, is_outside=True, args=None) if out is not None else None

    def _way_out(self, path: Path_, base: Path_, steps: int) -> Path_ | None:
        """The path in another crate, that one's name first, that a path in the module ``base`` leads to."""
        for at, name in enumerate(path):
            if self._is_module((*base, name)):
                base = (*base, name)
                continue
            given = {of for of, by_name in self._uses(base, name) if by_name}
            if len(given) != 1 or steps > _MOST_STEPS:
                return None
            of, rest = given.pop(), path[at + 1 :]
            if self._is_outside(of, base):
                return (*of, *rest)
            while of and of[0] in _WITHIN_THE_CRATE:
                base = () if of[0].endswith("crate") else base[:-1] if of[0] == "super" else base
                of = of[1:]
            return self._way_out((*of, *rest), base, steps + 1)
        return None

    def _is_outside(self, path: Path_, module: Path_) -> bool:
        return path[0] not in _WITHIN_THE_CRATE and not self._is_module((*module, path[0])) and not self._is_module(path[:1])

    def _alias(self, path: Path_) -> Lead | None:
        """What a `type` at a path is another name of, with the arguments that it hands on."""
        module = self._module((), path[:-1])
        types = (self._exported(module, path[-1]) or []) if module is not None else []
        if len(types) != 1 or not types[0].file.text.startswith("type", types[0].at):
            return None
        of = types[0]
        written = (
            of.file.text[of.at : of.file.text.index(";", of.at)].replace(WITHIN, ";").removeprefix("type").strip()[len(of.name) :].strip()
        )
        params = list[str]()
        if written.startswith("<"):
            end = closing(written)
            params = [part.split(":")[0].split("=")[0].strip().removeprefix("const ") for part in parts_of(written[1:end])]
            written = written[end + 1 :].strip()
        target = re.fullmatch(r"=\s*((?:\$?\w+\s*::\s*)*\w+)\s*(<.*>)?", written, re.DOTALL)
        if target is None:
            return None
        args = tuple(params.index(arg) if arg in params else None for arg in parts_of((target[2] or "<>")[1:-1]))
        segs = tuple(re.split(r"\s*::\s*", target[1]))
        is_here = len(segs) == 1 and any(each.module == of.module and each.at != of.at for each in self._written(of.file, segs[0]))
        named = {use for use, by_name in self._uses(of.module, segs[0], is_public=False) if by_name} if not is_here else set()
        if len(named) > 1:
            return None
        if named:
            segs = (*named.pop(), *segs[1:])
        elif len(segs) == 1 and not is_here:
            return Lead(("std", *segs), is_outside=True, args=args) if segs[0] in _IN_THE_PRELUDE else None
        *way, last = segs
        if way and self._is_outside(segs, of.module):
            return Lead(segs, is_outside=True, args=args)
        parent = self._follow(of.module, tuple(way), 0) if way else of.module
        return Lead((*parent, last), is_outside=False, args=args) if parent is not None else None

    # -- the files ----------------------------------------------------------------------------------------------------------------------------------

    def _of_module(self, module: Path_) -> list[SourceFile]:
        """The files that can hold what stands in a module."""
        if module not in self._in_files:
            self._in_files[module] = [file for file in self._files if file.module == module[: len(file.module)]]
        return self._in_files[module]

    def _is_built(self, file: SourceFile, at: int, beside: Path_ | None = None) -> bool | None:
        """Whether what stands at a place is in the build: by its attributes, and by what it stands in. ``beside``: a module that is in it."""
        is_there = beside is not None and beside[: len(file.module)] == file.module
        said = [True if is_there else self._is_module_built(file.module), self._by_attributes(file, file.begin_of(at), at)]
        for bracket in file.brackets_around(at):
            begin = file.begin_of(bracket)
            said += [self._by_attributes(file, begin, bracket), self._by_attributes(file, *file.inner_attributes(bracket + 1))]
            if (macro := _MACRO.search(file.text, begin, bracket)) is not None:
                said.append(self._by_the_macro(macro[1]))
            elif file.text[begin:bracket].rstrip().endswith("=>"):
                said.append(None)
        return _all_of(said)

    def _is_module_built(self, module: Path_) -> bool | None:
        if module not in self._built:
            self._built[module] = None  # until it is known, for one that leads to itself
            said = [self._is_module_built(module[:-1])]
            declared = [
                self._is_built(file, m.start())
                for file in self._of_module(module[:-1])
                for m in re.finditer(rf"\bmod\s+{re.escape(module[-1])}\s*;", file.text)
                if file.module_at(m.start()) == module[:-1]
            ]
            said.append(None if not declared or None in declared else True in declared)
            for file in self._files:
                if file.module == module:
                    said.append(self._by_attributes(file, *file.inner_attributes(0)))
            self._built[module] = _all_of(said)
        return self._built[module]

    def _by_attributes(self, file: SourceFile, begin: int, end: int) -> bool | None:
        return _all_of([self._holds(f"cfg({inside})") for name, inside in self._attributes(file, begin, end) if name == "cfg"])

    def _attributes(self, file: SourceFile, begin: int, end: int) -> Iterator[tuple[str, str]]:
        """The attributes in a part of a file, each with what it is given; those that a `cfg_attr` puts there with them, unless its condition fails."""
        for m in _ATTRIBUTE.finditer(file.text, begin, end):
            yield from self._read_attribute(file.whole[m.end() : file.end_of(file.text.index("[", m.start()))])

    def _read_attribute(self, written: str) -> Iterator[tuple[str, str]]:
        name, _bracket, inside = written.partition("(")
        name, inside = name.split("=")[0].strip(), inside.rpartition(")")[0]
        if name != "cfg_attr":
            yield name, inside
            return
        condition, *more = _between_commas(inside)
        if self._holds(f"cfg({condition})") is not False:
            for each in more:
                yield from self._read_attribute(each)

    # -- its macros ---------------------------------------------------------------------------------------------------------------------------------

    @cached_property
    def _rules(self) -> dict[str, list[tuple[SourceFile, int, int]]]:
        """Where the rules of each macro of this crate stand."""
        found = defaultdict(list)
        for file in self._files:
            for m in re.finditer(r"\bmacro_rules\s*!\s*(\w+)\s*[({\[]", file.text) if "macro_rules" in file.whole else ():
                found[m[1]].append((file, m.end() - 1, file.end_of(m.end() - 1)))
        return dict(found)

    @cached_property
    def _hands_on(self) -> frozenset[str]:
        """The macros that write no function and no impl: `cfg_net! { .. }` gives back what stands in it."""
        return frozenset(
            name
            for name, places in self._rules.items()
            if not any(re.search(r"\b(?:fn|impl)\b|\w\s*!\s*[({\[]", file.text[begin:end]) for file, begin, end in places)
        )

    @cached_property
    def _writes_no_method(self) -> frozenset[str]:
        """Those that write no `impl $name { .. }` for what they are given, nor hand it to a macro that can."""
        found = {
            name
            for name, places in self._rules.items()
            if not any(
                "$" in m[0].split("impl", 1)[1] and not re.search(r"\bfor\b(?!\s*<)", m[0])
                for file, begin, end in places
                for m in re.finditer(r"\bimpl\b[^;{}]*\{", file.text[begin:end])
            )
        }
        called = {
            name: {n for file, begin, end in self._rules[name] for n, at, _bracket in file.item_macros if begin < at < end}
            for name in found
        }
        while lost := {name for name in found if not called[name] <= found}:
            found -= lost
        return frozenset(found)

    def _by_the_macro(self, name: str) -> bool | None:
        """Whether a macro gives back what stands in it, by the `cfg` that it puts there; None where it writes more, or can leave it out."""
        if name not in self._hands_on or any(
            "$" not in given for file, *at in self._rules[name] for given in file.text[slice(*at)].split("=>")[1:]
        ):
            return None
        return _all_of([self._by_attributes(file, begin + 1, end) for file, begin, end in self._rules[name]])

    # -- where a type is ----------------------------------------------------------------------------------------------------------------------------

    def _types_at(self, path: Path_) -> list[_Type]:
        """The types that a path from outside leads to; the only one of that name where the path is lost on the way to a crate that is not here."""
        module = self._module((), path[:-1])
        found = self._exported(module, path[-1]) if module is not None else []
        if found is None or found:
            return [of for of in found or () if _PUBLIC.search(of.file.before(of.at))]
        public = [
            of
            for file in self._files
            if path[-1] in file.whole
            for of in self._written(file, path[-1])
            if _PUBLIC.search(file.before(of.at))
        ]
        return public if len(public) == 1 else []

    def _head(self, text: str) -> Head:
        """The head of an impl. An argument with a type that this crate has under a name of its own, `struct Vec`, is not read: it is not std's."""

        def read(written):
            if written is None or written[0] != "path":
                return written
            is_std_s = len(written[1]) > 1 and written[1][0] in STD
            return ("path", written[1], tuple(map(read, written[2]))) if is_std_s or not self._has_its_own(written[1][-1]) else None

        head = head_of(text)
        return head._replace(args=tuple(map(read, head.args)))

    def _has_its_own(self, name: str) -> bool:
        """Whether a type of this name stands anywhere in the crate, or a `use` of one that is not std's."""
        if name not in self._own_names:
            of = re.compile(
                rf"\b(?:struct|enum|union|type)\s+{re.escape(name)}\b|\buse\s+(?!(?:::)?(?:std|core|alloc)\b)[^;]*\b{re.escape(name)}\b"
            )
            self._own_names[name] = any(of.search(file.text) for file in self._files if name in file.whole)
        return self._own_names[name]

    def _written(self, file: SourceFile, name: str) -> list[_Type]:
        """The types of a name in a file, in no function and no impl, that the build can have."""
        key = file, name
        if key not in self._types_in:
            self._types_in[key] = [
                _Type(file, m.start(), name, file.module_at(m.start()))
                for m in re.finditer(rf"\b(?:struct|enum|union|type)\s+{re.escape(name)}\b", file.text)
                if not any(re.search(r"\b(?:impl|trait)\b|\bfn\s", head) for head in file.around(m.start()))
                and self._is_built(file, m.start()) is not False
            ]
        return self._types_in[key]

    def _module(self, base: Path_, path: Path_, steps: int = 0) -> Path_ | None:
        """The module at a path, also where a `pub use` leads to it; None where it is none of this crate."""
        for name in path:
            if self._is_module((*base, name)):
                base = (*base, name)
                continue
            at = base, name, steps
            if at not in self._led:
                self._led[at] = next(
                    (
                        found
                        for of, _named in self._uses(base, name)
                        if steps < _MOST_STEPS and (found := self._follow(base, of, steps)) is not None
                    ),
                    None,
                )
            led = self._led[at]
            if led is None:
                return None
            base = led
        return base

    def _is_module(self, module: Path_) -> bool:
        if module not in self._modules:
            self._modules[module] = any(file.module[: len(module)] == module for file in self._files) or any(
                file.module_at(m.end()) == module[:-1]
                for file in self._of_module(module[:-1])
                for m in re.finditer(rf"\bmod\s+{re.escape(module[-1])}\s*(?=\{{)", file.text)
            )
        return self._modules[module]

    def _follow(self, module: Path_, path: Path_, steps: int) -> Path_ | None:
        """The module that a path written in ``module`` leads to."""
        base = module
        while path and path[0] in _WITHIN_THE_CRATE:
            base = () if path[0].endswith("crate") else base[:-1] if path[0] == "super" else base
            path = path[1:]
        return self._module(base, path, steps + 1)

    def _uses(self, module: Path_, name: str, *, is_public: bool = True) -> list[tuple[Path_, bool]]:
        """The paths of each `pub use` of a module, or of any `use`, that can give the name; and whether it does so by the name, not by a glob."""
        return [(of, by == name) for by in (name, "*") for of in self._uses_by(module, by, is_public=is_public)]

    def _uses_by(self, module: Path_, by: str, *, is_public: bool) -> list[Path_]:
        """Those that give one name, or the globs, `*`, in the order of the source."""
        key = module, by, is_public
        if key not in self._used:
            self._used[key] = [
                of
                for file in self._of_module(module)
                for at, of in file.uses_by(by, is_public=is_public).get(module, ())
                if self._is_built(file, at) is not False
            ]
        return self._used[key]

    def _exported(self, module: Path_, name: str, steps: int = 0) -> list[_Type] | None:
        """The types that a module gives under a name: its own, and through each `pub use`; None where one of these leads out of the crate."""
        at = module, name, steps
        if at not in self._given:
            self._given[at] = self._read_exported(module, name, steps)
        return self._given[at]

    def _read_exported(self, module: Path_, name: str, steps: int) -> list[_Type] | None:
        found = [of for file in self._of_module(module) if name in file.whole for of in self._written(file, name) if of.module == module]
        if found or steps > _MOST_STEPS:
            return found
        is_lost = False
        for of, by_name in self._uses(module, name):
            if found and not by_name:
                break
            parent = self._follow(module, of[:-1] if by_name else of, steps)
            given = self._exported(parent, of[-1] if by_name else name, steps + 1) if parent is not None else None
            is_lost |= given is None or (by_name and not given)
            found += [each for each in given or () if each not in found]
        return None if is_lost and not found else found

    # -- what it has --------------------------------------------------------------------------------------------------------------------------------

    def _impls(self, of: _Type, name: str) -> tuple[Impl, ...] | None:
        if of.file.text.startswith("type", of.at):
            return None
        found = list[Impl]()
        names = {**{other: is_each for other, (is_each, _places) in self._other_names(of.name).items()}, of.name: True}
        for file in self._files:
            if name not in file.whole or not any(each in file.whole for each in names):
                continue
            for m in re.finditer(rf"\bfn\s+{re.escape(name)}\b", file.text):
                is_built = self._is_built(file, m.start(), beside=of.module)
                impl = self._impl_around(file, m.start())
                if impl is None or impl.name not in names or is_built is False or not _PUBLIC.search(file.before(m.start())):
                    continue  # of a module, of a trait or of another type; one that is not there, or that no other crate can call
                is_for_it = self._is_for(impl, file.module_at(m.start()), of)
                if is_for_it is None:
                    return None
                if not is_for_it:
                    continue
                is_for_each = names.get(impl.name, True)
                found.append(Impl(self._head(impl.head), {name: _method(file.text, m.start(), is_sure=is_built is True and is_for_each)}))
        return tuple(found) if found or self._shows_all(of) else None

    def _is_for(self, impl: _Written, module: Path_, of: _Type) -> bool | None:
        """Whether an impl in a module is for this type, by the path that it writes; None where that is not known. The only type of that name is meant."""
        others = [each for each in self._of_that_name(impl.name) if (each.file, each.at) != (of.file, of.at)]
        if impl.name != of.name:  # by another name: that one has to stand where the impl does
            _is_for_each, places = self._other_names(of.name)[impl.name]
            return True if module in places or not others else False if any(each.module == module for each in others) else None
        if not others:
            return True
        if not impl.path and any(each.module == module for each in (*others, of)):
            return of.module == module
        for path, by_name in [((*impl.path, impl.name), True)] if impl.path else self._uses(module, impl.name, is_public=False):
            parent = self._follow(module, path[:-1] if by_name else path, 0)
            found = self._exported(parent, path[-1] if by_name else impl.name) if parent is not None else None
            if found:
                return of in found
        return None

    def _other_names(self, name: str) -> dict[str, tuple[bool, set[Path_]]]:
        """What else the crate calls a type, `use net::Sock as Renamed;`, whether that is each such type, as `type Pair = Sock<u8>;` is not, and the
        modules that call it so."""
        if name not in self._called:
            alias = re.compile(
                rf"\btype\s+(\w+)[^=;{{}}]*=\s*(?:\w+\s*::\s*)*{re.escape(name)}\b(?!\s*::)\s*(<?)|\b{re.escape(name)}\s+as\s+(\w+)"
            )
            found = dict[str, tuple[bool, set[Path_]]]()
            for file in self._files:
                for m in alias.finditer(file.text) if name in file.whole else ():
                    if (other := m[1] or m[3]) not in (name, "_"):
                        is_each, places = found.get(other, (True, set()))
                        found[other] = is_each and not m[2], {*places, file.module_at(m.start())}
            self._called[name] = found
        return self._called[name]

    def _of_that_name(self, name: str) -> list[_Type]:
        return [of for file in self._files if name in file.whole for of in self._written(file, name)]

    def _impl_around(self, file: SourceFile, at: int) -> _Written | None:
        """The `impl` that a function stands in, behind the macros that only hand it on."""
        for head in reversed(file.around(at)):
            macro = _MACRO.search(head)
            if macro is None or macro[1] not in self._hands_on:
                return _impl_of(head)
        return None

    def _shows_all(self, of: _Type) -> bool:
        if of not in self._all_shown:
            self._all_shown[of] = self._is_all_here and not self._can_have_more(of)
        return self._all_shown[of]

    @cached_property
    def _is_all_here(self) -> bool:
        """Whether no code of the crate stands where nobody looks: in a file that a build makes, or in one beside `src`."""
        for file in self._files:
            for m in re.finditer(r"#\s*\[\s*path\s*=", file.text) if "#[path" in file.whole or "path =" in file.whole else ():
                if (
                    ".." in file.whole[m.end() : file.end_of(file.text.index("[", m.start()))]
                    and self._is_built(file, m.end()) is not False
                ):
                    return False
            for macro, at, bracket in file.item_macros if "include!" in file.whole else ():
                written = file.whole[bracket + 1 : file.end_of(bracket)].strip()
                is_a_file_here = re.fullmatch(r'"(?:\w+/)*\w+\.rs"', written) is not None
                if (
                    macro == "include"
                    and not is_a_file_here
                    and not any("macro_rules" in head for head in file.around(at))
                    and self._is_built(file, at) is not False
                ):
                    return False
        return True

    def _can_have_more(self, of: _Type) -> bool:
        """Whether something other than an `impl` that stands here can give the type a method."""
        name = re.escape(of.name)
        heads = [(of.file, of.file.begin_of(of.at), of.at)]
        for file in self._files:
            if of.name not in file.whole or self._is_module_built(file.module) is False:
                continue
            for m in re.finditer(rf"\bimpl\b[^;{{}}]*\b{name}\b[^;{{}}]*\{{", file.text):
                if (impl := _impl_of(m[0][:-1])) is None or impl.name != of.name or self._is_built(file, m.start()) is False:
                    continue
                if re.search(r"\bfn\s*\$", file.text[m.end() : file.end_of(m.end() - 1)]):
                    return True
                heads.append((file, file.begin_of(m.start()), m.start()))
            for macro, at, bracket in file.item_macros:
                if macro == "macro_rules" or macro in self._hands_on:
                    continue
                impl = self._impl_around(file, at)
                is_given = (
                    macro not in self._writes_no_method and re.search(rf"\b{name}\b", file.text[bracket : file.end_of(bracket)]) is not None
                )
                if (is_given or (impl is not None and impl.name == of.name)) and self._is_built(file, at) is not False:
                    return True
        for file, begin, end in heads:
            for attribute, inside in self._attributes(file, begin, end):
                derived = (
                    {word.strip().rsplit("::", 1)[-1] for word in inside.split(",") if word.strip()} if attribute == "derive" else set()
                )
                is_known = attribute in _ATTRIBUTES or attribute.startswith(_TOOLS)
                if not is_known or not derived <= _DERIVES:
                    return True
        return False


def _all_of(said: list[bool | None]) -> bool | None:
    return False if False in said else None if None in said else True


class _Written(NamedTuple):
    """An `impl<T> net::Sock<T>` of a type's own methods."""

    path: Path_  # `net`
    name: str
    head: str


def _impl_of(head: str) -> _Written | None:
    """The `impl` that a block has before it; None for a trait's, and for what is no impl."""
    begin = re.search(r"\bimpl\b", head)
    if begin is None or _FUNCTION.search(head):
        return None
    rest = head[begin.end() :].strip()
    if rest.startswith("<"):
        rest = rest[closing(rest) + 1 :]
    of = re.match(r"\s*((?:\$?\w+\s*::\s*)*)(\w+)", rest)
    if of is None or re.search(r"\bfor\b(?!\s*<)", re.split(r"\bwhere\b", rest)[0]):
        return None
    return _Written(tuple(part for part in re.split(r"\s*::\s*", of[1]) if part), of[2], head[begin.start() :])


def _method(text: str, at: int, *, is_sure: bool) -> Method:
    """The function that begins at ``at``, with how it takes its `self`."""
    first = re.compile(r"fn\s+\w+\s*").match(text, at)
    begin = first.end() if first is not None else at
    if text[begin : begin + 1] == "<":
        begin += closing(text[begin : begin + 4000]) + 1
    taken = re.compile(r"\s*\(\s*(?:#\s*\[[^\]]*\]\s*)*(&\s*(?:'\w+\s+)?(mut\s+)?)?(?:mut\s+)?self\b\s*(:)?").match(text, begin)
    if taken is None or taken[3]:
        return Method(taken is not None, None, is_sure=is_sure)
    return Method(has_self=True, takes=() if taken[1] is None else (taken[2] is not None,), is_sure=is_sure)


def _between_commas(text: str) -> list[str]:
    found, depth, begin = [], 0, 0
    for at, letter in enumerate(text + ","):
        depth += (letter in "([{") - (letter in ")]}")
        if letter == "," and depth == 0:
            found.append(text[begin:at].strip())
            begin = at + 1
    return [part for part in found if part]


def _use_paths(tree: str, before: Path_ = ()) -> Iterator[tuple[Path_, str]]:
    """`net::{self, Sock as S, udp::*}`: each path, and the name that it gives; `*` for a glob, whose path is the module."""
    tree = tree.strip()
    if (begin := tree.find("{")) >= 0:
        path = (*before, *(part for part in re.split(r"\s*::\s*", tree[:begin].strip()) if part))
        for each in _between_commas(tree[begin + 1 : tree.rfind("}")]):
            yield from _use_paths(each, path)
        return
    of, _as, name = (part.strip() for part in tree.partition(" as "))
    path = (*before, *(part for part in re.split(r"\s*::\s*", of) if part))
    if path[-1:] in (("*",), ("self",)) and len(path) > 1:
        yield path[:-1], "*" if path[-1] == "*" else name or path[-2]
    elif path:
        yield path, name or path[-1]


class SourceFile:
    def __init__(self, whole: str, path: Path) -> None:
        self.whole = whole
        *folders, last = path.with_suffix("").parts
        self.module = tuple(folders if last in ("mod", "lib") else (*folders, last))
        self._uses: dict[bool, dict[str, list[tuple[int, Path_]]]] = {}
        self._uses_in: dict[tuple[str, bool], dict[Path_, list[tuple[int, Path_]]]] = {}

    def uses_by(self, name: str, *, is_public: bool) -> dict[Path_, list[tuple[int, Path_]]]:
        """By the module where it stands: the place and the path of each `pub use`, or of any `use`, that gives a name, `*` for the globs."""
        if is_public not in self._uses:
            self._uses[is_public] = found = defaultdict[str, list[tuple[int, Path_]]](list)
            for m in re.finditer(r"\bpub\s+use\s+([^;]*);" if is_public else r"\buse\s+([^;]*);", self.text):
                for of, by in _use_paths(m[1].replace(WITHIN, ";")):
                    found[by].append((m.start(), of))
        if name not in self._uses[is_public]:
            return {}
        if (name, is_public) not in self._uses_in:
            self._uses_in[name, is_public] = by_module = defaultdict[Path_, list[tuple[int, Path_]]](list)
            for at, of in self._uses[is_public][name]:
                by_module[self.module_at(at)].append((at, of))
        return self._uses_in[name, is_public]

    @cached_property
    def text(self) -> str:
        """The file with blanks for its comments and strings: each place is where it was."""
        text = _SKIPPED.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), self.whole)
        for _deep in range(3):  # `[[u8; 4]; 2]`
            text = re.sub(
                r"\[[^\[\]{};]*;[^\[\]{};]*\]", lambda m: m[0].replace(";", WITHIN).replace("[", "\x01").replace("]", "\x02"), text
            )
        return text.replace("\x01", "[").replace("\x02", "]")

    @cached_property
    def _brackets(self) -> tuple[list[int], list[tuple[int, ...]], dict[int, int]]:
        """Each bracket with those that are open behind it, and where each is closed."""
        at, held, ends = [0], list[tuple[int, ...]]([()]), dict[int, int]()
        now: tuple[int, ...] = ()
        for m in re.finditer(r"[(){}\[\]]", self.text):
            if m[0] in "({[":
                now = (*now, m.start())
            elif now:
                ends[now[-1]] = m.start()
                now = now[:-1]
            at.append(m.start())
            held.append(now)
        return at, held, ends

    @cached_property
    def _marks(self) -> list[int]:
        """Where an item can have ended, or a block have begun."""
        return [m.start() for m in re.finditer("[;{}]", self.text)]

    @cached_property
    def item_macros(self) -> list[tuple[str, int, int]]:
        """The macros that stand where an item does, none in a function and none as a value: the name, where it begins, and its bracket."""
        return [
            (m[1], m.start(), m.end() - 1)
            for m in re.finditer(r"\b(\w+)\s*!\s*\w*\s*[({\[]", self.text)
            if "=" not in self.before(m.start()).rpartition("=>")[2] and not any(map(_FUNCTION.search, self.around(m.start())))
        ]

    def end_of(self, bracket: int) -> int:
        return self._brackets[2].get(bracket, len(self.text))

    def begin_of(self, at: int) -> int:
        """Where the item begins that a place is in the head of."""
        marks = self._marks
        before = bisect_left(marks, at)
        return marks[before - 1] + 1 if before else 0

    def inner_attributes(self, begin: int) -> tuple[int, int]:
        """The part with the `#![..]` that a file or a block begins with."""
        end = begin
        while (m := _INNER.match(self.text, end)) is not None:
            end = self.end_of(m.end() - 1) + 1
        return begin, end

    def before(self, at: int) -> str:
        return self.text[self.begin_of(at) : at]

    def brackets_around(self, at: int) -> tuple[int, ...]:
        starts, held, _ends = self._brackets
        return held[bisect_right(starts, at - 1) - 1] if at > 0 else ()

    def around(self, at: int) -> list[str]:
        """What stands before each bracket that a place is in, the innermost last: `impl<T> Arc<T>`."""
        return [self.before(bracket) for bracket in self.brackets_around(at)]

    def module_at(self, at: int) -> Path_:
        """The module that a place is in, with those that are written in the file."""
        return (*self.module, *(m[1] for head in self.around(at) if (m := re.search(r"\bmod\s+(\w+)\s*$", head)) is not None))
