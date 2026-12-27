"""What is code in a source file and what is only its text: docstrings, comments and layout.

Python is compared by syntax tree, one symbol at a time, without the symbols nested in it (each has its own entry). TS/JS
is judged by line. Other languages are not read here: a caller takes every line of theirs for code.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from tree_sitter import Tree

from code_intel.review.wording import PlainStrings
from pipeline.languages.grammars import syntax_tree
from pipeline.languages.of_file import as_text_says, suffix
from pipeline.source import parse_python
from pipeline.ts_components import code_of, markup_lines
from pipeline.ts_file_walker import _TS_EXTENSIONS
from pipeline.ts_parser import parse_file
from pipeline.ts_recover import lines_of_modules

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def docstring(node: ast.AST) -> ast.Constant | None:
    """The docstring of a module, class or function (of any other node with a body: a string it starts with), with its place."""
    body = getattr(node, "body", None)
    first = body[0] if isinstance(body, list) and body else None
    said = first.value if isinstance(first, ast.Expr) else None
    return said if isinstance(said, ast.Constant) and isinstance(said.value, str) else None


def drop_docstring(node: ast.AST) -> None:
    """Take the :func:`docstring` off a node."""
    if docstring(node) is not None:
        node.body = node.body[1:] or [ast.Pass()]  # type: ignore[attr-defined]


@dataclass(frozen=True)
class Definition:
    """One ``def`` or ``class`` statement of a symbol: its code, and its lines with its decorators'."""

    code: str
    first: int
    last: int
    header: str = ""  # a class's code without its body
    body: tuple[tuple[str, str], ...] = ()  # a class's own statements: (code, the attribute a plain ``x = …`` sets or "")
    returns: ast.expr | None = field(default=None, compare=False)  # what a function says that it gives


def dropped_attributes(before: list[Definition], after: list[Definition]) -> frozenset[str]:
    """The plain attributes a class lost, when losing them is all that changed in it; else empty. An annotated one is
    left out: it can be a field, which shapes the constructor."""
    if len(before) != 1 or len(after) != 1 or not after[0].header or before[0].header != after[0].header:
        return frozenset()
    kept = set(after[0].body)
    gone = [s for s in before[0].body if s not in kept]
    if tuple(s for s in before[0].body if s in kept) != after[0].body or not all(name for _, name in gone):
        return frozenset()
    return frozenset(name for _, name in gone)


def python_code(source: bytes, symbols: set[str]) -> dict[str, list[Definition]] | None:
    """Each of *symbols* (``Cart.total``) with its definitions in *source*, in order: a property has its getter's, its
    setter's and its deleter's. A definition that is not one of *symbols* is code of the one around it. None when this
    Python cannot parse the source."""
    try:
        tree = parse_python(source)
        found = _Definitions(symbols)
        found.visit(tree)
    except (SyntaxError, ValueError, RecursionError):  # ValueError: a null byte
        return None
    return dict(found.out)


class _Definitions(PlainStrings):
    def __init__(self, symbols: set[str]) -> None:
        self.symbols = symbols
        self.out: defaultdict[str, list[Definition]] = defaultdict(list)
        self.scope: list[str] = []

    def generic_visit(self, node: ast.AST) -> ast.AST | None:  # type: ignore[override]
        if not isinstance(node, _DEFS):
            return super().generic_visit(node)
        self.scope.append(node.name)
        name = ".".join(self.scope)
        drop_docstring(node)
        super().generic_visit(node)
        self.scope.pop()
        if name not in self.symbols:
            return node
        first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        last = node.end_lineno or node.lineno
        node.body = [s for s in node.body if not isinstance(s, ast.Pass)]
        if isinstance(node, ast.ClassDef):
            body = tuple((ast.dump(s), _plain_attribute(s)) for s in node.body)
            header = ast.dump(ast.ClassDef(node.name, node.bases, node.keywords, [], node.decorator_list))
            self.out[name].append(Definition(ast.dump(node), first, last, header, body))
        else:
            self.out[name].append(Definition(ast.dump(node), first, last, returns=node.returns))
        return None  # its own entry, so no part of the one around it


def _plain_attribute(node: ast.stmt) -> str:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id
    return ""


def module_level_lines(source: bytes) -> set[int]:
    """The lines of a Python file that are code outside every function, class and import."""
    try:
        body = parse_python(source).body
    except (SyntaxError, ValueError, RecursionError):
        return set()
    out: set[int] = set()
    while body:
        node = body.pop()
        text = isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        if text or isinstance(node, (*_DEFS, ast.Import, ast.ImportFrom)):
            continue
        inner = [c for c in ast.walk(node) if isinstance(c, (*_DEFS, ast.Import, ast.ImportFrom))]
        out |= set(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        out -= {ln for c in inner for ln in range(c.lineno, (c.end_lineno or c.lineno) + 1)}
    return out


#: Comments that the tools of Go obey (https://pkg.go.dev/cmd/compile#hdr-Compiler_Directives, https://pkg.go.dev/cmd/go#hdr-Build_constraints,
#: https://pkg.go.dev/cmd/cgo#hdr-C_references_to_Go).
_FOR_GO = (b"//go:", b"// +build", b"//line ", b"//export ")


#: ``import`` with something behind it that no import statement has there: a module can stand in a type then, and its tree is another one (:func:`parse_file`)
_LOADS = re.compile(rb"""import(?!\s*[\w$.{*"'])""")


def quiet_lines(path: str, source: bytes, asked: set[int] | None = None, read: Callable[[], Tree | None] | None = None) -> set[int]:
    """The lines of a TS/JS file that hold no code: comments alone, or nothing; of the lines *asked*, where the caller names some. Empty for any
    other file. *read*: gives the file as its grammar reads it, where the caller has that."""
    if asked is None:
        asked = set(range(1, source.count(b"\n") + 2))
    if not asked or suffix(as_text_says(path, source)) not in _TS_EXTENSIONS:
        return set()
    tree = read() if read is not None and not _LOADS.search(source) else None
    if tree is not None and not tree.root_node.has_error and code_of(path, source) is None:
        return asked & _without_code(tree.root_node, source, set(), asked=asked)
    parsed = parse_file(path, source)
    code = markup_lines(source, parsed.source) if parsed.code is not None else set[int]()
    code.update(lines_of_modules(parsed.tree, parsed.source))
    return asked & _without_code(parsed.tree.root_node, source, code, asked=asked)


def comments_of(path: str, source: bytes, lines: set[int]) -> set[int]:
    """Those of the *lines* of a Go file that hold no code. What a tool of Go obeys is code: ``//go:embed``. None of any other file."""
    tree = syntax_tree(path, source) if lines and suffix(path) == ".go" else None
    return lines & _without_code(tree.root_node, source, set(), _FOR_GO, lines) if tree is not None else set()


def _without_code(root: Any, source: bytes, code: set[int], obeyed: tuple[bytes, ...] = (), asked: set[int] | None = None) -> set[int]:
    """*code*: lines that hold some for another reason. *obeyed*: how a comment begins that is code. *asked*: only of these lines the answer counts,
    and what has none of them is not read: a file can hold ten thousand lines of functions."""
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if asked is not None and asked.isdisjoint(range(node.start_point[0] + 1, node.end_point[0] + 2)):
            continue
        if node.type == "comment" and not (obeyed and (node.text or b"").startswith(obeyed)):
            continue
        if node.child_count == 0 or "string" in node.type:  # a string whole: its text can look like a comment
            code.update(range(node.start_point[0] + 1, node.end_point[0] + 2))
        else:
            stack.extend(node.children)
    return set(range(1, source.count(b"\n") + 2)) - code
