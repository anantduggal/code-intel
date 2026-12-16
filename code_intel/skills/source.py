"""Where a word appears in a repository's source, and what the code around each match is: lexical facts, no graph.

Why a module of its own: ``sites`` has to tell a call from a mention in a docstring, and credit a call inside a nested
function to that function. Python answers exactly from its own parser (``ast`` for scopes, ``tokenize`` for strings and
comments); other languages answer from line patterns. Both answer the same three questions (`SourceView`), so the
code that joins text with the graph never branches on language.
"""

from __future__ import annotations

import ast
import io
import os
import re
import subprocess
import tokenize
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Protocol

#: Directories never searched: build output, dependencies, caches, the graph itself.
SKIP_DIRS = frozenset(
    {
        ".git",
        ".code-intel",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
        "target",
        ".idea",
        ".vscode",
    }
)
MAX_FILE_BYTES = 2_000_000
_IMPORT_LINE = re.compile(r"^\s*(from\s+\S+\s+import\b|import\b|export\s+\{|export\s+\*|use\s|#include\b|require\()")
_COMMENT_LINE = re.compile(r"^\s*(#|//|/\*|\*|--|<!--)")
_DEFINING_LINE = re.compile(r"^\s*(export\s+)?(async\s+)?(def|class|func|fn|function|interface|type|struct|enum|trait)\b")
_DEFINING_KEYWORD = r"\b(def|class|func|fn|function|interface|type|struct|enum|trait)\s+"
_CALL_AFTER = re.compile(r"\s*(\(|<[^>]*>\s*\(|!?\s*\()")  # name( / name<T>( / name!( (a Rust macro)
_DECORATOR_BEFORE = re.compile(r"^\s*@[\w.]*$")
_QUOTES = ('"', "'", "`")
_LINE_END = 10**9


@dataclass(frozen=True, order=True)
class Match:
    """One whole-word occurrence of a searched name."""

    path: str  # repository-relative, forward slashes
    line: int
    col: int
    text: str  # the whole line
    name: str  # which searched name matched


class Span(NamedTuple):
    """A def or class: the lines it covers (decorators included) and its dotted name."""

    start: int
    end: int
    name: str


def search(root: Path, names: Sequence[str]) -> list[Match]:
    """Every whole-word match of any of ``names`` in the text files under ``root``, in path and line order."""
    pattern = re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b")
    out: list[Match] = []
    for rel in source_files(root):
        text = _read_text(root / rel)
        if text is None or not pattern.search(text):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            out.extend(Match(rel, number, m.start(), line, m.group(1)) for m in pattern.finditer(line))
    return out


def source_files(root: Path) -> list[str]:
    """The files to search: git's tracked and untracked-but-not-ignored files, so a file the agent has just written
    counts; outside a git work tree, every file under ``root``. Either way minus `SKIP_DIRS`."""
    try:
        res = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root, capture_output=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return _walk(root)
    if res.returncode != 0:
        return _walk(root)
    files = [f for f in res.stdout.decode("utf-8", errors="replace").split("\0") if f]
    return [f for f in files if not (set(f.split("/")[:-1]) & SKIP_DIRS)]


def _walk(root: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".code-intel"))
        out.extend(os.path.relpath(os.path.join(dirpath, f), root).replace(os.sep, "/") for f in sorted(filenames))
    return out


