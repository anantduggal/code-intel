"""Top-level import names a repository's own packaging metadata declares.

A repository's paths do not always say how its code is imported. ``package_dir={"shop": "src"}`` installs
``src/cart.py`` as ``shop.cart``, and a repository whose root holds ``__init__.py`` is imported by its directory's
name. pipeline/module_roots.py must count such names as the repository's, or ``import shop.cart; shop.cart.total()``
would look like a read through an outside module.

Read from setup.py (its ``setup(...)`` call, without running it), setup.cfg and pyproject.toml in the root and in every
directory above a Python file: the distribution name, ``packages``, ``py_modules`` and the keys of ``package_dir``.
Dependencies are not read: they name other projects' modules.
"""

from __future__ import annotations

import ast
import configparser
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any


def declared_import_names(repo_path: Path, py_paths: Iterable[str]) -> frozenset[str]:
    """Top-level names the packaging metadata of *repo_path* declares, plus the root directory's name when the root is
    a package. *py_paths*: the repository-relative Python files."""
    paths = list(py_paths)
    names: set[str] = {repo_path.resolve().name} if "__init__.py" in paths else set()
    for project in _project_dirs(repo_path, paths):
        names.update(_setup_py(project / "setup.py"))
        names.update(_setup_cfg(project / "setup.cfg"))
        names.update(_pyproject(project / "pyproject.toml"))
    return frozenset(top for name in names for top in _tops(name))


def _project_dirs(repo_path: Path, paths: list[str]) -> list[Path]:
    dirs = {"/".join(Path(p).parts[:i]) for p in paths for i in range(len(Path(p).parts))}
    return [repo_path / d if d else repo_path for d in sorted(dirs)]


def _tops(name: str) -> Iterator[str]:
    top = name.strip().split(".", 1)[0].replace("-", "_")
    if top.isidentifier():
        yield top
        yield top.lower()


def _setup_py(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_bytes())
    except (OSError, SyntaxError, ValueError):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called_name(node.func) == "setup":
            for kw in node.keywords:
                if kw.arg in ("name", "packages", "py_modules", "package_dir"):
                    names.update(_literal_strings(kw.value))
    return names


def _called_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _literal_strings(node: ast.expr) -> list[str]:
    """A string literal, the string elements of a list or tuple, or the string keys of a dict."""
    items: list[ast.expr | None] = [node]
    if isinstance(node, (ast.List, ast.Tuple)):
        items = list(node.elts)
    elif isinstance(node, ast.Dict):
        items = list(node.keys)
    return [i.value for i in items if isinstance(i, ast.Constant) and isinstance(i.value, str) and i.value]


def _setup_cfg(path: Path) -> set[str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        if not parser.read(path, encoding="utf-8"):
            return set()
    except (configparser.Error, UnicodeDecodeError):
        return set()
    names = {parser.get("metadata", "name", fallback="")}
    for key in ("packages", "py_modules"):
        names.update(parser.get("options", key, fallback="").split())
    package_dir = parser.get("options", "package_dir", fallback="")
    names.update(line.split("=", 1)[0] for line in package_dir.splitlines() if "=" in line)
    return {n for n in names if n and n != "find:"}


def _pyproject(path: Path) -> set[str]:
    try:
        import tomllib

        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    tool = data.get("tool", {})
    setuptools, poetry = tool.get("setuptools", {}), tool.get("poetry", {})
    names = {_str(data.get("project", {}).get("name")), _str(poetry.get("name"))}
    names.update(_strs(setuptools.get("packages")) + _strs(setuptools.get("py-modules")))
    names.update(_strs(list(setuptools.get("package-dir", {}) or {})))
    names.update(_str(p.get("include")) for p in poetry.get("packages", []) if isinstance(p, dict))
    names.add(_str(tool.get("flit", {}).get("module", {}).get("name")))
    return {n for n in names if n}


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _strs(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []
