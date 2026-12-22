"""Top-level import names a repository's own packaging metadata declares.

A repository's paths do not always say how its code is imported: ``package_dir={"shop": "src"}`` installs
``src/cart.py`` as ``shop.cart``. pipeline/module_roots.py must count such names as the repository's, or ``import
shop.cart; shop.cart.total()`` would look like a read through an outside module.

Read from setup.py (its ``setup(...)`` call, without running it; a name bound to a string at module level counts as
that string), setup.cfg and pyproject.toml in the root and in every directory above a Python file: the distribution
name, ``packages``, ``py_modules``, the keys of ``package_dir``, and Poetry, Flit and Hatch equivalents. Dependencies
are not read: they name other projects' modules. A file that is not a regular file, is over _MAX_BYTES, or does not
parse, or a value of an unexpected type, adds no names: metadata never fails a build.
"""

from __future__ import annotations

import ast
import configparser
import stat
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from pipeline import repo_files

_MAX_BYTES = 256 * 1024


def declared_import_names(repo_path: Path, py_paths: Iterable[str]) -> frozenset[str]:
    """Top-level names the packaging metadata of *repo_path* declares. *py_paths*: the repository-relative Python
    files."""
    names: set[str] = set()
    for project in _project_dirs(repo_path, list(py_paths)):
        names.update(_setup_py(read_small(repo_path, project / "setup.py")))
        names.update(_setup_cfg(read_small(repo_path, project / "setup.cfg")))
        names.update(_pyproject_names(pyproject(repo_path, project)))
    return frozenset(top for name in names for top in _tops(name))


def _project_dirs(repo_path: Path, paths: list[str]) -> list[Path]:
    dirs = {"/".join(Path(p).parts[:i]) for p in paths for i in range(len(Path(p).parts))}
    return [repo_path / d if d else repo_path for d in sorted(dirs)]


def read_small(root: Path, path: Path) -> str:
    """The text of a regular file of at most _MAX_BYTES; "" for anything else (missing, a FIFO, a link, a huge file)."""
    if not repo_files.is_file(root, path):  # noted, also when it is missing
        return ""
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BYTES:
            return ""
        return repo_files.read_as_noted(path).decode("utf-8", errors="replace")
    except OSError:
        return ""


def pyproject(root: Path, project_dir: Path) -> dict[str, Any]:
    """The parsed ``pyproject.toml`` of *project_dir*; {} when it is missing, unreadable or not valid TOML. Read its
    values with ``table``: a broken file may hold any type anywhere."""
    import tomllib

    text = read_small(root, project_dir / "pyproject.toml")
    try:
        return tomllib.loads(text) if text else {}
    except (ValueError, RecursionError):
        return {}


def table(data: Any, *keys: str) -> dict[str, Any]:
    """The table at *keys* in parsed TOML; {} when any step is missing or not a table."""
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def _tops(name: str) -> Iterator[str]:
    top = name.strip().split(".", 1)[0].replace("-", "_")
    if top.isidentifier():
        yield top
        yield top.lower()


def _setup_py(text: str) -> set[str]:
    try:
        tree = ast.parse(text) if text else None
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return set()
    if tree is None:
        return set()
    consts = _module_strings(tree)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called_name(node.func) == "setup":
            for kw in node.keywords:
                if kw.arg in ("name", "packages", "py_modules", "package_dir"):
                    names.update(_literal_strings(kw.value, consts))
    return names


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """``NAME = "shop"`` at module level: names bound to a string, as ``setup(name=NAME)`` uses them."""
    out: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            out.update((t.id, stmt.value.value) for t in stmt.targets if isinstance(t, ast.Name))
    return out


def _called_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _literal_strings(node: ast.expr, consts: dict[str, str]) -> list[str]:
    """A string, the string elements of a list or tuple, or the string keys of a dict; a name stands for its string."""
    items: list[ast.expr | None] = [node]
    if isinstance(node, (ast.List, ast.Tuple)):
        items = list(node.elts)
    elif isinstance(node, ast.Dict):
        items = list(node.keys)
    return [s for s in (_string(i, consts) for i in items) if s]


def _string(node: ast.expr | None, consts: dict[str, str]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return consts.get(node.id, "") if isinstance(node, ast.Name) else ""


def _setup_cfg(text: str) -> set[str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return set()
    names = {parser.get("metadata", "name", fallback="")}
    for key in ("packages", "py_modules"):
        names.update(parser.get("options", key, fallback="").split())
    package_dir = parser.get("options", "package_dir", fallback="")
    names.update(line.split("=", 1)[0] for line in package_dir.splitlines() if "=" in line)
    return {n for n in names if n and n != "find:"}


def _pyproject_names(data: dict[str, Any]) -> set[str]:
    setuptools, poetry = table(data, "tool", "setuptools"), table(data, "tool", "poetry")
    names = {_str(table(data, "project").get("name")), _str(poetry.get("name"))}
    names.update(_strs(setuptools.get("packages")) + _strs(setuptools.get("py-modules")))
    names.update(_strs(list(table(setuptools, "package-dir"))))
    names.update(_str(p.get("include")) for p in _list(poetry.get("packages")) if isinstance(p, dict))
    names.add(_str(table(data, "tool", "flit", "module").get("name")))
    wheel = table(data, "tool", "hatch", "build", "targets", "wheel")
    names.update(_strs(list(table(wheel, "sources").values())))  # {"src" = "shop"}: src/ installs as shop
    names.update(p.rstrip("/").rsplit("/", 1)[-1] for p in _strs(wheel.get("packages")))  # "src/shop" ships shop
    return {n for n in names if n}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _strs(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []
