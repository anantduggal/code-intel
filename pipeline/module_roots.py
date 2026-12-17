"""Names a Python file binds only to modules outside the repository.

``os.path.join(...)`` reads ``join`` of the standard library and ``whisper.tokenizer.get_tokenizer(...)`` reads
``get_tokenizer`` of a third-party package: neither can reach a repository function of the same name, so neither
keeps one alive (pipeline/references.py leaves such reads out of ``name_reads``).

A name is such a root only when all of these hold, so a doubtful case keeps its reads, which errs toward alive:

- every statement that binds it in the file is a plain ``import a`` / ``import a.b`` / ``import a.b as name``;
- the top-level name of each of those modules is no repository module's, matched as inclusively as
  pipeline/py_imports.py matches modules (``src/shop/cart.py`` claims ``src``, ``shop`` and ``cart``), and is no
  name the repository's packaging declares (pipeline/package_names.py: ``package_dir={"shop": "src"}``);
- the repository's root is not itself a package: one whose root holds ``__init__.py`` is imported by a name its
  paths cannot tell (its directory may be checked out as ``toolkit-main``), so no root counts as outside there;
- the file never binds the name another way: every identifier with that text outside import statements is a load
  (no assignment, parameter, ``def``, loop target, ``global`` or ``from`` import).
"""

from __future__ import annotations

import functools
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from pipeline.package_names import declared_import_names
from pipeline.py_imports import module_keys

_IMPORTS = ("import_statement", "import_from_statement", "future_import_statement")


#: In repo_tops: every top-level name may be the repository's (its root is a package), so none is outside.
ANY_NAME = "*"


def repo_tops(file_paths: Iterable[str], repo_path: Path | None = None) -> frozenset[str]:
    """Every top-level name a repository module can be imported by: from its path, and (given *repo_path*) from the
    repository's packaging metadata. Holds ANY_NAME when the root is a package."""
    paths = [p for p in file_paths if p.endswith((".py", ".pyi"))]
    tops = {key.split(".", 1)[0] for path in paths for key in module_keys(path)}
    if "__init__.py" in paths or "__init__.pyi" in paths:
        tops.add(ANY_NAME)
    return frozenset(tops | (declared_import_names(repo_path, paths) if repo_path is not None else frozenset()))


def foreign_roots(tree: Any, tops: frozenset[str], loads: Mapping[str, int]) -> frozenset[str]:
    """The names of the parsed file *tree* that stand only for outside modules. *loads*: how many times the file
    reads each name as a value or as an attribute's object."""
    names = set() if ANY_NAME in tops else _imported_only_from_outside(tree, tops)
    if not names:
        return frozenset()
    seen = _identifier_counts(tree, names)
    return frozenset(name for name in names if seen[name] == loads.get(name, 0))


def _imported_only_from_outside(tree: Any, tops: frozenset[str]) -> set[str]:
    """Names every import statement of the file binds by a plain ``import`` of a module outside the repository."""
    external: dict[str, bool] = {}
    for stmt in _import_statements(tree):
        plain = stmt.type == "import_statement"
        for bound, module in _bound_names(stmt):
            outside = plain and module.split(".", 1)[0] not in tops
            external[bound] = external.get(bound, True) and outside
    return {name for name, outside in external.items() if outside}


def _bound_names(stmt: Any) -> Iterator[tuple[str, str]]:
    """(bound name, module) for each name an import statement binds; the module is "" for a ``from`` import."""
    if stmt.type != "import_statement":
        for c in stmt.children_by_field_name("name"):
            alias = c.child_by_field_name("alias") if c.type == "aliased_import" else None
            yield _text(alias if alias is not None else c).rsplit(".", 1)[-1], ""
        return
    for c in stmt.named_children:
        if c.type == "dotted_name":
            yield _text(c).split(".", 1)[0], _text(c)
        elif c.type == "aliased_import" and (alias := c.child_by_field_name("alias")) is not None:
            yield _text(alias), _text(c.child_by_field_name("name") or alias)


def _identifier_counts(tree: Any, names: set[str]) -> Counter[str]:
    """How many identifiers with each of *names* the file has outside import statements, attribute names and
    keyword-argument names: the loads and the bindings."""
    from tree_sitter import QueryCursor

    counts: Counter[str] = Counter()
    for node in QueryCursor(_query(tree.language, "(identifier) @id")).captures(tree.root_node).get("id", []):
        text = _text(node)
        if text in names and not _not_a_name(node):
            counts[text] += 1
    return counts


def _not_a_name(node: Any) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "attribute":
        return parent.child_by_field_name("attribute") == node
    if parent.type == "keyword_argument":
        return parent.child_by_field_name("name") == node
    return _in_import(parent)


def _in_import(node: Any) -> bool:
    for _ in range(3):  # identifier -> dotted_name -> aliased_import -> statement
        if node is None or node.type in _IMPORTS:
            return node is not None
        node = node.parent
    return False


def _import_statements(tree: Any) -> list[Any]:
    from tree_sitter import QueryCursor

    query = _query(tree.language, "[(import_statement) (import_from_statement)] @imp")
    return list(QueryCursor(query).captures(tree.root_node).get("imp", []))


@functools.cache
def _query(language: Any, source: str) -> Any:
    from tree_sitter import Query

    return Query(language, source)


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text is not None else ""
