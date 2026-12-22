"""What a Python file's imports name, read from the records the parser stores on its File node (``py_imports``).

Dead-code rules ask two questions of them: which repository module an import names (does another module take a name
from this one?), and which dotted path a name bound by an import stands for (is a base class from outside the
repository?). The answers are deliberately inclusive: which import root a project uses is unknown, so a module
answers to its path from the repository root and to every shorter suffix of it.
"""

from __future__ import annotations

from typing import TypedDict, cast

from code_intel.models import Node

PACKAGE_INITS = ("__init__.py", "__init__.pyi")


class ImportChoice(TypedDict):
    """One thing an import may bind a name to (a File node's ``import_choices``: name -> these, last in the source first)."""

    target: str | None  # its node; None for one outside the repository, or without a node
    module: str  # what the import takes it from, as written: ``a.b``, ``..m``


class PyImport(TypedDict, total=False):
    """One import statement's record, as pipeline/parser.py writes it (``import a.b as c`` / ``from .m import x``)."""

    module_path: str  # ``a.b``; ``m`` (without the dots) for a relative import
    names: list[list[str | None]]  # [[name, alias or None], ...]; ``import a.b as c`` gives [["b", "c"]]
    style: str  # "import" or "from_import"
    is_relative: bool
    dot_count: int
    is_star: bool
    line: int
    deferred: bool  # in a function or class body: bound only when that runs
    branch: bool  # at module scope in an ``if``, a ``try``, a ``with`` or a loop: it may not run, or not last


def records(file_node: Node | None) -> list[PyImport]:
    """The file's import records, in source order; none for a file the parser stored none for."""
    if file_node is None or not file_node.metadata:
        return []
    return cast("list[PyImport]", file_node.metadata.get("py_imports") or [])


def module_keys(file_path: str) -> list[str]:
    """Dotted names a Python file can be imported by: ``src/shop/cart.py`` -> ``src.shop.cart``, ``shop.cart``,
    ``cart``. A wrong extra match can only keep code alive."""
    stem = file_path.rsplit(".", 1)[0].split("/")
    if stem and stem[-1] == "__init__":
        stem = stem[:-1]
    return [".".join(stem[i:]) for i in range(len(stem))]


def imported_module(file_path: str, rec: PyImport) -> str:
    """The dotted module *rec* names, a relative import resolved against the importing file; "" when it climbs
    above the repository root."""
    module = rec.get("module_path") or ""
    dots = int(rec.get("dot_count") or 0)
    if not rec.get("is_relative") and not dots:
        return module
    base = file_path.split("/")[:-1]
    up = max(dots - 1, 0)
    if up > len(base):
        return ""
    return ".".join([*base[: len(base) - up], *([module] if module else [])])


def bound_names(file_node: Node | None) -> dict[str, str]:
    """Each name the file's imports bind -> the dotted path it stands for: ``nn`` -> ``torch.nn``, ``HFTrainer`` ->
    ``transformers.Trainer``; ``os`` -> ``os`` for ``import os.path``. A relative import's path keeps its dots."""
    out: dict[str, str] = {}
    for rec in records(file_node):
        if not rec.get("is_star"):
            out.update(_bound_by(rec))
    return out


def _bound_by(rec: PyImport) -> dict[str, str]:
    module = "." * int(rec.get("dot_count") or 0) + (rec.get("module_path") or "")
    names = rec.get("names") or []
    if rec.get("style") == "import":
        return _bound_by_import(module, names)
    prefix = module if module.endswith(".") else f"{module}."
    return {str(alias or name): prefix + str(name) for name, alias in names}


def _bound_by_import(module: str, names: list[list[str | None]]) -> dict[str, str]:
    if names:  # `import a.b as c` binds `c` to a.b
        return {str(names[0][1] or names[0][0]): module}
    root = module.split(".", 1)[0]  # `import a.b` binds `a`
    return {root: root} if root else {}
