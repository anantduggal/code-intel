"""Which file of the repository a TypeScript or JavaScript import means.

The order is TypeScript's own (handbook, "Modules - Reference"): a relative path; ``paths`` and ``baseUrl`` of the
tsconfig that governs the file; ``imports`` of its package.json for ``#name``; then a package. Only packages of the
repository are followed: the importing package itself, a workspace member, or a ``file:`` / ``link:`` dependency.
A package's entry often names a compiled file that is not in the repository, and so does a relative path to the build; it stands for
the source it is built from, found through the package's tsconfig. Without one that says it, the answer is a guess (``Resolved.guess``).
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from pipeline import repo_files
from pipeline.languages.of_file import as_file_says, as_text_says, suffix
from pipeline.ts_framework_paths import frameworks_of, options_of, project_of
from pipeline.tsconfig import config_at, read_tsconfig, source_layout

# What an import without an extension may mean, in TypeScript's order; a bundler also tries the last four.
_SOURCE = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")
# An import names the compiled file; TypeScript looks for the source of that name first ("File extension substitution").
_COMPILED = {
    ".d.ts": (".ts", ".tsx", ".js", ".jsx"),
    ".d.mts": (".mts", ".mjs"),
    ".d.cts": (".cts", ".cjs"),
    ".js": (".ts", ".tsx", ".js", ".jsx"),
    ".jsx": (".tsx", ".jsx"),
    ".mjs": (".mts", ".mjs", ".ts", ".js"),
    ".cjs": (".cts", ".cjs", ".ts", ".js"),
}
_ENTRY_FIELDS = ("types", "typings", "main", "module")
GUESSED = 0.5  # the confidence of the link of an import that is a guess
# A package's name (npm's rules for package.json, "name"), or a module of Node by its full name.
_PACKAGE = re.compile(r"(?:node:|@[\w.-]+/)?[\w-][\w.-]*(?=/|$)", re.ASCII)
# Node's own modules that need no ``node:`` before the name (its documentation, "module.builtinModules"). They come before
# any file; a test compares them with the Node that is installed.
_NODE = frozenset(
    """
    assert assert/strict async_hooks buffer child_process cluster console constants crypto dgram diagnostics_channel dns
    dns/promises domain events fs fs/promises http http2 https inspector inspector/promises module net os path path/posix
    path/win32 perf_hooks process punycode querystring readline readline/promises repl stream stream/consumers stream/iter
    stream/promises stream/web string_decoder sys timers timers/promises tls trace_events tty url util util/types v8 vm wasi
    worker_threads zlib zlib/iter
    """.split()
)
_DEPENDENCIES = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


@dataclass(frozen=True)
class Resolved:
    path: str
    how: str  # "relative", "path_alias" or "cross_package"
    guess: bool = False  # it is the source of a compiled entry, and nothing in the package says so


class _Hit(NamedTuple):
    path: str
    guess: bool = False


def is_node_module(specifier: str) -> bool:
    """Whether the specifier means one of Node's own modules, wherever it stands."""
    return specifier.startswith("node:") or specifier in _NODE


