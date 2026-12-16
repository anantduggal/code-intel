"""An independent symbol inventory (stdlib ``ast``), so every tool's verdicts land on one key space.

A symbol key is ``"<repo-relative file>::<qualname>"``:
    function  ``f``                module-level def
    method    ``Cls.m``            def in a class body (nested classes: ``Outer.Inner.m``)
    class     ``Cls`` / ``Outer.Inner``
    nested    ``outer.<locals>.inner``   def inside a function (closures, decorated registrations)
    variable  ``NAME``             module-level assignment target (``constant`` when NAME is UPPER_CASE)
    import    ``name``             a name a module-level import binds

``start`` is the first line of the decorators, ``line`` the ``def``/``class``/assignment line, ``end`` the last line.
"""

from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

_CONSTANT_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")


@dataclass(frozen=True)
class Symbol:
    file: str
    qualname: str
    kind: str  # function | method | class | nested | constant | variable | import
    name: str
    line: int
    start: int
    end: int
    parent_class: str = ""  # qualname of the enclosing class for methods
    bases: tuple[str, ...] = ()  # textual base-class expressions for classes
    decorators: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.file}::{self.qualname}"

    def as_dict(self) -> dict:
        return asdict(self)


def tracked_py_files(repo: Path) -> list[str]:
    from eval.dead.fixtures import git_env

    out = subprocess.run(["git", "ls-files", "-z", "--", "*.py"], cwd=repo, capture_output=True, text=True, check=True, env=git_env())
    return sorted(p for p in out.stdout.split("\0") if p)


def _decorator_text(src_lines: list[str], dec: ast.expr) -> str:
    return ast.get_source_segment("\n".join(src_lines), dec) or ""


class _Collector(ast.NodeVisitor):
    def __init__(self, file: str, source: str) -> None:
        self.file = file
        self.source = source
        self.out: list[Symbol] = []
        self.scope: list[tuple[str, str]] = []  # (kind, name): kind in {"class", "function"}

    def _qual(self, name: str) -> str:
        parts: list[str] = []
        for kind, n in self.scope:
            parts.append(n)
            if kind == "function":
                parts.append("<locals>")
        return ".".join([*parts, name])

    def _defn(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, kind: str) -> None:
        start = min([d.lineno for d in node.decorator_list] + [node.lineno])
        decorators = tuple(ast.get_source_segment(self.source, d) or "" for d in node.decorator_list)
        parent_class = ""
        if self.scope and self.scope[-1][0] == "class":
            parent_class = ".".join(n for _, n in self.scope)
        bases: tuple[str, ...] = ()
        if isinstance(node, ast.ClassDef):
            bases = tuple(ast.get_source_segment(self.source, b) or "" for b in node.bases)
        self.out.append(
            Symbol(
                self.file,
                self._qual(node.name),
                kind,
                node.name,
                node.lineno,
                start,
                node.end_lineno or node.lineno,
                parent_class,
                bases,
                decorators,
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        in_function = any(k == "function" for k, _ in self.scope)
        self._defn(node, "nested" if in_function else "class")
        self.scope.append(("class", node.name))
        self.generic_visit(node)
        self.scope.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if any(k == "function" for k, _ in self.scope):
            kind = "nested"
        elif self.scope and self.scope[-1][0] == "class":
            kind = "method"
        else:
            kind = "function"
        self._defn(node, kind)
        self.scope.append(("function", node.name))
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func


def _module_level(tree: ast.Module, file: str) -> list[Symbol]:
    out: list[Symbol] = []

    def walk(body: list[ast.stmt]) -> None:
        for stmt in body:
            # module-level control flow (if TYPE_CHECKING / try-except ImportError / if sys.platform) still binds globals
            if isinstance(stmt, (ast.If, ast.Try)):
                walk(stmt.body)
                walk(getattr(stmt, "orelse", []))
                for h in getattr(stmt, "handlers", []):
                    walk(h.body)
                walk(getattr(stmt, "finalbody", []))
                continue
            end = stmt.end_lineno or stmt.lineno
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for t in targets:
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name):
                            kind = "constant" if _CONSTANT_RE.match(n.id) else "variable"
                            out.append(Symbol(file, n.id, kind, n.id, stmt.lineno, stmt.lineno, end))
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    bound = alias.asname or alias.name.split(".", 1)[0]
                    out.append(Symbol(file, bound, "import", bound, stmt.lineno, stmt.lineno, end))

    walk(tree.body)
    return out


def inventory_file(repo: Path, file: str) -> list[Symbol]:
    path = repo / file
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=file)
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return []
    c = _Collector(file, source)
    c.visit(tree)
    return c.out + _module_level(tree, file)


def inventory(repo: Path, files: list[str] | None = None) -> list[Symbol]:
    out: list[Symbol] = []
    for f in files if files is not None else tracked_py_files(repo):
        out.extend(inventory_file(repo, f))
    return out


class Index:
    """Lookups from a tool's (file, line, name) or (file, qualname) to inventory symbols."""

    def __init__(self, symbols: list[Symbol]) -> None:
        self.by_key = {s.key: s for s in symbols}
        self.by_file_line: dict[tuple[str, int], list[Symbol]] = {}
        for s in symbols:
            for ln in {s.line, s.start}:
                self.by_file_line.setdefault((s.file, ln), []).append(s)

    def at(self, file: str, line: int, name: str | None = None) -> Symbol | None:
        cands = self.by_file_line.get((file, line), [])
        if name is not None:
            cands = [s for s in cands if s.name == name] or cands
        # prefer definitions over variables/imports sharing a line
        order = {"class": 0, "function": 1, "method": 2, "nested": 3, "constant": 4, "variable": 5, "import": 6}
        return min(cands, key=lambda s: order.get(s.kind, 9)) if cands else None

    def get(self, file: str, qualname: str) -> Symbol | None:
        return self.by_key.get(f"{file}::{qualname}")
