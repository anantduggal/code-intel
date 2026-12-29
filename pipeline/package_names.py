"""Top-level import names a repository's own packaging metadata declares.

A repository's paths do not always say how its code is imported: ``package_dir={"shop": "src"}`` installs
``src/cart.py`` as ``shop.cart``. pipeline/module_roots.py must count such names as the repository's, or ``import
shop.cart; shop.cart.total()`` would look like a read through an outside module.

Read from setup.py (its ``setup(...)`` call, without running it; a name bound to a string at module level counts as
that string), setup.cfg and pyproject.toml in the root and in every directory above a Python file: the distribution
name, ``packages``, ``py_modules``, the keys of ``package_dir``, and Poetry, Flit and Hatch equivalents. Dependencies
are not read: they name other projects' modules. A file that is not a regular file, is over 256 KiB, or does not
parse, or a value of an unexpected type, adds no names: metadata never fails a build.
"""

from __future__ import annotations

import ast
import configparser
import fnmatch
import functools
import glob
import posixpath
import re
import shlex
import tomllib
from collections.abc import Callable, Iterable, Iterator
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from pipeline import repo_files
from pipeline.source import parse_python

#: Between the values of a list in setup.cfg
_SEPARATORS = re.compile("[,\n]")


def declared_import_names(repo_path: Path, py_paths: Iterable[str]) -> frozenset[str]:
    """Top-level names the packaging metadata of *repo_path* declares. *py_paths*: the repository-relative Python
    files."""
    names = _declared(repo_path, py_paths)
    repo_files.noted().python_names = names
    return names


def says_the_same(repo_path: Path, py_paths: Iterable[str], reads: repo_files.RepoReads) -> bool:
    """Whether the settings of the projects declare the same names, install from the same folders and name the same tests as when
    *reads* was noted. That is all that a graph takes from them, whatever else was edited."""
    folders = ProjectFolders(repo_path)
    same = all(folders.read_named(project) == found for project, found in reads.python_folders.items())
    return same and tests_say_the_same(repo_path, reads) and reads.python_names in (None, _declared(repo_path, py_paths))


@repo_files.python_settings
def _declared(repo_path: Path, py_paths: Iterable[str]) -> frozenset[str]:
    return names_declared(lambda path: repo_files.read_small(repo_path, repo_path / path), py_paths)


def names_declared(text: Callable[[str], str], py_paths: Iterable[str]) -> frozenset[str]:
    """The same for files that are not on the disk. *text*: that of a repository-relative path, "" when it is not there."""
    names: set[str] = set()
    for folder in _project_dirs(py_paths):
        names.update(_setup_py(text(f"{folder}setup.py")))
        names.update(_setup_cfg(text(f"{folder}setup.cfg")))
        names.update(_pyproject_names(toml(text(f"{folder}pyproject.toml"))))
    return frozenset(top for name in names for top in _tops(name))


def _project_dirs(paths: Iterable[str]) -> list[str]:
    """Every folder above one of the files, with the slash that ends it; "" is the top."""
    return sorted({"".join(f"{part}/" for part in p.split("/")[:i]) for p in paths for i in range(len(p.split("/")))})


def tests_say_the_same(repo_path: Path, reads: repo_files.RepoReads) -> bool:
    """Whether the settings for pytest name the same tests as when *reads* was noted. A file that comes or goes can change that with
    no edit of them: the first one, or the last, in a place of ``testpaths``."""
    folders = ProjectFolders(repo_path)
    return all(folders.read_tests(project) == found for project, found in reads.python_tests.items())


