"""Read Python that CPython parses but tree-sitter-python cannot.

A grammar can lag the language: tree-sitter-python 0.25 rejects a starred bracketed atom in a bare tuple
(``return 1, *[x for x in y]``), which CPython has accepted since 3.8. Its error recovery then swallows the
statements after the error, so a build that keeps only error-free trees loses the whole file: its symbols, callers
and tests.

CPython decides what is Python. When it parses a file that tree-sitter rejects, :func:`recover` edits the source,
keeping every byte position, until tree-sitter reads it, one statement at a time and least first:

1. ``unstarred``: the ``*`` of each starred expression in the statement becomes a space, so every name and call
   in it stays;
2. ``header``: a ``for``, ``while`` or ``with`` header becomes ``if 0:``, so its body stays;
3. ``blanked``: the statement becomes ``0`` padded with spaces (decorators included), so the code around it stays.

The statement is the innermost one holding tree-sitter's deepest error. Line breaks are kept, so every other node
keeps its line, column and text. Each edit is recorded as a :class:`Gap`. When CPython rejects the file too, it is
not Python: nothing is edited and :attr:`Recovery.cause` says why.
"""

from __future__ import annotations

import ast
import hashlib
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import tree_sitter_python
from tree_sitter import Language, Node, Parser

from pipeline.source import parse_python, python_tree

#: Statements whose header can become ``if 0:`` while the body stays where it is.
_HEADERS = (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)
_STEPS = ("unstarred", "header", "blanked")
_STATEMENT_TYPES = ("_statement", "_definition")  # tree-sitter-python's statement node types


@dataclass(frozen=True)
class Gap:
    """Lines *start*..*end* (1-based) that the build reads edited, and how (one of the module's steps)."""

    start: int
    end: int
    how: str


@dataclass(frozen=True)
class Recovery:
    """*source* edited so tree-sitter reads it (None when CPython rejects the file), the edits, and CPython's error."""

    source: bytes | None
    gaps: tuple[Gap, ...]
    cause: str | None


def syntax_error(source: bytes) -> str | None:
    """CPython's verdict on *source*: None when it parses, else its error and line, worded as the cause."""
    try:
        python_tree(source)
    except SyntaxError as exc:
        return f"CPython rejects it too: {type(exc).__name__}: {exc.msg} (line {exc.lineno})"
    except (ValueError, RecursionError, MemoryError) as exc:
        return f"CPython rejects it too: {type(exc).__name__}: {exc}"
    return None


#: The recoveries made so far, by content digest. Only files the grammar rejects get one, so it stays small.
_MEMO: dict[bytes, Recovery] = {}
_MEMO_MAX = 4096


def recover(source: bytes) -> Recovery:
    """*source*, which tree-sitter rejects, edited until it reads it, if CPython parses it (module docstring)."""
    key = hashlib.blake2b(source, digest_size=16).digest()
    got = _MEMO.get(key)
    if got is None:
        if len(_MEMO) >= _MEMO_MAX:
            _MEMO.clear()
        got = _MEMO[key] = _once(key, lambda: _recover(Parser(Language(tree_sitter_python.language())), source))
    return got


_ASKED = threading.local()  # by thread, the files whose recovery is being made


def _once(key: bytes, make: Callable[[], Recovery]) -> Recovery:
    """A recovery that needs itself is a fault of ours. Told here: at the end of the stack :func:`syntax_error` takes it for one of the file,
    and nobody hears that each such file was parsed 125 times."""
    asked: set[bytes] = _ASKED.__dict__.setdefault("files", set())
    if key in asked:
        raise RuntimeError("to repair this Python file its own repair is needed")
    asked.add(key)
    try:
        return make()
    finally:
        asked.discard(key)


def recovered(source: bytes) -> Recovery | None:
    """The recovery :func:`recover` made for *source* in this process, if any: None for a file the grammar reads."""
    return _MEMO.get(hashlib.blake2b(source, digest_size=16).digest())


def _recover(parser: Parser, source: bytes) -> Recovery:
    cause = syntax_error(source)
    if cause is not None:
        return Recovery(None, (), cause)
    statements = _Statements(parse_python(source))
    text, edits = bytearray(source), _Edits(statements)
    for _ in range(len(_STEPS) * len(statements.spans) + 1):  # every round spends one step of one statement
        root = parser.parse(bytes(text)).root_node
        if not root.has_error:
            return Recovery(bytes(text), edits.gaps(), None)
        stmt = statements.at(_first_error(root))
        while stmt is not None and not edits.advance(text, stmt):
            stmt = statements.parent.get(stmt)  # its steps are spent: the statement around it takes the next one
        if stmt is None:
            break
    return Recovery(None, edits.gaps(), "CPython parses it, but tree-sitter-python could not read it even after these edits")


