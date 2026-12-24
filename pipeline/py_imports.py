"""What a Python file's imports name, read from the records the parser stores on its File node (``py_imports``).

Dead-code rules ask two questions of them: which repository module an import names (does another module take a name
from this one?), and which dotted path a name bound by an import stands for (is a base class from outside the
repository?). The answers are deliberately inclusive: which import root a project uses is unknown, so a module
answers to its path from the repository root and to every shorter suffix of it.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, TypedDict, cast

from code_intel.constants import NodeKind
from code_intel.models import Edge, Node

PACKAGE_INITS = ("__init__.py", "__init__.pyi")


class ImportChoice(TypedDict):
    """One thing an import may bind a name to (a File node's ``import_choices``: name -> these, last in the source first)."""

    target: str | None  # its node; None for one outside the repository, or without a node
    module: str  # what the import takes it from, as written: ``a.b``, ``..m``


#: File node metadata: what the imports in its functions and class bodies bind (``_ImportChoices.record_own``).
OWN_IMPORTS = "own_imports"


class PyImport(TypedDict, total=False):
    """One import statement's record, as pipeline/parser.py writes it (``import a.b as c`` / ``from .m import x``)."""

    module_path: str  # ``a.b``; ``m`` (without the dots) for a relative import
    names: list[list[str | None]]  # [[name, alias or None], ...]; ``import a.b as c`` gives [["b", "c"]]
    style: str  # "import" or "from_import"
    is_relative: bool
    dot_count: int
    is_star: bool
    line: int
    at: list[list[int]]  # where the module is written, then each of ``names``: [line, column in characters]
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
            out.update(bound_by(rec))
    return out


def bound_by(rec: PyImport) -> dict[str, str]:
    """``bound_names`` of one import statement."""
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


def import_bindings(edge: Edge, files: dict[str, str]) -> list[tuple[str, str]]:
    """The (local name, node id) pairs one IMPORTS edge binds in the importing file.

    An alias wins (``import a.b as w``, ``from x import y as w``). ``from x import y`` binds ``y``, and a module import
    binds module names (see ``_module_bindings``). ``from m import Y``, Y having no node, binds nothing: the edge only
    points at m's File, and neither ``m`` (rich's ``repr(self)`` next to ``from .repr import Result`` is the builtin)
    nor ``Y`` names that File.
    """
    if edge.metadata.get("name_without_node"):
        return []
    alias = edge.metadata.get("alias")
    if alias:
        return [(alias, edge.target_id)]
    target_parts = edge.target_id.rsplit(":", 2)  # "{file_path}:{name}:{kind}"
    if len(target_parts) < 3:
        return []
    if target_parts[2] != NodeKind.FILE:
        return [(target_parts[1], edge.target_id)]
    return _module_bindings(edge, target_parts[0], files)


def _module_bindings(edge: Edge, module_file: str, files: dict[str, str]) -> list[tuple[str, str]]:
    """The names an unaliased module import binds, with their nodes.

    ``from pkg import mod`` binds ``mod``; ``import a`` binds ``a``. ``import a.b.c`` binds ``a`` as Python does, and
    makes ``a.b`` and ``a.b.c`` what they name: the packages map to their ``__init__.py`` when that file is in the graph
    (a namespace package has none, and nothing is guessed), and ``a.b.c`` to the module the statement resolved to.
    """
    if edge.metadata.get("import_style") != "import":  # ``from pkg import mod`` / ``from . import mod``
        path = PurePosixPath(module_file)
        return [((path.parent.name if path.stem == "__init__" else path.stem), edge.target_id)]
    import_path = edge.metadata.get("import_path") or ""
    if "." not in import_path:
        return [(import_path, edge.target_id)] if import_path else []
    names = import_path.split(".")
    packages = _package_dirs(names, module_file)
    if packages is None:
        return []
    bound = [(".".join(names[: k + 1]), files.get(str(d / "__init__.py"))) for k, d in enumerate(packages)]
    return [(name, target) for name, target in bound if target] + [(import_path, edge.target_id)]


def _package_dirs(names: Sequence[str], module_file: str) -> list[PurePosixPath] | None:
    """The folders of the packages on the path of ``import a.b.c`` (``a``, ``a/b``), from the file that statement
    resolved to.

    None unless that file is module ``a.b.c`` itself (its path ends ``a/b/c.py`` or ``a/b/c/__init__.py``), so a
    resolver fallback to some other file can never bind ``a`` to the wrong package.
    """
    path = PurePosixPath(module_file)
    path = path.parent if path.stem == "__init__" else path.with_suffix("")
    if path.parts[-len(names) :] != tuple(names):
        return None
    return [path.parents[len(names) - 2 - k] for k in range(len(names) - 1)]


def bound_by_record(rec: Mapping[str, Any]) -> list[str]:
    """The names one import record binds: each alias or name, or ``a`` for ``import a.b.c``."""
    pairs = rec.get("names") or []
    if not pairs:  # ``import a.b.c`` binds ``a``
        return [rec.get("module_path", "").split(".", 1)[0]]
    return [pair[1] if len(pair) > 1 and pair[1] else pair[0] for pair in pairs]


def imported_name(imp: Mapping[str, Any], name: str) -> str | None:
    """The name in the imported module that a ``py_imports`` entry binds to ``name`` here (``x as name``), or None."""
    return next((n for n, alias in imp.get("names") or () if (alias or n) == name), None)


_TYPING = frozenset({"typing", "typing_extensions", "collections.abc"})


def imported_as(imports: Sequence[Mapping[str, Any]], written: str) -> Iterator[tuple[str, str]]:
    """Which name of which module outside ``written`` is by the imports of a file: (``functools``, ``wraps``) for ``ft.wraps``; more than one
    where a star import may bind it, too."""
    root, _, rest = written.partition(".")
    for imp in imports:
        module = imp.get("module_path") or ""
        if imp.get("dot_count"):
            continue
        if imp.get("is_star"):
            yield module, written
        elif imp.get("style") != "import":
            if (original := imported_name(imp, root)) is not None:
                yield module, f"{original}.{rest}" if rest else original
        elif rest and root in bound_by_record(imp):
            plain = root == module.partition(".")[0]
            if not plain:
                yield module, rest
            elif written.startswith(f"{module}."):
                yield module, written.removeprefix(f"{module}.")


def typing_name(imports: Sequence[Mapping[str, Any]], written: str) -> str | None:
    """The name in ``typing``, ``typing_extensions`` or ``collections.abc`` that ``written`` (``Literal``, ``t.Literal``) is by the imports of a file."""
    return next((name for module, name in imported_as(imports, written) if module in _TYPING and "." not in name), None)
