"""Whether a preprocessor condition holds in a default build: True, False, or None when it depends on what this
cannot know.

A default build is one on a typical host, with no option passed: a GCC-compatible compiler (`__GNUC__` 4), C17,
little-endian, not Windows. It compiles one file, and sees the headers that file includes. So `defined(NAME)` is
false for a name the repository defines only in headers the file does not include (lua's `LUAI_ASSERT`, in the test
build's ltests.h), and for one in the repository's own macro namespace (its prefix, `RAX_` in `RAX_DEBUG_MSG`, starts
a macro the repository defines) that it never defines: a build option. When the repository's definitions of a name
are given, with the conditions around each, `defined(NAME)` is read from them: true if one surely compiles, false if
none can (lua defines `LUA_USE_C89` only under `#if defined(LUA_USE_WINDOWS)`, itself only under `_WIN32`). Inside
the conditions of a name's own definitions, `defined(NAME)` is false: `#if !defined(X)` / `#define X 0` gives a default.
Nor does a condition see the definitions inside the block it opens, which come after it: lua.c's
`#if !defined(lua_readline)` guards the `#define`s of lua_readline and lua_saveline in its branches.
A name's value is that of its one definition that surely compiles, read the same way (lua's `LUA_FLOAT_TYPE` is
`LUA_FLOAT_DEFAULT`, which is `LUA_FLOAT_DOUBLE`, which is 2); a name known to be undefined is 0, as in C. Any other
name is unknown: one a header the file includes defines in a way this cannot settle, one the implementation reserves
(`__clang__`, `__linux__`), or a system header's (`HUGE_VAL`). Numbers and character literals (`'A' == 65`) are read.
Unknowns propagate as in three-valued logic: `0 && x` is false whatever `x` is. Calls use it to choose among a macro's
definitions in `#if` branches (cfamily_calls.py).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from typing import NamedTuple, cast

from pipeline.source import python_literal

Value = int | None  # an integer, or unknown; truth is nonzero

# the host's macros a condition reads (values as GCC and clang define them); None: known to be undefined there
_HOST: dict[str, int | None] = {
    "__GNUC__": 4,
    "__STDC__": 1,
    "__STDC_VERSION__": 201710,
    "__STDC_HOSTED__": 1,
    "__CHAR_BIT__": 8,
    "BYTE_ORDER": 1234,
    "__BYTE_ORDER": 1234,
    "__BYTE_ORDER__": 1234,
    "LITTLE_ENDIAN": 1234,
    "__LITTLE_ENDIAN": 1234,
    "__ORDER_LITTLE_ENDIAN__": 1234,
    "BIG_ENDIAN": 4321,
    "__BIG_ENDIAN": 4321,
    "__ORDER_BIG_ENDIAN__": 4321,
    "__ATOMIC_RELAXED": 0,
    "__ATOMIC_SEQ_CST": 5,
    "__STDC_NO_ATOMICS__": None,
    "__cplusplus": None,
    "_WIN32": None,
    "_WIN64": None,
    "_MSC_VER": None,
    "NDEBUG": None,  # assertions on: it is a build option (`-DNDEBUG`), and a default build passes none
}
_TOKEN = re.compile(r"\s*(?:(defined)\b|([A-Za-z_]\w*)|(0[xX][0-9a-fA-F]+|\d+)[uUlL]*|('(?:\\.|[^'\\])')|(&&|\|\||[=!<>]=|[!<>()]))")
_KINDS = ("defined", "name", "number", "char", "op")
_COMPARE: dict[str, Callable[[int, int], bool]] = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    ">=": lambda a, b: a >= b,
}
_RESERVED = re.compile(r"_[A-Z_]")
_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9]*_")


class MacroDef(NamedTuple):
    """One `#define` of a name: the file, the `#if` conditions around it, and an object-like macro's replacement text
    (None for a function-like one)."""

    path: str
    conditions: tuple[str, ...]
    body: str | None


class _Unreadable(Exception):
    """A token this evaluator does not read (arithmetic, a character literal): the condition is unknown."""


class DefaultBuild:
    """The default build of one repository, from the files that define each of its macro names."""

    def __init__(self, macro_files: Mapping[str, Iterable[str]], definitions: Mapping[str, Iterable[MacroDef]] | None = None) -> None:
        self.files = {name: frozenset(paths) for name, paths in macro_files.items()}
        self.prefixes = frozenset(m.group() for m in map(_PREFIX.match, self.files) if m is not None)
        self.definitions = {name: tuple(defs) for name, defs in (definitions or {}).items()}
        self._within: set[str] = set()  # the names whose own definitions are being read
        self._block: tuple[str, tuple[str, ...]] | None = None  # the file and conditions down to the one being read
        self._compiles: dict[tuple, bool | None] = {}
        self._assume_options = True  # a build option (a namespace name never defined) is undefined; else unknown

    def holds(self, condition: str, sees: frozenset[str] | None = None) -> bool | None:
        """Whether ``condition`` (an `#if` expression; `!(..)` for an `#else`) holds, or None if unknown, in a file
        that sees the files ``sees`` (itself and its include closure; None: any file)."""
        text = re.sub(r"/\*.*?\*/|//[^\n]*|\\\n|\\", " ", condition, flags=re.DOTALL)
        try:
            parser = _Parser(_tokens(text), lambda name: self.defined(name, sees), lambda name: self.value(name, sees))
            value = parser.disjunction()
            if parser.pos != len(parser.tokens):
                return None
        except (_Unreadable, IndexError):
            return None
        return None if value is None else value != 0

    def defined(self, name: str, sees: frozenset[str] | None = None) -> Value:
        """`defined(name)`: 1 or 0, or None if unknown."""
        if name in _HOST:
            return int(_HOST[name] is not None)
        if name in self.definitions:
            return self._defined_by(name, sees)
        if name in self.files:
            return None if sees is None or self.files[name] & sees else 0
        prefix = _PREFIX.match(name)
        option = not _RESERVED.match(name) and prefix is not None and prefix.group() in self.prefixes
        return 0 if option and self._assume_options else None

    def value(self, name: str, sees: frozenset[str] | None = None) -> Value:
        """A name's value in a condition: the host's, 0 if it is surely undefined, or that of its one definition that
        surely compiles; None if unknown."""
        if name in _HOST:
            return _HOST[name] or 0
        if self.defined(name, sees) == 0:
            return 0
        body = self._compiled_body(name, sees)
        return None if body is None else self._evaluate(name, body, sees)

    def _compiled_body(self, name: str, sees: frozenset[str] | None) -> str | None:
        """The replacement text of the one definition of ``name`` that surely compiles, if exactly one may."""
        if name in self._within or name not in self.definitions:
            return None
        live = [(d, c) for d in self._seen(name, sees) if (c := self._compiled(name, d, sees)) is not False]
        return live[0][0].body if len(live) == 1 and live[0][1] is True else None

    def _defined_by(self, name: str, sees: frozenset[str] | None) -> Value:
        """`defined(name)` from its definitions: inside their own conditions false (it is not defined before them)."""
        if name in self._within:
            return 0
        seen = self._seen(name, sees)
        if not seen:
            return 0 if sees is not None else None
        states = [self._compiled(name, d, sees) for d in seen]
        if True in states or not all(s is False for s in states):
            return 1 if True in states else None
        return 0 if self._surely_none(name, seen, sees) else None

    def _surely_none(self, name: str, seen: list[MacroDef], sees: frozenset[str] | None) -> bool:
        """Whether no definition compiles even with build options unknown: undefined because the host is not Windows,
        say, and not because no `-D` is passed (lua's makefile passes `-DLUA_USE_LINUX`, which defines
        `LUA_USE_POSIX`)."""
        held, self._assume_options = self._assume_options, False
        try:
            return all(self._compiled(name, d, sees) is False for d in seen)
        finally:
            self._assume_options = held

    def _seen(self, name: str, sees: frozenset[str] | None) -> list[MacroDef]:
        return [d for d in self.definitions[name] if (sees is None or d.path in sees) and not self._after(d)]

    def _after(self, d: MacroDef) -> bool:
        """Whether ``d`` is inside the block whose condition is being read (in any of its branches), so after it."""
        if self._block is None:
            return False
        path, conditions = self._block
        depth = len(conditions) - 1
        return (
            d.path == path
            and len(d.conditions) > depth
            and d.conditions[:depth] == conditions[:depth]
            and _one_if(d.conditions[depth], conditions[depth])
        )

    def compiles(
        self, name: str | None, conditions: tuple[str, ...], sees: frozenset[str] | None = None, path: str | None = None
    ) -> bool | None:
        """Whether a definition under ``conditions`` is compiled: all of them hold. For a macro's definition, ``name``
        is that macro, which its own conditions read as not yet defined; ``path``, its file, whose definitions inside
        a condition's block that condition does not see."""
        key = (name, conditions, sees, path, frozenset(self._within), self._assume_options)
        if key not in self._compiles:
            held = self._block
            if name is not None:
                self._within.add(name)
            try:
                states = []
                for depth, condition in enumerate(conditions):
                    self._block = None if path is None else (path, conditions[: depth + 1])
                    states.append(self.holds(condition, sees))
            finally:
                self._within.discard(name or "")
                self._block = held
            self._compiles[key] = False if False in states else (None if None in states else True)
        return self._compiles[key]

    def _compiled(self, name: str, d: MacroDef, sees: frozenset[str] | None) -> bool | None:
        return self.compiles(name, d.conditions, sees, d.path)

    def _evaluate(self, name: str, body: str, sees: frozenset[str] | None) -> Value:
        self._within.add(name)
        try:
            parser = _Parser(_tokens(body), lambda n: self.defined(n, sees), lambda n: self.value(n, sees))
            result = parser.disjunction()
            return result if parser.pos == len(parser.tokens) else None
        except (_Unreadable, IndexError):
            return None
        finally:
            self._within.discard(name)