def _first_error(root: Node) -> tuple[int, int]:
    """Where tree-sitter's first error starts (row, byte column): the first ERROR or MISSING node in document order,
    past the complete statements its recovery swallowed before the real error."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            first = next((c for c in node.children if c.has_error or not c.type.endswith(_STATEMENT_TYPES)), node)
            return first.start_point.row, first.start_point.column
        stack.extend(reversed([c for c in node.children if c.has_error or c.is_missing]))
    return root.start_point.row, root.start_point.column


class _Statements:
    """The module's statements by position, each with its parent statement."""

    def __init__(self, module: ast.Module) -> None:
        self.parent: dict[ast.stmt, ast.stmt] = {}
        self.spans: list[tuple[tuple[int, int], tuple[int, int], ast.stmt]] = []
        for node in ast.walk(module):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    if isinstance(node, ast.stmt):
                        self.parent[child] = node
                    self.spans.append((_start(child), (child.end_lineno or child.lineno, child.end_col_offset or 0), child))
        self.spans.sort(key=lambda s: s[0])

    def at(self, point: tuple[int, int]) -> ast.stmt | None:
        """The innermost statement holding *point* (0-based row); else the first one after it; else the last."""
        where = (point[0] + 1, point[1])
        holding = [s for a, b, s in self.spans if a <= where < b]
        if holding:
            return max(holding, key=_start)
        after = [s for a, _, s in self.spans if a >= where]
        return after[0] if after else (self.spans[-1][2] if self.spans else None)

    def stars(self, stmt: ast.stmt) -> Iterator[ast.Starred]:
        """The starred expressions of *stmt* itself, not of the statements nested in it."""
        stack: list[ast.AST] = [c for c in ast.iter_child_nodes(stmt) if not isinstance(c, ast.stmt)]
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Starred):
                yield node
            stack.extend(c for c in ast.iter_child_nodes(node) if not isinstance(c, ast.stmt))


class _Edits:
    """The steps tried and applied on each statement, and the spans blanked so far."""

    def __init__(self, statements: _Statements) -> None:
        self.statements = statements
        self.tried: dict[ast.stmt, int] = {}
        self.done: dict[ast.stmt, str] = {}
        self.blank: list[tuple[tuple[int, int], tuple[int, int]]] = []

    def advance(self, text: bytearray, stmt: ast.stmt) -> bool:
        """Apply *stmt*'s next step that fits; False when none is left, or when it lies in a blanked statement."""
        a = _start(stmt)
        if any(lo <= a < hi for lo, hi in self.blank):
            return False
        for step in range(self.tried.get(stmt, -1) + 1, len(_STEPS)):
            self.tried[stmt] = step
            how = _STEPS[step]
            if _edit(text, stmt, how, self.statements):
                self.done[stmt] = how
                if how == "blanked":
                    self.blank.append((a, _end(stmt)))
                return True
        return False

    def gaps(self) -> tuple[Gap, ...]:
        """One gap per statement edited, by its last step, in line order."""
        return tuple(sorted((Gap(_start(s)[0], _end(s)[0], how) for s, how in self.done.items()), key=lambda g: (g.start, g.end)))


def _end(stmt: ast.stmt) -> tuple[int, int]:
    return stmt.end_lineno or stmt.lineno, stmt.end_col_offset or 0


def _start(stmt: ast.stmt) -> tuple[int, int]:
    """Where *stmt* starts (1-based line, byte column), its decorators included."""
    decorators = getattr(stmt, "decorator_list", None) or []
    line = min([stmt.lineno] + [d.lineno for d in decorators])
    return line, stmt.col_offset


def _edit(text: bytearray, stmt: ast.stmt, how: str, statements: _Statements) -> bool:
    """Apply one step to *stmt* in *text*; False when the step does not apply to it."""
    offsets = _line_offsets(text)
    at = lambda line, col: offsets[line - 1] + col  # noqa: E731
    if how == "unstarred":
        stars = [at(s.lineno, s.col_offset) for s in statements.stars(stmt) if text[at(s.lineno, s.col_offset)] == ord("*")]
        for i in stars:
            text[i] = ord(" ")
        return bool(stars)
    start = at(*_start(stmt))
    if how == "header":
        if not isinstance(stmt, _HEADERS) or not stmt.body:
            return False
        end = at(stmt.body[0].lineno, stmt.body[0].col_offset)
        return _fill(text, start, end, b"if 0:")
    return _fill(text, start, at(stmt.end_lineno or stmt.lineno, stmt.end_col_offset or 0), b"0")


def _fill(text: bytearray, start: int, end: int, lead: bytes) -> bool:
    """*text[start:end]* becomes *lead* then spaces, line breaks kept; False when *lead* does not fit its first line."""
    first = text.find(b"\n", start, end)
    if (end if first < 0 else first) - start < len(lead):
        return False
    for i in range(start, end):
        if text[i] not in (0x0A, 0x0D):
            text[i] = 0x20
    text[start : start + len(lead)] = lead
    return True


def _line_offsets(text: bytearray) -> list[int]:
    offsets, i = [0], text.find(b"\n")
    while i >= 0:
        offsets.append(i + 1)
        i = text.find(b"\n", i + 1)
    return offsets