class ProjectFolders:
    """The folders that the repository's projects install their packages from."""

    #: Where a project's packaging and test settings stand; one of these files makes a folder a project
    _SETTINGS = ("pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")

    def __init__(self, repo_path: Path) -> None:
        self._repo = repo_path
        self._around: dict[str, str] = {}
        self._named = functools.cache(self._note_named)
        self._tests = functools.cache(self._note_tests)

    def around(self, path: str) -> str:
        """The nearest folder above ``path`` that is a project; the top of the repository is one."""
        folder = path.rpartition("/")[0]
        if folder not in self._around:
            self._around[folder] = folder if not folder or self._has_settings(folder) else self.around(folder)
        return self._around[folder]

    @repo_files.python_settings
    def _has_settings(self, folder: str) -> bool:
        return any(repo_files.is_file(self._repo, self._repo / folder / name) for name in self._SETTINGS)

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

    def _note_named(self, project: str) -> frozenset[str]:
        found = repo_files.noted().python_folders[project] = self.read_named(project)
        return found

    @repo_files.python_settings
    def read_named(self, project: str) -> frozenset[str]:
        """What the project's settings say that Python imports from, relative to it: ``python/`` for each package in a
        folder, ``python/shop`` for one package. Each setting is one that its tool defines for this (decision 0161 has the
        pages). That any other setting names a folder says nothing: it may leave it out."""
        at = self._repo / project
        tools = table(pyproject(self._repo, at), "tool")
        cfg = _ini(repo_files.read_small(self._repo, at / "setup.cfg"))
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
            *(self._pytest_setting(at, tools, cfg, "pythonpath") or ()),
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
            *_setup_folders(repo_files.read_small(self._repo, at / "setup.py")),
        ]
        found = {_placed("", folder) for folder in folders} | {_placed(_str(name), _str(folder)) for name, folder in placed}
        return frozenset(found - {""})

    def _pytest_setting(self, at: Path, tools: dict[str, Any], cfg: configparser.ConfigParser, name: str) -> list[str] | None:
        def read(file: str) -> str | None:
            path = at / file
            return repo_files.read_small(self._repo, path) if repo_files.is_file(self._repo, path) else None

        return _pytest_setting(read, tools, cfg, name)

    def tests_of(self, path: str) -> TestNames | None:
        """What pytest collects from a file by the project's own ``python_files``, inside its ``testpaths`` where it has any; None: it does
        not read the file. A pattern that names some files says of these that they are test code, as soon as pytest collects anything there.
        One that takes each file (``*.py``) says nothing of a file, and neither does a place in ``testpaths`` that is the file itself and
        not also a folder around it, which pytest reads whatever its name: there only what it collects is a test."""
        project = self.around(path)
        while not (told := self._tests(project)):
            if not project:
                return None
            project = self.around(project)
        inside = path.removeprefix(f"{project}/") if project else path
        places = _said(told, "testpaths")
        below = {parts for place in places for parts in _found_by(PurePosixPath(place).parts, PurePosixPath(inside).parts)}
        if places and not below:
            return None
        files = [pattern for pattern in _said(told, "python_files") if _matches(path, pattern)]
        if not files and below != {0}:
            return None
        whole = not all(_matches(_ANY_FILE, pattern) for pattern in files)
        return TestNames(_said(told, "python_functions") or ("test",), _said(told, "python_classes") or ("Test",), whole)

    def _note_tests(self, project: str) -> frozenset[str]:
        found = repo_files.noted().python_tests[project] = self.read_tests(project)
        return found

    @repo_files.python_settings
    def read_tests(self, project: str) -> frozenset[str]:
        """The project's settings for pytest that say what a test is, each with one of its words; empty when it has none for pytest."""
        at = self._repo / project
        tools, cfg = table(pyproject(self._repo, at), "tool"), _ini(repo_files.read_small(self._repo, at / "setup.cfg"))
        said = {name: self._pytest_setting(at, tools, cfg, name) for name in _TEST_SETTINGS}
        said["testpaths"] = _places(at, said["testpaths"])
        return frozenset(f"{name}={word}" for name, words in said.items() if words is not None for word in (words or ("",)))


def _places(project: Path, written: list[str] | None) -> list[str] | None:
    """What ``testpaths`` names, from the project's folder. Where nothing at all is there, pytest looks in the whole project, as
    without the setting."""
    places = [posixpath.normpath(each) for each in written or ()]
    outside = [each for each in places if each.startswith(("/", "../")) or each == ".."]
    there = (glob.iglob(each, root_dir=project, recursive=True) for each in places if each not in outside)
    return places if outside or any(True for _ in chain.from_iterable(there)) else written and []


def _found_by(pattern: tuple[str, ...], path: tuple[str, ...]) -> set[int]:
    """How many parts of ``path`` stand below what ``pattern`` finds, for each way in which it finds the file (0) or a folder around
    it: as Python's ``glob`` does, for which ``**`` is any folders, and no wildcard stands for a dot at the start of a name."""
    ends = {0}  # how many parts of the path the pattern has taken so far
    for part in pattern:
        if part == "**":
            dots = [n for n, name in enumerate(path) if name.startswith(".")]
            ends = {n for end in ends for n in range(end, min((dot for dot in dots if dot >= end), default=len(path)) + 1)}
        else:
            ends = {
                n + 1
                for n in ends
                if n < len(path) and fnmatch.fnmatch(path[n], part) and (part.startswith(".") or not path[n].startswith("."))
            }
    return {len(path) - n for n in ends}