class ModuleResolver:
    """Paths are relative to ``root``, in and out; ``files`` are the source files an import can lead to."""

    def __init__(
        self,
        root: Path,
        files: Iterable[str],
        *,
        repository: repo_files.RepositoryFiles | None = None,
        source: Callable[[str], bytes | None] | None = None,
    ) -> None:
        self.root = Path(os.path.abspath(root))  # links kept: one may lead out
        self.repository = repository or repo_files.RepositoryFiles(self.root)
        self._source = source
        self.files = frozenset(files)
        self._programs = frozenset(f for f in self.files if not suffix(f))  # bin/www, whose first line names node
        self.folders = {folder for f in self.files for folder in _parents(f)}
        self._near: dict[frozenset[str], frozenset[str]] = {}
        self._of_sources = {folder for f in self.files - self._programs for folder in _parents(f)}  # a build reads no program
        self._folders_in: dict[str, list[str]] = defaultdict(list)  # folder -> those that lie in it, for a package's many entries
        for folder in sorted(self.folders - {""}):
            self._folders_in[posixpath.dirname(folder)].append(folder)
        self._packages: dict[str, dict[str, Any] | None] = {}
        self._configs: dict[str, list[dict[str, Any]]] = {}
        self._governed: dict[str, list[dict[str, Any]]] = {}  # the same, with what a framework gives
        self._projects: dict[str, str | None] = {}  # folder -> the project of a framework that it is in
        self._generated: dict[str, dict[str, Any] | None] = {}  # folder of a project -> what its framework would write into a tsconfig
        self._members: dict[str, dict[str, list[str]]] = {}
        self._workspaces: dict[str, list[str] | None] = {}
        self._found: dict[tuple[str, str, str | None], Resolved | None] = {}
        self._outside: dict[tuple[str, str], bool] = {}  # (specifier, folder) -> whether it is a package
        self._layouts: dict[str, tuple[list[tuple[str, str]], list[str]]] = {}

    @cached_property
    def _in_order(self) -> list[str]:
        """The files sorted once: each package with a tsconfig asks for them."""
        return sorted(self.files)

    @repo_files.ts_import_lookup
    def resolve(self, specifier: str, importing: str, loaded_by: str | None = None) -> Resolved | None:
        """*loaded_by* is ``require`` for a call of it, ``import`` for ``import()``, None for an import statement."""
        folder = posixpath.dirname(importing)
        if self._programs and specifier.startswith(".") and (path := _join(folder, specifier)) in self._programs:
            if not _names_folder(specifier) and by_whole_name(self._as_written(importing)):
                return Resolved(path, "relative")
        if loaded_by is None and not specifier.startswith("."):
            loaded_by = self._statement_loads(importing)
        key = (specifier, folder, loaded_by)
        if key not in self._found:
            self._found[key] = self._resolve(specifier, folder, loaded_by)
        return self._found[key]

    @repo_files.ts_import_lookup
    def is_package(self, specifier: str, importing: str) -> bool:
        """Whether a specifier that leads to no file here means a package from outside, or a module of Node.
        A package of this repository of which the entry is not found does not. What an alias or a ``baseUrl`` of the tsconfig
        covers may be a file that another program writes, so there a package.json has to name the package."""
        key = (specifier, posixpath.dirname(importing))
        if key not in self._outside:
            self._outside[key] = self._is_package(*key)
        return self._outside[key]

    def _is_package(self, specifier: str, folder: str) -> bool:
        configs = self._governing(folder)
        aliases = (alias for options in configs if isinstance(paths := options.get("paths"), dict) for alias in paths)
        name = _PACKAGE.match(specifier)
        if name is None or self._home(name[0], folder) is not None:
            return False
        based = any(isinstance(options.get("baseUrl"), str) for options in configs)
        if is_node_module(specifier) or not (based or any(_matches(alias, specifier) for alias in aliases)):
            return True
        return self._depends_on(name[0], folder)

    def of_settings(self, question: str, text: str, importing: str) -> bool | list[str]:
        """The answer to one of four questions about a text that is no import. A file notes what it asked, and an update asks it again.
        ``folders``: which stand near the file *text*, or near the one that asks, as one digest."""
        if question == "commonjsDefault":
            options = next(iter(self._governing(posixpath.dirname(importing))), {})
            mode = self._statement_loads(importing)
            common = str(options.get("module", "commonjs")).lower() == "commonjs"
            interop = options.get("esModuleInterop")
            return (
                mode != "import"
                and (mode == "require" or common)
                and (text == "__esModule" or interop is False or (common and interop is None))
            )
        if question == "package":
            return self.is_dependency(text, importing)
        if question == "folders":
            return [hashlib.blake2b("/".join(sorted(self.folders_near(text or importing))).encode(), digest_size=6).hexdigest()]
        return self.places(text, importing) if question == "places" else self.sources_of(text)

    @repo_files.ts_import_lookup
    def is_dependency(self, specifier: str, importing: str) -> bool:
        """Whether a specifier means a module of Node, or a package from outside that a package.json around the file names."""
        name, folder = _PACKAGE.match(specifier), posixpath.dirname(importing)
        return is_node_module(specifier) or (name is not None and self._home(name[0], folder) is None and self._depends_on(name[0], folder))

    def _depends_on(self, name: str, folder: str) -> bool:
        named = (package.get(field) for _, package in self._around(folder) for field in _DEPENDENCIES)
        return any(isinstance(packages, dict) and name in packages for packages in named)

    @repo_files.ts_import_lookup
    def places(self, specifier: str, importing: str) -> list[str]:
        """The paths that the project's own names for its folders give a specifier, whether or not a file is there: ``paths`` and
        ``baseUrl`` of the tsconfig, ``imports`` of the package.json, a package of the repository."""
        folder = posixpath.dirname(importing)
        if specifier.startswith("#"):
            home, package = self._scope(folder)
            return [found for target in _export((package or {}).get("imports"), specifier) if (found := _join(home, target)) is not None]
        for options in self._governing(folder):
            if found := [path for target in self._targets(specifier, options) if (path := self._inside(target)) is not None]:
                return found
        name = _PACKAGE.match(specifier)
        home = self._home(name[0], folder) if name is not None else None
        if name is None or home is None:
            return []
        rest = specifier[name.end() :].lstrip("/")
        exports = (self._package(home) or {}).get("exports")
        return [found for target in (*_export(exports, f"./{rest}"), rest) if (found := _join(home, target)) is not None]

    def _resolve(self, specifier: str, folder: str, loaded_by: str | None) -> Resolved | None:
        if specifier.startswith("."):
            path = _join(folder, specifier)
            found, how = self._folder_entry(path) if _names_folder(specifier) else self.file(path), "relative"
            if found is None and path is not None and (hit := self._built(path)) is not None:
                return Resolved(hit.path, how, hit.guess)
        else:
            found, how = self._by_config(specifier, folder), "path_alias"
            if found is None:
                ways = [loaded_by] if loaded_by is not None else ["import", "require"]
                hit = _agreed([self._by_package(specifier, folder, way) for way in ways])
                return Resolved(hit.path, "cross_package", hit.guess) if hit is not None else None
        return Resolved(found, how) if found is not None else None

    def _as_written(self, path: str) -> str:
        if self._source is None:
            return as_file_says(self.root, path)
        return path if suffix(path) else as_text_says(path, self._source(path) or b"")

    def _statement_loads(self, importing: str) -> str | None:
        """How an import statement loads: as ``import``, or as the ``require`` it is compiled to; None when nothing says it
        (the tsconfig reference, ``module``: node16 and later follow the file's extension and the package's ``type``)."""
        ending = suffix(self._as_written(importing))
        if ending in (".mts", ".mjs", ".cts", ".cjs"):
            return "import" if ending.startswith(".m") else "require"
        folder = posixpath.dirname(importing)
        if (self._scope(folder)[1] or {}).get("type") == "module":
            return "import"
        options = next(iter(self._governing(folder)), {})
        resolves = _resolves_like(options)
        return "import" if resolves == "bundler" else "require" if resolves == "node" and ending in (".ts", ".tsx") else None

    # -- files -----------------------------------------------------------------------------------------------------

    def file(self, path: str | None) -> str | None:
        """The source file a path means: with its extension or without, a compiled file's source, or a folder's entry."""
        if path is None:
            return None
        return _source_at(path, self.files) or self._folder_entry(path)

    def _folder_entry(self, path: str | None) -> str | None:
        if path is None or path not in self.folders:
            return None
        package = self._package(path)
        for field in (*_ENTRY_FIELDS, "source") if package else ():
            entry = package.get(field) if package else None
            if isinstance(entry, str) and _join(path, entry) != path and (hit := self.file(_join(path, entry))) is not None:
                return hit
        return _index_of(path, self.files)

    # -- tsconfig --------------------------------------------------------------------------------------------------

    def _by_config(self, specifier: str, folder: str) -> str | None:
        configs = self._written(folder)
        found = [hit for c in configs if (hit := self._mapped(specifier, c)) is not None]
        if not found and (given := self._by_framework(folder)) is not None:
            return self._mapped(specifier, given)
        # the nearest config decides; of the projects it only refers to, all that know the name have to agree
        return found[0] if found and (len(set(found)) == 1 or self._mapped(specifier, configs[0]) is not None) else None

    def _governing(self, folder: str) -> list[dict[str, Any]]:
        """The options of the nearest tsconfig.json or jsconfig.json, then those of the projects it refers to, and at last those that the
        framework of the package gives it."""
        if folder not in self._governed:
            given = self._by_framework(folder)
            self._governed[folder] = [*self._written(folder), *([given] if given is not None else [])]
        return self._governed[folder]

    def _by_framework(self, folder: str) -> dict[str, Any] | None:
        """The options that a framework would write for the project that a folder is in."""
        if folder not in self._projects:
            home, package = next(self._around(folder), ("", None))
            self._projects[folder] = project = (
                project_of(self.repository, home, folder) if package is not None and frameworks_of(package) else None
            )
            if package is not None and project is not None and project not in self._generated:
                self._generated[project] = options_of(self.repository, home, project, package, self.files)
        project = self._projects[folder]
        return self._generated[project] if project is not None else None

    def _written(self, folder: str) -> list[dict[str, Any]]:
        """The options that a file says."""
        if folder not in self._configs:
            found: list[dict[str, Any]] = []
            here = self.root / folder
            nearest = next((here / n for n in ("tsconfig.json", "jsconfig.json") if self.repository.is_file(here / n)), None)
            if nearest is not None:
                config = read_tsconfig(self.root, nearest, repository=self.repository) or {}
                found = [_options(config)]
                for reference in config.get("references") or []:
                    path = nearest.parent / str(reference.get("path", "")) if isinstance(reference, dict) else nearest
                    config_path = config_at(path, repository=self.repository)
                    found.append(_options(read_tsconfig(self.root, config_path, repository=self.repository) or {}))
            elif folder:
                found = self._written(posixpath.dirname(folder))
            self._configs[folder] = found
        return self._configs[folder]

    def _mapped(self, specifier: str, options: dict[str, Any]) -> str | None:
        return next((hit for target in self._targets(specifier, options) if (hit := self.file(self._inside(target))) is not None), None)

    def _targets(self, specifier: str, options: dict[str, Any]) -> Iterator[Path]:
        base = options["baseUrl"] if isinstance(options.get("baseUrl"), str) else None
        paths = options["paths"] if isinstance(options.get("paths"), dict) else {}
        patterns = [p for p in paths if _matches(p, specifier)]
        if patterns:  # an exact name first, else the longest text before the star
            pattern = max(patterns, key=lambda p: (p == specifier, len(p.partition("*")[0])))
            before, _, after = pattern.partition("*")
            star = specifier[len(before) : len(specifier) - len(after)] if "*" in pattern else ""
            for target in paths[pattern] if isinstance(paths[pattern], list) else ():
                yield Path(base or options["pathsBase"]) / str(target).replace("*", star, 1)
        if base:
            yield Path(base) / specifier

    def _inside(self, path: Path) -> str | None:
        full = posixpath.normpath(str(path))
        root = str(self.root)
        return full[len(root) + 1 :] if full.startswith(root + "/") else "" if full == root else None

    # -- packages --------------------------------------------------------------------------------------------------

    def _package(self, folder: str) -> dict[str, Any] | None:
        if folder not in self._packages:
            try:
                data = json.loads(self.repository.read_text(self.root / folder / "package.json").removeprefix("\ufeff"))
            except (OSError, ValueError):
                data = None
            self._packages[folder] = data if isinstance(data, dict) else None
        return self._packages[folder]

    def _around(self, folder: str) -> Iterator[tuple[str, dict[str, Any]]]:
        """The packages a folder is in, nearest first. A package.json that only sets how files are read is none."""
        for parent in (folder, *_parents(folder)) if folder else ("",):
            package = self._package(parent)
            if package and ("name" in package or any(d in package for d in _DEPENDENCIES)):
                yield parent, package

    def _scope(self, folder: str) -> tuple[str, dict[str, Any] | None]:
        """The nearest package.json and its folder: it says how files are loaded, and what ``#names`` mean."""
        for parent in (folder, *_parents(folder)) if folder else ("",):
            if (package := self._package(parent)) is not None:
                return parent, package
        return "", None

    def _conditions(self, folder: str, loaded_by: str) -> list[frozenset[str]]:
        """The conditions of ``exports`` and ``imports`` that hold, as TypeScript sets them: ``node`` unless the project
        resolves like a bundler. Where nothing says how it does, each set that may hold; Node itself also has ``module-sync``."""
        options = next(iter(self._governing(folder)), {})
        custom = options.get("customConditions")
        own = [c for c in custom if isinstance(c, str)] if isinstance(custom, list) else []
        bundler = frozenset({loaded_by, "types", "default", *own})
        node = bundler | {"node"}
        return {"bundler": [bundler], "node": [node]}.get(_resolves_like(options) or "", [bundler, node, node | {"module-sync"}])

    def _by_package(self, specifier: str, folder: str, loaded_by: str) -> _Hit | None:
        return _agreed([self._under(conditions, specifier, folder) for conditions in self._conditions(folder, loaded_by)])

    def _under(self, conditions: frozenset[str], specifier: str, folder: str) -> _Hit | None:
        if specifier.startswith("#"):
            home, package = self._scope(folder)
            imports = (package or {}).get("imports")
            return self._target(home, _export(imports, specifier, conditions), _export(imports, specifier))
        parts = specifier.split("/")
        size = 2 if specifier.startswith("@") else 1
        name, rest = "/".join(parts[:size]), "/".join(parts[size:])
        home = self._home(name, folder)
        hit = self._entry(home, rest, conditions) if home is not None else None
        return _Hit(hit.path) if hit is not None and home is not None and below(folder + "/", home) else hit  # its own source

    def _home(self, name: str, folder: str) -> str | None:
        """The folder of the repository's package an import of ``name`` from ``folder`` reaches."""
        scope, own = self._scope(folder)
        if own is not None and own.get("name") == name and "exports" in own:
            return scope  # a package may import itself by name when it has "exports"
        packages = list(self._around(folder))
        for home, package in packages:
            wanted = next((d[name] for f in _DEPENDENCIES if isinstance(d := package.get(f), dict) and name in d), None)
            if not isinstance(wanted, str):
                continue
            protocol, _, where = wanted.partition(":")
            if protocol in ("file", "link", "portal") and where:
                return _join(home, where)
            member = self._member(name, home)
            version = (self._package(member) or {}).get("version") if member is not None else None
            return member if protocol == "workspace" or _allows(wanted, version) else None
        return self._member(name, packages[0][0], declared=False) if packages else None

    def _member(self, name: str, home: str, declared: bool = True) -> str | None:
        """The one package called ``name`` in the workspace around ``home``. One that ``home`` declares comes from there only
        if ``home`` belongs to the workspace; else it is installed from the registry."""
        around, inside = None, home
        for parent in (home, *_parents(home)) if home else ("",):
            patterns = self._workspace(parent)
            if patterns is None:
                continue
            if parent != inside and not _member_of(inside, parent, patterns):
                around = around if around is not None or declared else parent
                break
            around = inside = parent  # it may be a member of a larger one (Yarn, "nested workspaces")
        found = self._members_in(around).get(name, []) if around is not None else []
        return found[0] if len(found) == 1 else None

    def _members_in(self, workspace: str) -> dict[str, list[str]]:
        """The folders by package name of a workspace, with those of the workspaces that are its members."""
        if workspace not in self._members:
            members: dict[str, list[str]] = {}
            self._members[workspace] = members
            patterns = self._workspace(workspace) or []
            for folder in sorted({workspace, *(f for f in self.folders if _member_of(f, workspace, patterns))}):
                package = self._package(folder)
                if package and isinstance(package.get("name"), str):
                    members.setdefault(package["name"], []).append(folder)
                if folder != workspace and self._workspace(folder) is not None:
                    for name, folders in self._members_in(folder).items():
                        members[name] = sorted({*members.get(name, []), *folders})
        return self._members[workspace]

    def _workspace(self, folder: str) -> list[str] | None:
        """The folder patterns of a workspace declared here: pnpm-workspace.yaml, or ``workspaces`` in package.json."""
        if folder not in self._workspaces:
            declared: Any = None
            try:
                declared = (yaml.safe_load(self.repository.read_text(self.root / folder / "pnpm-workspace.yaml")) or {}).get("packages")
            except (OSError, yaml.YAMLError, AttributeError):
                declared = (self._package(folder) or {}).get("workspaces")
            if isinstance(declared, dict):
                declared = declared.get("packages")
            self._workspaces[folder] = [p for p in declared if isinstance(p, str)] if isinstance(declared, list) else None
        return self._workspaces[folder]

    def _entry(self, home: str, rest: str, conditions: frozenset[str]) -> _Hit | None:
        package = self._package(home) or {}
        exports = package.get("exports")
        if exports is not None:
            name = "./" + rest if rest else "."
            targets, every = _export(exports, name, conditions), _export(exports, name)
        else:
            targets = every = [rest] if rest else [package[f] for f in _ENTRY_FIELDS if isinstance(package.get(f), str)]
        found = self._target(home, targets, every, package.get("source") if not rest else None)
        if found is None and not rest and exports is None:
            hit = self.file(home) if home else None
            return _Hit(hit) if hit is not None else None
        return found

    def publishable(self) -> list[tuple[str, str]]:
        """The packages of the repository that others can install: folder and name of each one that is not ``private``."""
        found = []
        for home in sorted({"", *self.folders}):
            package = self._package(home) or {}
            if isinstance(package.get("name"), str) and package.get("private") is not True:
                found.append((home, package["name"]))
        return found

    def public_entries(self, home: str, named: list[tuple[str | None, str]]) -> list[str]:
        """The source files behind the entries of a package, under every condition. ``named``: the sources that its build settings
        name, each with the key that it stands under."""
        package = self._package(home) or {}
        exports = package.get("exports")
        if exports is None:
            ways = [[package[f] for f in _ENTRY_FIELDS if isinstance(package.get(f), str)]]
            if not ways[0]:  # Node's own default
                default = self.file(_join(home, "index"))
                return [default] if default is not None else []
        elif isinstance(exports, dict) and any(isinstance(k, str) and k.startswith(".") for k in exports):
            ways = [_export(exports, key) for key in exports if "*" not in key]
            ways += [_export(exports, name) for key in exports if "*" in key for name in self._names_like(home, key)]
        else:
            ways = [_export(exports, ".")]
        found: dict[str, None] = {}
        for nth, targets in enumerate(ways):
            targets = [t for t in targets if t.endswith((*_COMPILED, *_SOURCE)) or not posixpath.splitext(t)[1]]
            for target in targets:
                hit = self.file(_join(home, target)) or self._named_source(target, named)
                if hit is None and (guess := self._target(home, [target], targets, package.get("source") if nth == 0 else None)):
                    hit = guess.path
                if hit is not None:
                    found[hit] = None
        return list(found)

    def _named_source(self, target: str, named: list[tuple[str | None, str]]) -> str | None:
        """The one source that the build settings name for a compiled file: under its name (``index: "src/index.ts"``), or by a path
        that ends like it."""
        parts = _without_extension(posixpath.normpath(target)).split("/")
        for start in range(1, len(parts)):  # the first folder is the output's own
            name = "/".join(parts[start:])
            for hits in (
                {file for key, file in named if key == name},
                {file for _, file in named if f"/{_without_extension(file)}".endswith(f"/{name}")},
            ):
                if len(hits) == 1:
                    return hits.pop()
        return None

    def _names_like(self, home: str, key: str) -> list[str]:
        """The names that a pattern (``./features/*``) can stand for: one for each end of the path of each source of the package."""
        ends: dict[str, None] = {}
        for file in sorted(self.files):
            if below(file, home) and self.package_around(file) == home:
                parts = _without_extension(file[len(home) + 1 :] if home else file).split("/")
                ends.update((key.replace("*", "/".join(parts[start:])), None) for start in range(len(parts)))
        return list(ends)

    def config_files(self, home: str) -> list[str]:
        """The settings of a package's tools beside its package.json: ``*.config.ts`` and the like."""
        return sorted(f for f in self.files if posixpath.dirname(f) == home and ".config." in posixpath.basename(f))

    def sources_in_scripts(self, home: str) -> list[str]:
        """The source files that the commands of a package.json name: ``tsup src/index.ts``."""
        scripts = (self._package(home) or {}).get("scripts")
        words = [word for text in scripts.values() if isinstance(text, str) for word in text.split()] if isinstance(scripts, dict) else []
        return [source for word in words if (source := self.source_named(home, word.strip("'\""))) is not None]

    def source_named(self, home: str, written: str) -> str | None:
        """The source file of a package that a text names by its path with its ending, or by all of its name where it has none."""
        path = _join(home, written) if written.endswith(_SOURCE) or not posixpath.splitext(written)[1] else None
        return path if path in self.files else None

    def _target(self, home: str, targets: list[str], every: list[str], source: Any = None) -> _Hit | None:
        """The first file an entry names that is here, else the source of the compiled ones. *every* also has the files for
        the other ways of loading; *source* is what the package itself calls its source."""
        for target in (*targets, *([source] if isinstance(source, str) and targets else [])):
            if (hit := self.file(_join(home, target))) is not None:
                return _Hit(hit)
        built, others = (
            sorted({_without_extension(_join("", t)) for t in names if not posixpath.normpath(t).startswith("..")})
            for names in (targets, every)
        )
        return self._source_of(home, built, others) if built else None

    def _source_of(self, home: str, built: list[str], others: list[str]) -> _Hit | None:
        outputs, sources = self._layout(home)
        hits = {
            hit
            for folder, source in outputs
            for path in built
            if path.startswith(folder + "/") and (hit := self.file(_join(source, path[len(folder) + 1 :]))) is not None
        }
        if len(hits) == 1:
            return _Hit(hits.pop())
        # Bundlers name their output folder in a program of their own: here it is a first folder without any source, and
        # folders that differ between the ways of loading are formats (esm, cjs).
        below_output = [
            [p.split("/")[1:] for p in names if "/" in p and _join(home, p.split("/")[0]) not in self._of_sources]
            for names in (built, others)
        ]
        inner = below_output[0]
        shared: list[str] = []
        for column in zip(*(reversed(p) for p in below_output[1]), strict=False):
            if len(set(column)) > 1:
                break
            shared.insert(0, column[0])
        below = [p for p in dict.fromkeys(["/".join(p) for p in inner] + ["/".join(shared)]) if p]
        if (hit := self._only(sources, below)) is not None:
            return _Hit(hit)
        guess = self._only(self._folders_in.get(home, []), below)
        return _Hit(guess, guess=True) if guess is not None else None

    def _only(self, folders: list[str], paths: list[str]) -> str | None:
        for path in paths:
            hits = {hit for folder in folders if (hit := self.file(_join(folder, path))) is not None}
            if hits:
                return hits.pop() if len(hits) == 1 else None
        return None

    def _built(self, path: str) -> _Hit | None:
        """The source of a compiled file that a path means, as a test that runs against the build imports it (``../dist/index.js``),
        or of the entry of the package in that folder (``..``). Only for a folder that the package's tsconfig writes to, or
        that its entries lie in: another file that is not here may be anything."""
        package = self._package(path)
        entries = [package[f] for f in _ENTRY_FIELDS if isinstance(package.get(f), str)] if package else []
        if entries:
            return self._target(path, entries, entries, package.get("source") if package else None)
        home, package = next(self._around(posixpath.dirname(path)), ("", {}))
        inside = _without_extension(path[len(home) + 1 :] if home else path)
        output = {folder for folder, _ in self._layout(home)[0]}
        named = [*(package.get(f) for f in _ENTRY_FIELDS), *_export(package.get("exports"), ".")]
        output |= {
            first for n in named if isinstance(n, str) and "/" in (p := posixpath.normpath(n)) and (first := p.split("/")[0]) != ".."
        }
        if not any(below(inside + "/", folder) for folder in output):
            return None
        return next((hit for name in (inside, f"{inside}/index") if (hit := self._source_of(home, [name], [name])) is not None), None)

    def output_folders(self, home: str) -> list[str]:
        """The folders that the tsconfig files in *home* write to, relative to it."""
        return list(dict.fromkeys(folder for folder, _ in self._layout(home)[0]))

    def source_of(self, home: str, compiled: str) -> str | None:
        """The source of a compiled file that something else than an import names (a handler in ``serverless.yml``): *compiled* is
        relative to *home*, where the tsconfig files that wrote it are looked for."""
        hit = self._source_of(home, [compiled], [compiled])
        return hit.path if hit is not None else None

    def _layout(self, home: str) -> tuple[list[tuple[str, str]], list[str]]:
        """What the tsconfig files of a package say: (output folder, source folder) pairs, and the source folders."""
        if home not in self._layouts:
            outputs, sources = [], set()
            for mount in ("", "frontend/"):  # a build may read this repository beside another one
                repo_files.look_for_module(mount + (f"{home}/tsconfig" if home else "tsconfig"))
            for path in sorted(self.repository.glob(self.root / home, "tsconfig.*json")):
                pairs, common = source_layout(self.root, path.relative_to(self.root).as_posix(), self._in_order, repository=self.repository)
                sources |= {inside for inside in [self._inside(common) if common is not None else None] if inside is not None}
                for out, source in pairs:
                    folder, inside = self._inside(out), self._inside(source)
                    if folder and inside is not None and folder != home and folder.startswith(home + "/" if home else ""):
                        outputs.append((folder[len(home) + 1 if home else 0 :], inside))
            self._layouts[home] = outputs, sorted(sources)
        return self._layouts[home]

    @repo_files.ts_import_lookup
    def sources_of(self, path: str) -> list[str]:
        """The path among the sources of one into a folder that a tsconfig writes to: src/shop/*.js for dist/shop/*.js. It may be a glob."""
        home = next(self._around(posixpath.dirname(path)), ("", {}))[0]
        inside = path[len(home) + 1 :] if home else path
        return [posixpath.join(source, inside[len(out) + 1 :]) for out, source in self._layout(home)[0] if inside.startswith(f"{out}/")]

    @repo_files.ts_import_lookup
    def folders_near(self, file: str) -> frozenset[str]:
        """The names of the folders beside a file, in its package and in the root."""
        around = frozenset({"", posixpath.dirname(file), self.package_around(file)})
        if around not in self._near:
            self._near[around] = frozenset(posixpath.basename(folder) for base in around for folder in self._folders_in.get(base, ()))
        return self._near[around]

    @repo_files.ts_import_lookup
    def package_around(self, path: str) -> str:
        """The folder of the package that a file belongs to, "" for the root or when it belongs to none."""
        return next((home for home, _ in self._around(posixpath.dirname(path))), "")


