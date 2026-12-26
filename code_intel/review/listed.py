"""Strings that name code.

A string in a list, set or dict can name one of the repository's own symbols: an ignore list of a docstring check, a
skip list, a plugin registry, an entry point. Adding or removing such a string changes what the code that reads the
collection does to that symbol. No import or call links them, so the graph has no edge, and a reviewer shown the
change never sees the symbol. This module makes that link for the strings a change adds or removes.

It reads Python with :mod:`ast` and needs no graph, so it is cheap enough to run on any change."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Protocol

from pipeline.languages.of_file import is_python_text
from pipeline.source import parse_python

ROOTS = ("", "src/", "lib/")  # where a repository keeps its top-level packages
MAX_READERS = 5  # the readers shown per collection: enough to find the check, few enough to stay a pointer
MAX_PER_LIST = 5  # pointers per changed collection: a rewritten list is one change to review, not one per entry
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
COLLECTIONS = (ast.List, ast.Tuple, ast.Set, ast.Dict)
# At least one dot, so a bare word ("name", "id") never resolves; ":" joins an entry point's module and attribute.
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?::[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)?")


class ChangeView(Protocol):
    """What the detectors read of a change. Sides are "base" and "head"; paths are repository-relative."""

    added: dict[str, set[int]]  # head path -> the lines the change adds
    removed: dict[str, set[int]]  # base path -> the lines the change deletes

    def read(self, side: str, path: str) -> str | None: ...
    def exists(self, path: str) -> bool: ...  # at head
    def uses(self, word: str) -> list[tuple[str, int]]: ...  # (path, line) of head .py lines naming the whole word


@dataclass(frozen=True)
class Site:
    path: str
    start: int
    end: int
    note: str
    kind: str = "definition"  # definition | reader | generated: code worth showing; input: a whole file, named only


@dataclass(frozen=True)
class Pointer:
    """One flag: what the change did, why it matters elsewhere, and the sites to read."""

    rule: str
    title: str
    path: str
    line: int
    side: str  # "head" or "base": where path:line is
    sites: tuple[Site, ...]
    fix: tuple[Site, ...] = ()  # the regions a fix must edit, proved by the detector: not a line it cannot know


def parse(source: str | None) -> ast.Module | None:
    try:
        return parse_python(source) if source is not None else None
    except (SyntaxError, ValueError):  # a file of another Python version, or not Python at all
        return None


def module_file(parts: list[str], view: ChangeView) -> str | None:
    """The head file of the dotted module *parts*, as a package's module or its __init__."""
    stem = "/".join(parts)
    candidates = (f"{root}{stem}{suffix}" for root in ROOTS for suffix in (".py", "/__init__.py"))
    return next((path for path in candidates if view.exists(path)), None)


def symbol_span(source: str | None, qual: str) -> tuple[int, int] | None:
    """Lines (first, last) of the class or function *qual* ("Outer.method") in *source*; the whole file for ""."""
    tree = parse(source)
    if tree is None or source is None:
        return None
    if not qual:
        return 1, max(1, source.count("\n") + 1)
    node: ast.AST = tree
    for name in qual.split("."):
        body = getattr(node, "body", [])
        found = next((n for n in body if isinstance(n, DEFS) and n.name == name), None)
        if found is None:
            return None
        node = found
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])  # pyright: ignore[reportAttributeAccessIssue]
    return first, node.end_lineno or first  # pyright: ignore[reportAttributeAccessIssue]


def target(text: str, view: ChangeView) -> tuple[str, str] | None:
    """(head path, qualified name) of the repository symbol *text* names, or None. Forms: a dotted name
    ("pkg.mod.Class.method"), an entry point ("pkg.mod:func"), a path ("pkg/mod.py") and a test id
    ("pkg/mod.py::Class::test"). The longest dotted prefix that is a module wins; "" names the module itself."""
    if text.endswith(".py") or ".py::" in text:
        path, _, rest = text.partition("::")
        qual = rest.replace("::", ".")
        return (path, qual) if view.exists(path) and _defines(view, path, qual) else None
    if not DOTTED.fullmatch(text):
        return None
    parts = text.replace(":", ".").split(".")
    for cut in range(len(parts), 0, -1):
        path = module_file(parts[:cut], view)
        if path:
            qual = ".".join(parts[cut:])
            return (path, qual) if _defines(view, path, qual) else None
    return None