_PYTEST_FILES = ("test_*.py", "*_test.py")


class TestNames(NamedTuple):
    """The names by which pytest knows a test in a file: ``python_functions`` and ``python_classes``."""

    __test__ = False  # pytest: no test itself
    functions: tuple[str, ...]
    classes: tuple[str, ...]
    whole_file: bool  # with one test in it, all of the file is test code
    files: tuple[str, ...] = _PYTEST_FILES

    def file(self, path: str) -> bool:
        """Whether discovery can select this file by its name."""
        return PurePosixPath(path).name != "conftest.py" and any(_matches(path, pattern) for pattern in self.files)

    def function(self, name: str) -> bool:
        return _is_named(name, self.functions)

    def class_(self, name: str, bases: Iterable[str]) -> bool:
        """A ``TestCase``, unittest's or one that a framework made of it, is a test whatever its name."""
        return _is_named(name, self.classes) or any(base.endswith("TestCase") for base in bases)


def _pytest_setting(
    read: Callable[[str], str | None],
    tools: dict[str, Any],
    cfg: configparser.ConfigParser,
    name: str,
) -> list[str] | None:
    """Read one option from the first pytest configuration at this location."""
    for file in ("pytest.toml", ".pytest.toml"):
        if (text := read(file)) is not None:
            return _strs(table(toml(text), "pytest").get(name)) or []
    for file in ("pytest.ini", ".pytest.ini"):
        if (text := read(file)) is not None:
            return _words(_ini(text).get("pytest", name, fallback=""))
    if "pytest" in tools:
        native = table(tools, "pytest")
        given = table(native, "ini_options").get(name, native.get(name))
        return _strs(given) or _words(_str(given)) or []
    tox = _ini(read("tox.ini") or "")
    parser, section = (tox, "pytest") if tox.has_section("pytest") else (cfg, "tool:pytest")
    return _words(parser.get(section, name, fallback="")) if parser.has_section(section) else None


def pytest_names(read: Callable[[str], str | None]) -> TestNames | None:
    """Names pytest collects, using the configuration files beside this source reader."""
    tools = table(toml(read("pyproject.toml") or ""), "tool")
    cfg = _ini(read("setup.cfg") or "")
    functions = _pytest_setting(read, tools, cfg, "python_functions")
    if functions is None:
        return None
    classes = _pytest_setting(read, tools, cfg, "python_classes")
    files = _pytest_setting(read, tools, cfg, "python_files")
    return TestNames(tuple(functions or ("test",)), tuple(classes or ("Test",)), False, tuple(files or _PYTEST_FILES))


_TEST_SETTINGS = ("python_files", "testpaths", "python_functions", "python_classes")
#: No project has such a file: a pattern that takes it takes each file
_ANY_FILE = "\0/\0.py"


def _said(told: frozenset[str], setting: str) -> tuple[str, ...]:
    return tuple(sorted(word for each in told for name, _, word in [each.partition("=")] if name == setting and word))


def _is_named(name: str, patterns: Iterable[str]) -> bool:
    """As pytest does: each is a beginning of the name, or a pattern for all of it."""
    return any(name.startswith(pattern) or fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _matches(path: str, pattern: str) -> bool:
    """As pytest does: a pattern with a folder in it against the end of the path, any other against the name."""
    return fnmatch.fnmatch(f"/{path}", f"*/{pattern}") if "/" in pattern else fnmatch.fnmatch(path.rsplit("/", 1)[-1], pattern)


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
        tree = parse_python(text)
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


def pyproject(root: Path, project_dir: Path) -> dict[str, Any]:
    """The parsed ``pyproject.toml`` of *project_dir*; {} when it is missing, unreadable or not valid TOML. Read its
    values with ``table``: a broken file may hold any type anywhere."""
    return toml(repo_files.read_small(root, project_dir / "pyproject.toml"))


def toml(text: str) -> dict[str, Any]:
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
        tree = parse_python(text) if text else None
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
