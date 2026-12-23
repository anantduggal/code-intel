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
import functools
import re
import shlex
import stat
import tomllib
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from pipeline import repo_files

_MAX_BYTES = 256 * 1024
#: Between the values of a list in setup.cfg
_SEPARATORS = re.compile("[,\n]")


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


class ProjectFolders:
    """The folders that the repository's projects install their packages from."""

    #: Where a project's packaging and test settings stand; one of these files makes a folder a project
    _SETTINGS = ("pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")

    def __init__(self, repo_path: Path) -> None:
        self._repo = repo_path
        self._around: dict[str, str] = {}
        self._named = functools.cache(self._read_named)

    def around(self, path: str) -> str:
        """The nearest folder above ``path`` that is a project; the top of the repository is one."""
        folder = path.rpartition("/")[0]
        if folder not in self._around:
            found = not folder or any(repo_files.is_file(self._repo, self._repo / folder / name) for name in self._SETTINGS)
            self._around[folder] = folder if found else self.around(folder)
        return self._around[folder]

    def installs(self, folder: str, top: str) -> bool:
        """Whether a project takes the package or module ``top`` from ``folder``: its own folder, the ``src`` in it (the two
        layouts of the Python Packaging User Guide, found without settings), or one that its settings name."""
        project = self.around(f"{folder}/")
        if folder in (project, f"{project}/src".lstrip("/")):
            return True
        while True:
            inside = folder.removeprefix(project).strip("/")
            if not self._named(project).isdisjoint({f"{inside}/", f"{inside}/{top}"}):
                return True
            if not project:
                return False
            project = self.around(project)

    def sets_apart(self, folder: str, top: str) -> bool:
        """Whether that folder is there to be installed from: ``src``, or one that the settings name, but not a project's whole
        folder, where scripts and tests stand beside the packages."""
        return folder != self.around(f"{folder}/") and self.installs(folder, top)

    def _read_named(self, project: str) -> frozenset[str]:
        """What the project's settings say that Python imports from, relative to it: ``python/`` for each package in a
        folder, ``python/shop`` for one package. Each setting is one that its tool defines for this (decision 0161 has the
        pages). That any other setting names a folder says nothing: it may leave it out."""
        at = self._repo / project
        tools = table(pyproject(self._repo, at), "tool")
        cfg = _ini(read_small(self._repo, at / "setup.cfg"))
        setuptools, hatch, poetry = table(tools, "setuptools"), table(tools, "hatch", "build"), table(tools, "poetry")
        wheel = {**hatch, **table(hatch, "targets", "wheel")}
        cmake = table(tools, "scikit-build", "wheel").get("packages")
        folders = [
            *_strs(table(setuptools, "packages", "find").get("where")),
            *_strs(hatch.get("dev-mode-dirs")),
            *_strs(wheel.get("sources")),
            _str(table(tools, "pdm", "build").get("package-dir")),
            _str(table(tools, "uv", "build-backend").get("module-root")),
            _str(table(tools, "maturin").get("python-source")),
            _SEPARATORS.split(cfg.get("options.packages.find", "where", fallback="").strip())[0],
            *self._pytest_folders(at, tools, cfg),
        ]
        placed = [
            *table(setuptools, "package-dir").items(),
            *((name, folder) for folder, name in table(wheel, "sources").items()),
            *((path.rstrip("/").rpartition("/")[2], path) for path in _strs(wheel.get("packages")) + _strs(cmake)),
            *(cmake.items() if isinstance(cmake, dict) else ()),
            *(
                (package, f"{p['from']}/{package}")
                for p in _list(poetry.get("packages"))
                if isinstance(p, dict) and _str(p.get("from")) and "to" not in p
                for package in [_str(p.get("include")).partition("/")[0].removesuffix(".py")]
            ),
            *(line.partition("=")[::2] for line in _SEPARATORS.split(cfg.get("options", "package_dir", fallback=""))),
            *_setup_folders(read_small(self._repo, at / "setup.py")),
        ]
        found = {_placed("", folder) for folder in folders} | {_placed(_str(name), _str(folder)) for name, folder in placed}
        return frozenset(found - {""})

    def _pytest_folders(self, at: Path, tools: dict[str, Any], cfg: configparser.ConfigParser) -> list[str]:
        """What pytest's ``pythonpath`` holds, from the first file that has settings for pytest: it reads no other."""
        for name in ("pytest.toml", ".pytest.toml"):
            if repo_files.is_file(self._repo, at / name):
                return _strs(table(_toml(read_small(self._repo, at / name)), "pytest").get("pythonpath"))
        for name in ("pytest.ini", ".pytest.ini"):
            if repo_files.is_file(self._repo, at / name):
                return _words(_ini(read_small(self._repo, at / name)).get("pytest", "pythonpath", fallback=""))
        if "pytest" in tools:
            native = table(tools, "pytest")
            given = table(native, "ini_options").get("pythonpath", native.get("pythonpath"))
            return _strs(given) or _words(_str(given))
        tox = _ini(read_small(self._repo, at / "tox.ini"))
        parser, section = (tox, "pytest") if tox.has_section("pytest") else (cfg, "tool:pytest")
        return _words(parser.get(section, "pythonpath", fallback=""))


def _placed(name: str, folder: str) -> str:
    """What Python finds when the package ``name`` stands in ``folder``: ``python/`` when every package there does (no name),
    ``python/shop`` for ``shop.tax`` in ``python/shop/tax``; "" when the folder has another name than the package."""
    path, inner = PurePosixPath(folder.strip()).as_posix(), name.strip().replace(".", "/")
    if not folder.strip():
        return ""
    if not inner:
        return f"{path}/"
    holder = path.removesuffix(inner)
    return f"{holder}{inner.partition('/')[0]}" if holder != path and holder.endswith("/") else ""


def _words(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return []


def _setup_folders(text: str) -> list[tuple[str, str]]:
    """(package, folder) that ``setup(...)`` is given: its ``package_dir``, and the folder that ``find_packages`` looks in."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    consts = _module_strings(tree)
    calls = [call for call in ast.walk(tree) if isinstance(call, ast.Call) and _called_name(call.func) == "setup"]
    given = {kw.arg: kw.value for call in calls for kw in call.keywords}
    found, dirs = given.get("packages"), given.get("package_dir")
    out: list[tuple[str, str]] = []
    if isinstance(found, ast.Call) and _called_name(found.func) in ("find_packages", "find_namespace_packages"):
        where = [*found.args[:1], *(kw.value for kw in found.keywords if kw.arg == "where")]
        out += [("", _string(node, consts)) for node in where]
    if isinstance(dirs, ast.Dict):
        out += [
            (_string(key, consts), _string(value, consts))
            for key, value in zip(dirs.keys, dirs.values, strict=True)
            if _string(key, consts) or (isinstance(key, ast.Constant) and key.value == "")
        ]
    return out


def _ini(text: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        parser.clear()
    return parser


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
    return _toml(read_small(root, project_dir / "pyproject.toml"))


def _toml(text: str) -> dict[str, Any]:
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
    parser = _ini(text)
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
