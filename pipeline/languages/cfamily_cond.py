"""Whether a preprocessor condition holds in a default build: True, False, or None when it depends on what this
cannot know.

A default build is one on a typical host, with no option passed: a GCC-compatible compiler (`__GNUC__` 4), C17,
little-endian, not Windows. It compiles one file, and sees the headers that file includes. So `defined(NAME)` is
false for a name the repository defines only in headers the file does not include (lua's `LUAI_ASSERT`, in the test
build's ltests.h), and for one in the repository's own macro namespace (its prefix, `RAX_` in `RAX_DEBUG_MSG`, starts
a macro the repository defines) that it never defines: a build option. Any other name is unknown: one a header the
file includes defines (whether it is depends on where), one the implementation reserves (`__clang__`, `__linux__`),
or a system header's (`HUGE_VAL`). So is any value but the host's and numbers. Unknowns propagate as in three-valued
logic: `0 && x` is false whatever `x` is. Calls use it to choose among a macro's definitions in `#if` branches
(cfamily_calls.py).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping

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
_TOKEN = re.compile(r"\s*(?:(defined)\b|([A-Za-z_]\w*)|(0[xX][0-9a-fA-F]+|\d+)[uUlL]*|(&&|\|\||[=!<>]=|[!<>()]))")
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


class _Unreadable(Exception):
    """A token this evaluator does not read (arithmetic, a character literal): the condition is unknown."""


class DefaultBuild:
    """The default build of one repository, from the files that define each of its macro names."""

    def __init__(self, macro_files: Mapping[str, Iterable[str]]) -> None:
        self.files = {name: frozenset(paths) for name, paths in macro_files.items()}
        self.prefixes = frozenset(m.group() for m in map(_PREFIX.match, self.files) if m is not None)

    def holds(self, condition: str, sees: frozenset[str] | None = None) -> bool | None:
        """Whether ``condition`` (an `#if` expression; `!(..)` for an `#else`) holds, or None if unknown, in a file
        that sees the files ``sees`` (itself and its include closure; None: any file)."""
        text = re.sub(r"/\*.*?\*/|//[^\n]*|\\\n|\\", " ", condition, flags=re.DOTALL)
        try:
            parser = _Parser(_tokens(text), lambda name: self.defined(name, sees))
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
        if name in self.files:
            return None if sees is None or self.files[name] & sees else 0
        prefix = _PREFIX.match(name)
        return None if _RESERVED.match(name) or prefix is None or prefix.group() not in self.prefixes else 0


def _tokens(text: str) -> list[tuple[str, str]]:
    """(kind, text) pairs: kind is `defined`, `name`, `number` or `op`."""
    out, pos = [], 0
    while pos < len(text.rstrip()):
        m = _TOKEN.match(text, pos)
        if m is None:
            raise _Unreadable(text[pos:])
        kind = next(k for k, g in zip(("defined", "name", "number", "op"), m.groups(), strict=True) if g is not None)
        out.append((kind, m.group(m.lastindex or 0)))
        pos = m.end()
    return out


class _Parser:
    """Recursive descent over `||`, `&&`, comparisons and unary `!`, with unknown values carried through."""

    def __init__(self, tokens: list[tuple[str, str]], defined: Callable[[str], Value]) -> None:
        self.tokens, self.defined_, self.pos = tokens, defined, 0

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
            return _HOST.get(text) if text in _HOST else None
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