def _agreed(answers: list[_Hit | None]) -> _Hit | None:
    """The one file that every way of loading leads to: a guess when it is one for any of them."""
    hits = [hit for hit in answers if hit is not None]
    if len(hits) < len(answers) or len({hit.path for hit in hits}) != 1:
        return None
    return _Hit(hits[0].path, any(hit.guess for hit in hits))


def by_whole_name(importing: str) -> bool:
    """Whether a relative import finds a program ``bin/shop``, and before ``bin/shop.js``: so does Node (nodejs.org/api/modules.html,
    LOAD_AS_FILE). TypeScript only adds endings (the reference for modules, "Extensionless relative paths"), and so never finds one.
    *importing* has the ending of its language."""
    return suffix(importing) in (".js", ".jsx", ".mjs", ".cjs")


def relative_import(specifier: str, importing: str, files: Collection[str]) -> str | None:
    """The file of *files* that a relative import means, as far as the paths alone say it. *importing* has the ending of its language."""
    path = _join(posixpath.dirname(importing), specifier)
    if path is None:
        return None
    if not suffix(path) and path in files and not _names_folder(specifier) and by_whole_name(importing):
        return path
    return (None if _names_folder(specifier) else _source_at(path, files)) or _index_of(path, files)


def _names_folder(specifier: str) -> bool:
    """``./cart/`` and ``..`` mean the folder, also when a file ``cart.ts`` stands beside it."""
    return specifier.endswith("/") or specifier.rsplit("/", 1)[-1] in (".", "..")


