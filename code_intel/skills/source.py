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
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from pipeline.scan import leads_out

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
# Markers that also start code (``#define``, ``--i``, ``*p = x``) count as a comment only when a space follows; a
# ``/*`` only when it is not closed again on the line (``/* a */ total()`` is code).
_COMMENT_LINE = re.compile(r"^\s*(//|/\*(?!.*\*/)|<!--|(#|--|\*)(\s|$)|\*/)")
_DEFINING_KEYWORD = re.compile(r"(\b(def|class|func|fn|fun|function|interface|type|struct|enum|trait)|\bfunc\s*\([^)]*\))\s+$")
_CALL_AFTER = re.compile(r"\s*(\(|<[^>]*>\s*\(|!?\s*\()")  # name( / name<T>( / name!( (a Rust macro)
_DECORATOR_BEFORE = re.compile(r"^\s*@[\w.]*$")
_RECEIVER_BEFORE = re.compile(r"([\w.()\[\]]*)\.\s*$")
_LINE_END = 10**9
#: The quote characters that open a string, per file extension; Rust's ``'`` also starts a lifetime (``Foo<'a>``).
_QUOTES: Mapping[str, tuple[str, ...]] = defaultdict(lambda: ('"', "'", "`"), {".rs": ('"',)})
#: Languages where ``//`` and ``/*`` start a comment anywhere on a line (in Python ``//`` divides).
_SLASH_COMMENTS = frozenset(
    {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go", ".java", ".rs", ".kt", ".kts", ".scala", ".c", ".h"}
    | {".cc", ".cpp", ".hpp", ".cs", ".swift", ".php", ".dart", ".vue", ".svelte"}
)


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
    outside = set(leads_out(root, files))
    return [f for f in files if not f.startswith(_OWN_STATE) and f not in outside]


def _walk(root: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _WALK_SKIP and not d.startswith(_OWN_STATE))
        out.extend(os.path.relpath(os.path.join(dirpath, f), root).replace(os.sep, "/") for f in sorted(filenames))
    outside = set(leads_out(root, out))
    return [f for f in out if f not in outside]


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

    def local(self, m: Match) -> bool:
        """The match names something local, never a def elsewhere: a parameter, a ``name=`` keyword label, or a name
        its function binds for itself (assigns, loops over, catches) and does not import, define or declare global."""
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
    ext = os.path.splitext(path)[1]
    return LineView(_QUOTES[ext], def_starts, slash_comments=ext in _SLASH_COMMENTS)


@dataclass
class LineView:
    """Line patterns for any language: a comment line or a trailing comment, an odd number of quotes before the
    match, a defining keyword."""

    quotes: tuple[str, ...] = ('"', "'", "`")
    def_starts: Mapping[int, Collection[str]] = field(default_factory=dict)
    slash_comments: bool = False  # ``//`` and ``/*`` start a comment mid-line

    def enclosing(self, line: int) -> str | None:
        """Always None: line patterns cannot see scopes, so the graph's spans decide."""
        return None

    def text_at(self, m: Match) -> str | None:
        """``""`` in a comment: a comment line, or a ``//`` or unclosed ``/*`` outside strings before the match where
        those start comments. In a string (the first of ``quotes``, in order, that occurs an odd number of times
        unescaped before the match): the raw text between the nearest quotes around the match, escapes as written, or
        ``""`` when the line has no closing quote or an escaped quote sits between the opening one and the match.
        None otherwise: code, which includes a backtick string's ``${...}`` (after the last backtick, a ``${`` with no
        ``}`` after it)."""
        before = m.text[: m.col]
        if _COMMENT_LINE.match(m.text) or (self.slash_comments and _comment_open(before, self.quotes)):
            return ""
        open_quote = next((q for q in self.quotes if _unescaped(before, q) % 2 == 1), None)
        if open_quote is None or (open_quote == "`" and _in_template_code(before)):
            return None
        return _quoted_value(m.text, m.col, self.quotes)

    def defines(self, m: Match) -> bool:
        """A defining keyword right before the match, or the graph has a def of this name starting on this line and
        the match is the name's first whole-word occurrence on it."""
        return _keyword_before(m) or (m.name in self.def_starts.get(m.line, ()) and _first_on_line(m))

    def imports(self, m: Match) -> bool:
        """The line starts like an import or re-export: ``import``, ``from x import``, ``export {``, ``export *``,
        ``use``, ``#include`` or ``require(``."""
        return bool(_IMPORT_LINE.match(m.text))

    def import_alias(self, m: Match) -> str | None:
        """On an import line, ``y`` when the line has ``<name> as y`` (first one); otherwise None."""
        alias = re.search(r"\b" + re.escape(m.name) + r"\s+as\s+(\w+)", m.text) if self.imports(m) else None
        return alias.group(1) if alias else None

    def local(self, m: Match) -> bool:
        """Always False: line patterns cannot see bindings, so every use stays open."""
        return False


def _comment_open(before: str, quotes: Sequence[str]) -> bool:
    """A ``//``, or a ``/*`` not closed again, outside any string before the match."""
    for marker in ("//", "/*"):
        i = before.find(marker)
        while i != -1:
            outside = all(_unescaped(before[:i], q) % 2 == 0 for q in quotes)
            if outside and (marker == "//" or "*/" not in before[i:]):
                return True
            i = before.find(marker, i + 1)
    return False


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
    tree: ast.Module | None = None
    locals_of: dict[str, set[tuple[int, int]]] = field(default_factory=dict)  # name -> (line, byte col) of its local uses

    @classmethod
    def parse(cls, text: str) -> PythonView | None:
        """None when the file does not parse (then `LineView` answers)."""
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return None
        view = cls(text_spans=_string_and_comment_spans(text), tree=tree)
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
        """The innermost def or class around ``line`` by the parser, decorators included; ``""`` at module level.
        Never None."""
        return innermost(self.defs, line)

    def text_at(self, m: Match) -> str | None:
        """The value of the one-line string literal holding the match; ``""`` in a comment, a multi-line string, a
        bytes literal or an f-string's literal text; None in code, the code in an f-string's ``{...}`` included (a
        string or comment inside it still counts as one; on Python 3.11 the whole f-string is code). From a tokenize
        error on there are no spans, so a match there counts as code."""
        spans = [s for s in self.text_spans.get(m.line, []) if s[0] <= m.col < s[1]]
        return spans[0][2] if spans else None

    def defines(self, m: Match) -> bool:
        """A def or class of this name has its keyword on the match's line, and a defining keyword is right before the
        match."""
        return self.def_lines.get(m.line) == m.name and _keyword_before(m)

    def imports(self, m: Match) -> bool:
        """The match's line is a line of an import statement (any line of a multi-line one)."""
        return m.line in self.import_lines

    def import_alias(self, m: Match) -> str | None:
        """The ``as`` name an import on the match's line gives the match's name (``from m import total as t`` gives
        ``t``; for ``import a.b as c``, the match ``b`` gives ``c``); None when it is not renamed there."""
        return self.aliases.get((m.line, m.name))

    def local(self, m: Match) -> bool:
        """The use at the match is local by Python's scoping rule (see `SourceView.local`). A name's local uses are
        found once, from the parsed tree, and kept."""
        if m.name not in self.locals_of:
            self.locals_of[m.name] = _local_uses(self.tree, m.name) if self.tree else set()
        byte_col = len(m.text[: m.col].encode("utf-8"))  # the parser's columns count UTF-8 bytes, a match's characters
        return (m.line, byte_col) in self.locals_of[m.name]


def _string_and_comment_spans(text: str) -> dict[int, list[tuple[int, int, str]]]:
    """Per line, the columns covered by string and comment tokens. A tokenize error ends the scan; the spans found
    before it stand (a partial answer beats none for a file that still parses)."""
    text_tokens = {tokenize.STRING, tokenize.COMMENT, *(getattr(tokenize, t, -1) for t in ("FSTRING_START", "FSTRING_MIDDLE"))}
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


# ------------------------------------------------------------------------------------------------ Python scopes
# Which uses of a name are local, by Python's own rule: a name a function binds anywhere in its body is local to it
# throughout, unless declared ``global`` (or ``nonlocal``: then the enclosing function decides). Only bindings that
# cannot be the target count: a parameter, an assignment, a loop, ``with`` or ``except`` target. A function that
# imports the name or defines a nested def or class of it may hold the target itself, so its uses stay open, as do
# class bodies (an attribute there can be an override). Defaults, decorators and annotations run in the outer scope.

_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSION = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NEW_SCOPE = (*_FUNCTION, ast.ClassDef, *_COMPREHENSION)
_Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
_Comprehension = ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp


class _Binding(Enum):
    """How one scope binds the name: what a bare use of it there refers to."""

    NONE = "none"  # not bound here: the enclosing scope decides
    LOCAL = "local"  # a parameter or an assignment: never the target
    MAYBE_TARGET = "maybe"  # an import, a nested def or class, ``global``: may be the target
    NONLOCAL = "nonlocal"  # the enclosing function decides
    CLASS = "class"  # a class body: open there; skipped by the functions inside it


def _local_uses(tree: ast.Module, name: str) -> set[tuple[int, int]]:
    """(line, UTF-8 byte column) of every local use of ``name``: parameters, keyword labels, names a function binds
    for itself."""
    out: set[tuple[int, int]] = set()
    _visit(tree, name, (), out)
    return out


def _visit(node: ast.AST, name: str, scopes: tuple[_Binding, ...], out: set[tuple[int, int]]) -> None:
    """``scopes``: how each enclosing function, comprehension or class body binds ``name``, innermost last."""
    if _is_local_use(node, name, scopes):
        out.add((getattr(node, "lineno", 0), getattr(node, "col_offset", 0)))
    if isinstance(node, _FUNCTION):
        _visit_function(node, name, scopes, out)
    elif isinstance(node, _COMPREHENSION):
        first, *rest = node.generators
        _visit(first.iter, name, scopes, out)  # the first iterable runs in the enclosing scope
        inner = (*scopes, _binding(node, name))
        for part in (first.target, *first.ifs, *rest, *_results(node)):
            _visit(part, name, inner, out)
    elif isinstance(node, ast.ClassDef):
        for part in (*node.decorator_list, *node.bases, *node.keywords):
            _visit(part, name, scopes, out)
        for stmt in node.body:
            _visit(stmt, name, (*scopes, _Binding.CLASS), out)
    else:
        for child in ast.iter_child_nodes(node):
            _visit(child, name, scopes, out)


def _is_local_use(node: ast.AST, name: str, scopes: Sequence[_Binding]) -> bool:
    if isinstance(node, ast.keyword):  # f(name=...): a label for f's parameter
        return node.arg == name
    if isinstance(node, ast.arg):
        return node.arg == name
    return isinstance(node, ast.Name) and node.id == name and _resolves_locally(scopes)


def _visit_function(fn: _Function, name: str, scopes: tuple[_Binding, ...], out: set[tuple[int, int]]) -> None:
    """Decorators, defaults and annotations in the scope around ``fn``; parameters and body in its own."""
    for part in _outer_parts(fn):
        _visit(part, name, scopes, out)
    inner = (*scopes, _binding(fn, name))
    for part in (*_params(fn.args), *_body(fn)):
        _visit(part, name, inner, out)


def _outer_parts(fn: _Function) -> list[ast.AST]:
    """The parts of a function evaluated where it is defined: defaults, annotations, decorators, return type."""
    a = fn.args
    parts: list[ast.AST] = [*a.defaults, *filter(None, a.kw_defaults)]
    parts += filter(None, (x.annotation for x in _params(a)))
    if not isinstance(fn, ast.Lambda):
        parts += [*fn.decorator_list, *filter(None, [fn.returns])]
    return parts


def _params(a: ast.arguments) -> list[ast.arg]:
    return [x for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x is not None]


def _resolves_locally(scopes: Sequence[_Binding]) -> bool:
    """A bare name, used in the innermost of ``scopes``, refers to a local binding (not to a module-level def)."""
    for depth, binding in enumerate(reversed(scopes)):
        if binding is _Binding.LOCAL:
            return True
        if binding is _Binding.MAYBE_TARGET or (binding is _Binding.CLASS and depth == 0):
            return False
    return False


def _binding(scope: _Function | _Comprehension, name: str) -> _Binding:
    """How ``scope`` binds ``name`` in its own body; an import, def, class or ``global`` outranks an assignment."""
    found = {_binding_of(node, name) for node in _own_nodes(scope)}
    if isinstance(scope, _FUNCTION) and _is_param(scope.args, name):
        found.add(_Binding.LOCAL)
    return next((b for b in (_Binding.MAYBE_TARGET, _Binding.NONLOCAL, _Binding.LOCAL) if b in found), _Binding.NONE)


def _stored(n: ast.Name) -> list[str]:
    return [n.id] if isinstance(n.ctx, (ast.Store, ast.Del)) else []


def _caught(n: ast.ExceptHandler) -> list[str]:
    return [n.name] if n.name else []


def _imported(n: ast.Import | ast.ImportFrom) -> list[str]:
    return [a.asname or a.name.split(".")[0] for a in n.names]


#: Per kind of node: the names it binds in the scope that holds it, and what a use of such a name then refers to.
_BINDERS: tuple[tuple[type | tuple[type, ...], Callable[[Any], list[str]], _Binding], ...] = (
    (ast.Name, _stored, _Binding.LOCAL),
    (ast.ExceptHandler, _caught, _Binding.LOCAL),
    ((ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef), lambda n: [n.name], _Binding.MAYBE_TARGET),
    ((ast.Import, ast.ImportFrom), _imported, _Binding.MAYBE_TARGET),
    (ast.Global, lambda n: n.names, _Binding.MAYBE_TARGET),
    (ast.Nonlocal, lambda n: n.names, _Binding.NONLOCAL),
)


def _binding_of(node: ast.AST, name: str) -> _Binding:
    """What one node binds ``name`` to, in the scope that holds it."""
    for kinds, bound, binding in _BINDERS:
        if isinstance(node, kinds):
            return binding if name in bound(node) else _Binding.NONE
    return _Binding.NONE


def _is_param(a: ast.arguments, name: str) -> bool:
    return any(x.arg == name for x in _params(a))


def _results(node: _Comprehension) -> list[ast.expr]:
    return [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]


def _body(scope: _Function) -> list[ast.AST]:
    return [scope.body] if isinstance(scope, ast.Lambda) else list(scope.body)


def _own_nodes(scope: _Function | _Comprehension) -> list[ast.AST]:
    """The nodes evaluated in ``scope`` itself: not inside a nested function, class or comprehension (their names are
    their own), but each nested def or class node itself (its name binds here)."""
    if isinstance(scope, _COMPREHENSION):
        first, *rest = scope.generators
        stack: list[ast.AST] = [first.target, *first.ifs, *rest, *_results(scope)]
    else:
        stack = _body(scope)
    out: list[ast.AST] = []
    while stack:
        node = stack.pop()
        out.append(node)
        if not isinstance(node, _NEW_SCOPE):
            stack.extend(ast.iter_child_nodes(node))
    return out
