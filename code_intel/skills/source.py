"""Where a word appears in a repository's source, and what the code around each match is: lexical facts, no graph.

Why a module of its own: ``sites`` has to tell a call from a mention in a docstring, and credit a call inside a nested
function to that function. Python answers exactly from its own parser (``ast`` for scopes and imports, ``tokenize`` for
strings and comments); other languages answer from line patterns. Both answer the same questions (`SourceView`), so
the code that joins text with the graph never branches on language.

When a line pattern cannot be sure a match is prose, it says code: a code use stays open for the reader, while prose
is closed, so a wrong "prose" could hide a caller.
"""

from __future__ import annotations

import ast
import io
import os
import re
import subprocess
import tokenize
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import NamedTuple, Protocol

#: Directories skipped when there is no git to say which files are the project's (build output, dependencies, caches).
_WALK_SKIP = frozenset(
    {
        ".git",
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
#: The graph's own folder (``.code-intel/``, ``.code-intel-*``): never searched, even when git does not ignore it.
_OWN_STATE = ".code-intel"
MAX_FILE_BYTES = 2_000_000
_IMPORT_LINE = re.compile(r"^\s*(from\s+\S+\s+import\b|import\b|export\s+\{|export\s+\*|use\s|#include\b|require\()")
# Markers that also start code (``#define``, ``--i``, ``*p = x``) count as a comment only when a space follows.
_COMMENT_LINE = re.compile(r"^\s*(//|/\*|<!--|(#|--|\*)(\s|$)|\*/)")
_DEFINING_KEYWORD = re.compile(r"(\b(def|class|func|fn|fun|function|interface|type|struct|enum|trait)|\bfunc\s*\([^)]*\))\s+$")
_CALL_AFTER = re.compile(r"\s*(\(|<[^>]*>\s*\(|!?\s*\()")  # name( / name<T>( / name!( (a Rust macro)
_DECORATOR_BEFORE = re.compile(r"^\s*@[\w.]*$")
_RECEIVER_BEFORE = re.compile(r"([\w.()\[\]]*)\.\s*$")
_LINE_END = 10**9
#: The quote characters that open a string, per file extension; Rust's ``'`` also starts a lifetime (``Foo<'a>``).
_QUOTES: Mapping[str, tuple[str, ...]] = defaultdict(lambda: ('"', "'", "`"), {".rs": ('"',)})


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


class Shape(Enum):
    """How a code use of a name is written."""

    DECORATOR = "decorator"  # @name
    CALL = "call"  # name( / name<T>( / name!(
    OTHER = "other"  # passed, assigned, an attribute, a type


def search(root: Path, names: Sequence[str]) -> list[Match]:
    """Every whole-word match of any of ``names`` in the text files under ``root``, in path and line order."""
    pattern = re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b")
    out: list[Match] = []
    for rel in source_files(root):
        text = _read_text(root / rel)
        if text is None or not pattern.search(text):
            continue
        for number, line in enumerate(text.split("\n"), 1):  # "\n" only: the parser counts no other line break
            out.extend(Match(rel, number, m.start(), line, m.group(1)) for m in pattern.finditer(line))
    return out


def source_files(root: Path) -> list[str]:
    """The files to search: git's tracked and untracked-but-not-ignored files, so a file the agent has just written
    counts; outside a git work tree, every file under ``root`` but build output and dependencies. Never the graph's
    own folder."""
    try:
        res = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root, capture_output=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return _walk(root)
    if res.returncode != 0:
        return _walk(root)
    files = [f for f in res.stdout.decode("utf-8", errors="replace").split("\0") if f]
    return [f for f in files if not f.startswith(_OWN_STATE)]


def _walk(root: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _WALK_SKIP and not d.startswith(_OWN_STATE))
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


def use_shape(m: Match) -> Shape:
    """How the code use at ``m`` is written: a decoration, a call, or any other use."""
    before = m.text[: m.col]
    if before.rstrip().endswith("@") or _DECORATOR_BEFORE.match(before):
        return Shape.DECORATOR
    return Shape.CALL if _CALL_AFTER.match(m.text[m.col + len(m.name) :]) else Shape.OTHER


def receiver(m: Match) -> str:
    """The expression the name is looked up on (``self``, ``self.ctx``, ``super()``); ``""`` for a bare name."""
    found = _RECEIVER_BEFORE.search(m.text[: m.col])
    return found.group(1) if found else ""


def names_itself(literal: str, name: str) -> bool:
    """A string literal that IS the name (``"total"``, ``"pkg.mod.total"``, ``"mod:total"``), as getattr, registries
    and config keys spell it."""
    v = literal.strip()
    return v == name or v.endswith(("." + name, ":" + name, "/" + name))


def innermost(spans: Sequence[Span], line: int) -> str:
    """The name of the smallest span holding ``line`` (the first one on a tie), or ``""``."""
    best: Span | None = None
    for s in spans:
        if s.start <= line <= s.end and (best is None or s.end - s.start < best.end - best.start):
            best = s
    return best.name if best else ""


def _keyword_before(m: Match) -> bool:
    """A defining keyword right before the match (``def total``, ``pub fn total``, ``func (s *S) total``)."""
    return bool(_DEFINING_KEYWORD.search(m.text[: m.col]))


def _first_on_line(m: Match) -> bool:
    found = re.search(r"\b" + re.escape(m.name) + r"\b", m.text)
    return found is not None and found.start() == m.col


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
        """The match is the name a definition introduces."""
        ...

    def imports(self, m: Match) -> bool:
        """The match is part of an import or re-export statement."""
        ...

    def import_alias(self, m: Match) -> str | None:
        """The name this import binds the match to (``import x as y`` gives ``y``), if it renames it."""
        ...


def view_of(root: Path, path: str, def_starts: Mapping[int, Collection[str]]) -> SourceView:
    """The exact view for a Python file that parses, the line-pattern view for anything else. ``def_starts``: the
    names of the graph's defs by first line, which tell a definition the line patterns cannot (a Java or JS method)."""
    if path.endswith((".py", ".pyi")):
        try:
            view = PythonView.parse((root / path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            view = None
        if view is not None:
            return view
    return LineView(_QUOTES[os.path.splitext(path)[1]], def_starts)


@dataclass
class LineView:
    """Line patterns for any language: a comment line, an odd number of quotes before the match, a defining keyword."""

    quotes: tuple[str, ...] = ('"', "'", "`")
    def_starts: Mapping[int, Collection[str]] = field(default_factory=dict)

    def enclosing(self, line: int) -> str | None:
        return None

    def text_at(self, m: Match) -> str | None:
        if _COMMENT_LINE.match(m.text):
            return ""
        before = m.text[: m.col]
        open_quote = next((q for q in self.quotes if _unescaped(before, q) % 2 == 1), None)
        if open_quote is None or (open_quote == "`" and _in_template_code(before)):
            return None
        return _quoted_value(m.text, m.col, self.quotes)

    def defines(self, m: Match) -> bool:
        return _keyword_before(m) or (m.name in self.def_starts.get(m.line, ()) and _first_on_line(m))

    def imports(self, m: Match) -> bool:
        return bool(_IMPORT_LINE.match(m.text))

    def import_alias(self, m: Match) -> str | None:
        alias = re.search(r"\b" + re.escape(m.name) + r"\s+as\s+(\w+)", m.text) if self.imports(m) else None
        return alias.group(1) if alias else None


def _unescaped(text: str, quote: str) -> int:
    return text.count(quote) - text.count("\\" + quote)


def _in_template_code(before: str) -> bool:
    """Inside a JS template literal, but within a ``${...}`` substitution, which is code."""
    literal = before[before.rfind("`") + 1 :]
    return literal.rfind("${") > literal.rfind("}")


def _quoted_value(line: str, col: int, quotes: Sequence[str]) -> str:
    """The quoted literal around the column, or ``""``."""
    for q in quotes:
        i, j = line.rfind(q, 0, col), line.find(q, col)
        if i != -1 and j != -1 and _unescaped(line[:i], q) % 2 == 0:
            return line[i + 1 : j]
    return ""


@dataclass
class PythonView:
    """A Python file read by its own parser."""

    defs: list[Span] = field(default_factory=list)  # every def and class, outer before inner
    def_lines: dict[int, str] = field(default_factory=dict)  # line of a def/class keyword -> the bare name it defines
    text_spans: dict[int, list[tuple[int, int, str]]] = field(default_factory=dict)  # line -> (from col, to col, value)
    import_lines: set[int] = field(default_factory=set)  # every line of an import statement
    aliases: dict[tuple[int, str], str] = field(default_factory=dict)  # (line, imported name) -> the name it is bound to

    @classmethod
    def parse(cls, text: str) -> PythonView | None:
        """None when the file does not parse (then `LineView` answers)."""
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return None
        view = cls(text_spans=_string_and_comment_spans(text))
        view._add_defs(tree, "")
        view._add_imports(tree)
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

    def _add_imports(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.import_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
                for a in node.names:
                    if a.asname:
                        self.aliases[(a.lineno, a.name.rsplit(".", 1)[-1])] = a.asname

    def enclosing(self, line: int) -> str | None:
        return innermost(self.defs, line)

    def text_at(self, m: Match) -> str | None:
        spans = [s for s in self.text_spans.get(m.line, []) if s[0] <= m.col < s[1]]
        return spans[0][2] if spans else None

    def defines(self, m: Match) -> bool:
        return self.def_lines.get(m.line) == m.name and _keyword_before(m)

    def imports(self, m: Match) -> bool:
        return m.line in self.import_lines

    def import_alias(self, m: Match) -> str | None:
        return self.aliases.get((m.line, m.name))


def _string_and_comment_spans(text: str) -> dict[int, list[tuple[int, int, str]]]:
    """Per line, the columns covered by string and comment tokens. A tokenize error ends the scan; the spans found
    before it stand (a partial answer beats none for a file that still parses)."""
    text_tokens = {tokenize.STRING, tokenize.COMMENT, getattr(tokenize, "FSTRING_MIDDLE", -1)}
    spans: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type not in text_tokens or _is_fstring(tok):
                continue
            (first, first_col), (last, last_col) = tok.start, tok.end
            value = _literal(tok.string) if tok.type == tokenize.STRING and first == last else ""
            for ln in range(first, last + 1):
                spans[ln].append((first_col if ln == first else 0, last_col if ln == last else _LINE_END, value))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return dict(spans)


def _is_fstring(tok: tokenize.TokenInfo) -> bool:
    """A whole f-string as one STRING token (Python 3.11): its ``{...}`` parts are code, so none of it counts as text.
    From 3.12 the tokenizer splits f-strings, and only their literal parts are text."""
    if tok.type != tokenize.STRING:
        return False
    prefix = tok.string[: len(tok.string) - len(tok.string.lstrip("rRbBuUfF"))]
    return "f" in prefix.lower()


def _literal(token: str) -> str:
    """The value of a one-line string token, or ``""`` when it is not a plain string literal (bytes)."""
    try:
        value = ast.literal_eval(token)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return ""
    return value if isinstance(value, str) else ""