def _source_at(path: str, files: Collection[str]) -> str | None:
    """The source file a path means: a compiled file's source, the file itself, or the one with an extension added. A program without an
    ending is none of them, see ``by_whole_name``."""
    for compiled, sources in _COMPILED.items():
        if path.endswith(compiled):
            stem = path[: -len(compiled)]
            if (hit := next((stem + s for s in sources if stem + s in files), None)) is not None:
                return hit
    if path in files and suffix(path):
        return path
    return next((path + s for s in _SOURCE if path + s in files), None)


def _index_of(folder: str, files: Collection[str]) -> str | None:
    start = f"{folder}/index" if folder else "index"
    return next((start + s for s in _SOURCE if start + s in files), None)


def below(path: str, folder: str) -> bool:
    return not folder or path.startswith(folder + "/")


def _resolves_like(options: dict[str, Any]) -> str | None:
    """``bundler`` or ``node``, by ``moduleResolution`` or else ``module``; None when they do not say, or name an older way."""
    kind = str(options.get("moduleResolution") or options.get("module") or "").lower()
    if kind.startswith(("bundler", "es", "preserve")):
        return "bundler"
    return "node" if re.match(r"node(1[6-9]|[2-9]\d|next)$", kind) else None


def _options(config: dict[str, Any]) -> dict[str, Any]:
    options = config.get("compilerOptions")
    return options if isinstance(options, dict) else {}