def _defines(view: ChangeView, path: str, qual: str) -> bool:
    return symbol_span(view.read("head", path), qual) is not None


def listed_strings(source: str | None, lines: set[int]) -> list[tuple[int, str, str]]:
    """(line, string, collection name) for each string on *lines* that is an element of a list, tuple, set or dict
    written in an assignment to a name: the shape of an ignore list or a registry."""
    tree = parse(source)
    if tree is None or not lines:
        return []
    found = []
    for node in ast.walk(tree):
        name = _assigned_name(node)
        if name:
            found += [(line, text, name) for line, text in _strings_in(getattr(node, "value", None), lines)]
    return found


def _assigned_name(node: ast.AST) -> str:
    targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
    if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) or len(targets) != 1:
        return ""
    first = targets[0]
    return first.id if isinstance(first, ast.Name) else first.attr if isinstance(first, ast.Attribute) else ""


def _strings_in(value: ast.AST | None, lines: set[int]) -> list[tuple[int, str]]:
    if value is None:
        return []
    elements = [
        e
        for node in ast.walk(value)
        if isinstance(node, COLLECTIONS)
        for e in ([*node.keys, *node.values] if isinstance(node, ast.Dict) else node.elts)
    ]
    return [(e.lineno, e.value) for e in elements if isinstance(e, ast.Constant) and isinstance(e.value, str) and e.lineno in lines]


def pointers(view: ChangeView) -> list[Pointer]:
    """A pointer for each string the change adds to or removes from a collection that names a repository symbol."""
    removed = _changed_strings(view, "base", view.removed)
    added = _changed_strings(view, "head", view.added)
    moved = {text for _, _, text, _ in removed} & {text for _, _, text, _ in added}  # reordered or reformatted
    # Removals come first: taking an entry out of a skip list turns its check on, which is where a failure appears.
    found: dict[tuple[str, str], list[Pointer]] = {}
    for path, line, text, name, side in [(*r, "base") for r in removed] + [(*a, "head") for a in added]:
        if text not in moved and len(found.setdefault((path, name), [])) < MAX_PER_LIST:
            found[(path, name)] += _pointer(view, path, line, text, name, side)
    return [p for group in found.values() for p in group]


def _changed_strings(view: ChangeView, side: str, by_file: dict[str, set[int]]) -> list[tuple[str, int, str, str]]:
    return [
        (path, line, text, name)
        for path, lines in by_file.items()
        if is_python_text(path, view.read(side, path) or "")
        for line, text, name in listed_strings(view.read(side, path), lines)
    ]


def _pointer(view: ChangeView, path: str, line: int, text: str, name: str, side: str) -> list[Pointer]:
    named = target(text, view)
    if named is None:
        return []
    where, qual = named
    first, last = symbol_span(view.read("head", where), qual) or (1, 1)
    readers = [(p, n) for p, n in view.uses(name) if not (side == "head" and p == path and n == line)]
    verb, prep = ("removes", "from") if side == "base" else ("adds", "to")
    title = (
        f"the change {verb} `{text}` {prep} `{name}`: whatever reads `{name}` now treats "
        f"{qual or where} differently. Check it against that reader"
    )
    sites = (
        Site(where, first, last, f"what `{text}` names"),
        *(Site(p, n, n, f"reads `{name}`", "reader") for p, n in readers[:MAX_READERS]),
    )
    now = "runs on it" if side == "base" else "skips it"
    fix = Site(where, first, last, f"`{qual or where}` is what `{text}` names: the check reading `{name}` now {now}")
    return [Pointer("listed-symbol", title, path, line, side, sites, (fix,))]