def _one_if(a: str, b: str) -> bool:
    """Whether two branch conditions are the same `#if`'s: the same, or one the `#else` of the other."""
    return a == b or a == f"!({b})" or b == f"!({a})"


def _tokens(text: str) -> list[tuple[str, str]]:
    """(kind, text) pairs: kind is `defined`, `name`, `number`, `char` or `op`."""
    out, pos = [], 0
    while pos < len(text.rstrip()):
        m = _TOKEN.match(text, pos)
        if m is None:
            raise _Unreadable(text[pos:])
        kind = next(k for k, g in zip(_KINDS, m.groups(), strict=True) if g is not None)
        out.append((kind, m.group(m.lastindex or 0)))
        pos = m.end()
    return out


class _Parser:
    """Recursive descent over `||`, `&&`, comparisons and unary `!`, with unknown values carried through."""

    def __init__(self, tokens: list[tuple[str, str]], defined: Callable[[str], Value], value: Callable[[str], Value]) -> None:
        self.tokens, self.defined_, self.value_, self.pos = tokens, defined, value, 0

    def _take(self, op: str) -> bool:
        if self.pos < len(self.tokens) and self.tokens[self.pos] == ("op", op):
            self.pos += 1
            return True
        return False

    def disjunction(self) -> Value:
        value = self.conjunction()
        while self._take("||"):
            right = self.conjunction()
            value = 1 if value or right else (None if value is None or right is None else 0)
        return value

    def conjunction(self) -> Value:
        value = self.comparison()
        while self._take("&&"):
            right = self.comparison()
            value = 0 if value == 0 or right == 0 else (None if value is None or right is None else 1)
        return value

    def comparison(self) -> Value:
        value = self.unary()
        while self.pos < len(self.tokens) and self.tokens[self.pos][1] in _COMPARE:
            op = self.tokens[self.pos][1]
            self.pos += 1
            right = self.unary()
            value = None if value is None or right is None else int(_COMPARE[op](value, right))
        return value

    def unary(self) -> Value:
        if self._take("!"):
            value = self.unary()
            return None if value is None else int(value == 0)
        if self._take("("):
            value = self.disjunction()
            if not self._take(")"):
                raise _Unreadable("(")
            return value
        return self.atom()

    def atom(self) -> Value:
        kind, text = self.tokens[self.pos]
        self.pos += 1
        if kind == "number":
            return int(text, 0) if not text.startswith("0") or text == "0" or text[1] in "xX" else int(text, 8)
        if kind == "name":
            return self.value_(text)
        if kind == "char":
            return ord(cast(str, python_literal(text))[0])
        if kind == "defined":
            return self.defined()
        raise _Unreadable(text)

    def defined(self) -> Value:
        """`defined NAME` or `defined(NAME)`."""
        paren = self._take("(")
        kind, name = self.tokens[self.pos]
        self.pos += 1
        if kind != "name" or (paren and not self._take(")")):
            raise _Unreadable(name)
        return self.defined_(name)