def _join(folder: str, path: str) -> str | None:
    """A path below the root, or None for one that leaves it."""
    joined = posixpath.normpath(posixpath.join(folder, path))
    return "" if joined == "." else None if joined.startswith("..") else joined


def _parents(path: str) -> Iterator[str]:
    while path:
        path = posixpath.dirname(path)
        yield path


def _without_extension(path: str | None) -> str:
    return next((path[: -len(c)] for c in _COMPILED if path.endswith(c)), path) if path else ""


def _matches(pattern: str, specifier: str) -> bool:
    before, star, after = pattern.partition("*")
    if not star:
        return pattern == specifier
    return len(specifier) >= len(before) + len(after) and specifier.startswith(before) and specifier.endswith(after)


def _member_of(folder: str, workspace: str, patterns: list[str]) -> bool:
    inside = folder[len(workspace) + 1 :] if workspace and folder.startswith(workspace + "/") else folder if not workspace else ""
    if not inside:
        return False
    chosen = False
    for pattern in patterns:  # a later ``!pattern`` takes folders out again
        glob = posixpath.normpath(pattern.removeprefix("!"))
        if _is_folder(glob, inside):
            chosen = not pattern.startswith("!")
    return chosen


def _is_folder(glob: str, folder: str) -> bool:
    parts = "".join(
        "(?:.*/)?" if p == "**/" else ".*" if p == "**" else "[^/]*" if p == "*" else re.escape(p)
        for p in re.split(r"(\*\*/|\*\*|\*)", glob)
    )
    return re.fullmatch(parts, folder) is not None