def _read_text(path: Path) -> str | None:
    """The file as text, or None when it is too big, unreadable or binary (a NUL byte in its first 8 KiB)."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return None if b"\0" in data[:8192] else data.decode("utf-8", errors="replace")


# ------------------------------------------------------------------------------------------------ what a match is


def use_shape(m: Match) -> str:
    """``"decorator"`` (``@name``), ``"call"`` (``name(``) or ``""`` (any other use)."""
    before = m.text[: m.col]
    if before.rstrip().endswith("@") or _DECORATOR_BEFORE.match(before):
        return "decorator"
    return "call" if _CALL_AFTER.match(m.text[m.col + len(m.name) :]) else ""


def is_import_line(text: str) -> bool:
    """An import or re-export statement, in any of the languages the graph parses."""
    return bool(_IMPORT_LINE.match(text))


def names_itself(literal: str, name: str) -> bool:
    """A string literal that IS the name (``"total"``, ``"pkg.mod.total"``, ``"mod:total"``), as getattr, registries
    and config keys spell it."""
    v = literal.strip()
    return v == name or v.endswith(("." + name, ":" + name, "/" + name))


def import_aliases(matches: Sequence[Match], names: Sequence[str]) -> list[str]:
    """Names the matched symbols are imported under (``import x as y`` gives ``y``), new ones only, in match order."""
    out: list[str] = []
    for m in matches:
        alias = re.search(r"\b" + re.escape(m.name) + r"\s+as\s+(\w+)", m.text) if is_import_line(m.text) else None
        if alias and alias.group(1) not in names and alias.group(1) not in out:
            out.append(alias.group(1))
    return out


def innermost(spans: Sequence[Span], line: int) -> str:
    """The name of the smallest span holding ``line`` (the first one on a tie), or ``""``."""
    best: Span | None = None
    for s in spans:
        if s.start <= line <= s.end and (best is None or s.end - s.start < best.end - best.start):
            best = s
    return best.name if best else ""


# ------------------------------------------------------------------------------------------------ per-file views


class SourceView(Protocol):
    """The lexical questions ``sites`` asks of one file."""

    def enclosing(self, line: int) -> str | None:
        """The innermost def or class around ``line``, dotted (``Class.method``, ``outer.inner``); ``""`` at module
        level; None when this view cannot tell (the graph's spans decide)."""
        ...

    def text_at(self, m: Match) -> str | None:
        """None when the match is code. In a string or comment: the string's value when the match sits in a one-line
        string literal, else ``""``."""
        ...

    def defines(self, m: Match) -> bool:
        """The match's line defines the matched name."""
        ...


def view_of(root: Path, path: str) -> SourceView:
    """The exact view for a Python file that parses, the line-pattern view for anything else."""
    if path.endswith((".py", ".pyi")):
        try:
            view = PythonView.parse((root / path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            view = None
        if view is not None:
            return view
    return LineView()


def _defined_by_keyword(m: Match) -> bool:
    return bool(_DEFINING_LINE.match(m.text) and re.search(_DEFINING_KEYWORD + re.escape(m.name) + r"\b", m.text))


class LineView:
    """Line patterns for any language: a comment line, an odd number of quotes before the match, a defining keyword."""

    def enclosing(self, line: int) -> str | None:
        return None

    def text_at(self, m: Match) -> str | None:
        if _COMMENT_LINE.match(m.text):
            return ""
        before = m.text[: m.col]
        if not any((before.count(q) - before.count("\\" + q)) % 2 == 1 for q in _QUOTES):
            return None
        return _quoted_value(m.text, m.col)

    def defines(self, m: Match) -> bool:
        return _defined_by_keyword(m)


def _quoted_value(line: str, col: int) -> str:
    """The quoted literal around the column, or ``""``."""
    for q in _QUOTES:
        i, j = line.rfind(q, 0, col), line.find(q, col)
        if i != -1 and j != -1 and (line[:i].count(q) - line[:i].count("\\" + q)) % 2 == 0:
            return line[i + 1 : j]
    return ""


@dataclass
class PythonView:
    """A Python file read by its own parser."""

    defs: list[Span]  # every def and class, outer before inner
    def_lines: dict[int, str]  # line of a def/class keyword -> the bare name it defines
    text_spans: dict[int, list[tuple[int, int, str]]]  # line -> (first col, end col, one-line literal value or "")

    @classmethod
    def parse(cls, text: str) -> PythonView | None:
        """None when the file does not parse (then `LineView` answers)."""
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return None
        view = cls([], {}, _string_and_comment_spans(text))
        view._add_defs(tree, "")
        return view

    def _add_defs(self, node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self._add_defs(child, prefix)
                continue
            name = f"{prefix}.{child.name}" if prefix else child.name
            start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
            self.defs.append(Span(start, child.end_lineno or child.lineno, name))
            self.def_lines[child.lineno] = child.name
            self._add_defs(child, name)

    def enclosing(self, line: int) -> str | None:
        return innermost(self.defs, line)

    def text_at(self, m: Match) -> str | None:
        spans = [s for s in self.text_spans.get(m.line, []) if s[0] <= m.col < s[1]]
        return spans[0][2] if spans else None

    def defines(self, m: Match) -> bool:
        return self.def_lines.get(m.line) == m.name or _defined_by_keyword(m)


def _string_and_comment_spans(text: str) -> dict[int, list[tuple[int, int, str]]]:
    """Per line, the columns covered by string and comment tokens. A tokenize error ends the scan; the spans found
    before it stand (a partial answer beats none for a file that still parses)."""
    text_tokens = {tokenize.STRING, tokenize.COMMENT, getattr(tokenize, "FSTRING_MIDDLE", -1)}
    spans: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type not in text_tokens:
                continue
            (first, first_col), (last, last_col) = tok.start, tok.end
            value = _literal(tok.string) if tok.type == tokenize.STRING and first == last else ""
            for ln in range(first, last + 1):
                spans[ln].append((first_col if ln == first else 0, last_col if ln == last else _LINE_END, value))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return dict(spans)


def _literal(token: str) -> str:
    """The value of a one-line string token, or ``""`` when it is not a plain string literal (an f-string, bytes)."""
    try:
        value = ast.literal_eval(token)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return ""
    return value if isinstance(value, str) else ""
