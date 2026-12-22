"""``x IN list`` in a form that Kuzu 0.11.3 tests on the right row.

Kuzu reads rows in batches of up to 2,048. A filter leaves behind the positions of the rows that passed. For a condition
whose outermost step has no select code of its own, such as ``x IN $list``, it does not write the position when the batch
has one row (``ExpressionEvaluator::updateSelectedPos``), and then uses the one that an earlier batch left there. So the
query returns another row. Kuzu is archived: 0.11.3 is the last.

``NOT`` has correct select code, as ``AND``, ``OR``, comparisons, null checks and string matches have. So ``x IN $list``
is sent as ``NOT NOT (x IN $list)``. That means the same, also for null, and Kuzu plans it the same way.

The conditions are found by reading what follows ``WHERE`` as Kuzu's grammar does (``src/antlr4/Cypher.g4``, v0.11.3).
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import NamedTuple

_TOKEN = re.compile(
    r"""(?P<space>(?:\s|/\*.*?\*/|//[^\r\n]*)+)
      | (?P<value>'(?:[^'\\]|\\.)*' | "(?:[^"\\]|\\.)*" | \$\w+ | `[^`]*` | \d+(?:\.\d+)?)
      | (?P<word>[^\W\d]\w*)
      | (?P<sign><>|<=|>=|=~|.)""",
    re.VERBOSE | re.DOTALL,
)
_CLOSES = {"(": ")", "[": "]", "{": "}"}
#: The operators that Kuzu tests on the right row, also when ``IN`` is inside them.
_SAFE = frozenset({"NOT", "OR", "XOR", "IS", "STARTS", "ENDS", "CONTAINS", "=~", "=", "<>", "<", "<=", ">", ">="})
_INFIX = _SAFE - {"NOT", "IS"} | {"AND", "IN", "+", "-", "*", "/", "%", "^"}


class _Token(NamedTuple):
    kind: str  # value, word, name (a word that cannot be a keyword: it follows a dot) or sign
    text: str  # words in upper case
    start: int
    end: int


class _Unreadable(Exception):
    """The query has something that this reader does not know."""


def with_safe_conditions(cypher: str) -> str:
    """``cypher`` with each ``x IN list`` that Kuzu could test on the wrong row inside ``NOT NOT (...)``.

    A query that this reader does not know comes back as it is.
    """
    try:
        return _rewritten(cypher)
    except (_Unreadable, IndexError):  # the second: the text ends too early
        return cypher


@lru_cache(maxsize=512)
def _rewritten(cypher: str) -> str:
    # Insert at each end by itself, because a condition can lie inside another: `COUNT { ... WHERE a IN $x } IN [1, 2]`.
    inserts = sorted(insert for start, end in _Reader(cypher).unsafe() for insert in ((start, "NOT NOT ("), (end, ")")))
    parts, done = [], 0
    for at, text in inserts:
        parts += [cypher[done:at], text]
        done = at
    return "".join([*parts, cypher[done:]])


class _Reader:
    def __init__(self, cypher: str) -> None:
        self.tokens: list[_Token] = []
        for m in _TOKEN.finditer(cypher):
            kind = str(m.lastgroup)
            if kind == "word" and self.tokens and self.tokens[-1].text == ".":
                kind = "name"
            if kind != "space":
                self.tokens.append(_Token(kind, m.group().upper() if kind == "word" else m.group(), m.start(), m.end()))
        self.closing: dict[int, int] = {}
        opened: list[int] = []
        for i, token in enumerate(self.tokens):
            if token.kind != "sign":
                continue
            if token.text in _CLOSES:
                opened.append(i)
            elif token.text in _CLOSES.values():
                if not opened or _CLOSES[self.tokens[opened[-1]].text] != token.text:
                    raise _Unreadable
                self.closing[opened.pop()] = i
        if opened:
            raise _Unreadable

    def unsafe(self) -> list[tuple[int, int]]:
        """Where each condition to rewrite starts and ends in the text."""
        found: list[tuple[int, int]] = []
        for i in range(len(self.tokens)):
            if self._word(i) == "WHERE" and self._sign(i - 1) != ":" and self._sign(i + 1) != ":":  # not a label or a key
                end = self._condition(i + 1, found)
                if self._sign(end) not in {"", ")", "]", "}", "|", ";"}:
                    raise _Unreadable
        return [(self.tokens[a].start, self.tokens[b - 1].end) for a, b in found]

    def _condition(self, start: int, found: list[tuple[int, int]]) -> int:
        """Read the condition at ``start`` and add what is unsafe in it. Kuzu makes a filter of every part that ``AND``
        joins, so each is looked at by itself. Returns where the condition ends."""
        end, operators = self._expression(start)
        if {name for name, _ in operators} & {"OR", "XOR"}:
            return end
        cuts = [i for name, i in operators if name == "AND"]
        for a, b in zip([start, *(i + 1 for i in cuts)], [*cuts, end]):
            own = {name for name, i in operators if a <= i < b}
            if self._sign(a) == "(" and self.closing[a] == b - 1:  # Kuzu drops the parentheses
                if self._condition(a + 1, found) != b - 1:
                    raise _Unreadable
            elif "IN" in own and not own & _SAFE:
                found.append((a, b))
        return end

    def _expression(self, i: int) -> tuple[int, list[tuple[str, int]]]:
        """Where the expression at ``i`` ends, and its own operators (not those inside brackets), each with its place."""
        operators: list[tuple[str, int]] = []
        while True:
            while self._word(i) == "NOT" or self._sign(i) == "-":
                operators.append((self.tokens[i].text, i))
                i += 1
            i = self._operand(i)
            if self._word(i) == "IS":
                operators.append(("IS", i))
                i += 3 if self._word(i + 1) == "NOT" else 2
            name = self._word(i) or self._sign(i)
            if name not in _INFIX:
                return i, operators
            operators.append((name, i))
            i += 2 if name in {"STARTS", "ENDS"} else 1

    def _operand(self, i: int) -> int:
        """Where the value at ``i`` ends, with its properties and list elements."""
        kind, text = self.tokens[i][:2]
        if self._word(i) == "CASE" or (kind == "sign" and text not in _CLOSES):
            raise _Unreadable
        i = self.closing[i] + 1 if kind == "sign" else i + 1
        if kind == "word" and self._sign(i) in {"(", "{"}:  # a call, or EXISTS {...}
            i = self.closing[i] + 1
        while (sign := self._sign(i)) in {".", "["}:
            i = self.closing[i] + 1 if sign == "[" else i + 2
        return i

    def _word(self, i: int) -> str:
        return self.tokens[i].text if 0 <= i < len(self.tokens) and self.tokens[i].kind == "word" else ""

    def _sign(self, i: int) -> str:
        return self.tokens[i].text if 0 <= i < len(self.tokens) and self.tokens[i].kind == "sign" else ""