def _export(exports: Any, name: str, conditions: frozenset[str] | None = None) -> list[str]:
    """The files ``exports`` or ``imports`` of a package.json gives a name under some conditions, or under any."""
    if isinstance(exports, (str, list)) or (isinstance(exports, dict) and not any(k.startswith((".", "#")) for k in exports)):
        exports = {".": exports}
    if not isinstance(exports, dict):
        return []
    keys = [k for k in exports if _matches(k, name)]
    if not keys:
        return []
    key = max(keys, key=lambda k: (k == name, len(k.partition("*")[0])))
    before, _, after = key.partition("*")
    star = name[len(before) : len(name) - len(after)] if "*" in key else ""
    return [t.replace("*", star) for t in _leaves(exports[key], conditions)]


def _leaves(value: Any, conditions: frozenset[str] | None) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = [v for k, v in value.items() if conditions is None or k in conditions]
    return [leaf for v in value for leaf in _leaves(v, conditions)] if isinstance(value, list) else []


def _allows(wanted: str, version: Any) -> bool:
    """Whether a version range can mean this version. Only a plain ``1.2.3``, ``^1.2.3`` or ``~1.2.3`` rules one out."""
    asked = re.fullmatch(r"([\^~]?)(\d+)\.(\d+)\.(\d+)", wanted)
    has = re.match(r"(\d+)\.(\d+)\.(\d+)", version) if isinstance(version, str) else None
    if asked is None:
        return ":" not in wanted
    if has is None:
        return False
    low, found = tuple(map(int, asked.groups()[1:])), tuple(map(int, has.groups()))
    fixed = 3 if not asked[1] else 2 if asked[1] == "~" else next((i + 1 for i, n in enumerate(low) if n), 3)
    return found[:fixed] == low[:fixed] and found >= low
