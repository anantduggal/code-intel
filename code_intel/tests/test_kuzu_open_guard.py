"""Every Kuzu database is opened through ``code_intel.db.open_database`` (bounded ``max_db_size``).

An uncapped ``kuzu.Database`` reserves 8 TB of address space, and every later ``fork`` in that process pays for it:
measured on macOS, one spawn of ``git --version`` took 20-27 ms with no database open or with capped ones, 60 ms with
one default-sized database open, and 249 ms with five. Builds and the MCP server shell out to git after opening the
graph, so one stray open slows every git call after it.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALLOWED = {
    ("code_intel/db.py", "open_database"),
    # runs under every dead-code eval arm, including checkouts older than open_database; applies the same cap
    ("eval/dead/_ci_extract.py", "_open_raw"),
}


class _Finder(ast.NodeVisitor):
    """Collects ``kuzu.Database(...)`` calls and ``from kuzu import Database``, with the innermost enclosing function."""

    def __init__(self, rel: str) -> None:
        self.rel, self.stack, self.hits = rel, ["<module>"], []

    def _scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _scope

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "kuzu" and any(a.name == "Database" for a in node.names):
            self.hits.append(f"{self.rel}:{node.lineno} imports kuzu.Database")

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        is_raw = isinstance(f, ast.Attribute) and f.attr == "Database" and isinstance(f.value, ast.Name) and f.value.id == "kuzu"
        if is_raw and (self.rel, self.stack[-1]) not in ALLOWED:
            self.hits.append(f"{self.rel}:{node.lineno} kuzu.Database(...) in {self.stack[-1]}")
        self.generic_visit(node)


def _raw_opens() -> list[str]:
    hits: list[str] = []
    for top in ("code_intel", "pipeline", "search", "eval"):
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            finder = _Finder(rel)
            finder.visit(ast.parse(path.read_text(encoding="utf-8"), filename=rel))
            hits += finder.hits
    return hits


def test_every_kuzu_database_is_opened_through_open_database() -> None:
    hits = _raw_opens()
    assert not hits, "open Kuzu with code_intel.db.open_database(path, read_only=...) instead:\n" + "\n".join(hits)
