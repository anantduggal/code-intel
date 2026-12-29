"""``tests_for``: which tests exercise this code? Test-impact selection for a symbol, a file or a diff.

Signals, strongest first:

1. **Graph reach.** Tests that reach the target backwards through dependent edges (CALLS, EXTENDS, IMPLEMENTS,
   IMPORTS, USES_TYPE), 6 hops deep by default, plus two hops the graph has no edge for: a method to its class
   (INSTANCE: whoever holds an object of it may run it; such hits are marked "may") and a class to the code that
   names it (MENTION). Score: path confidence, decayed by 0.85 per hop past the first.
2. **Fixtures.** A pytest fixture (``@pytest.fixture``) that reaches the target selects the tests that take it as a
   parameter, in the fixture's own file or under its conftest's folder. A call on a fixture's object
   (``runner.invoke``) reaches the method it names. The graph cannot see injection by parameter name, so this step
   adds it. Score: the fixture's score x 0.9.
3. **Names.** Tests named after the target (``test_parse_args`` for ``parse_args``), for tests no path reached.
   A low score, and labelled, because a name match is a guess.

The graph is read through a :class:`~code_intel.advanced.graphview.GraphView`: the stored graph, or the in-memory
graph ``code-intel review`` builds for each side of a change.

A test is a test function or method (``test*`` / ``Test*``) in test code; in TS/JS the test file itself (``it`` /
``test`` callbacks have no names in the graph). Commands are built per runner: pytest node ids, ``go test -run``,
and in TS/JS the project's own ``test`` script with the files (:mod:`code_intel.advanced.js_runner`).
"""

from __future__ import annotations

import functools
import json
import os
import platform
import posixpath
import re
import subprocess
import time
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cache, cached_property
from itertools import groupby
from pathlib import Path
from typing import Any

from code_intel.advanced import js_runner
from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.graphview import GraphView, as_view
from code_intel.advanced.resolve import (
    NodeInfo,
    Resolution,
    not_found_text,
    resolution_note,
    resolve,
)
from code_intel.advanced.trace import EdgeInfo
from code_intel.constants import DEFINITION_KINDS, SCOPE_KINDS
from code_intel.db import GraphStore
from code_intel.mcp.formatting import notes_of, shell_word
from code_intel.mcp.tools.impact import DEPENDENT_EDGE_WEIGHTS
from pipeline.languages import go_build, rust_cfg
from pipeline.languages.grammars import syntax_tree
from pipeline.languages.of_file import suffix
from pipeline.languages.rust import _gates as _rust_cfg_attributes
from pipeline.py_imports import bound_by
from pipeline.test_paths import is_python_test
from pipeline.ts_import_resolver import files_behind
from search.text_repr import resolve_source_path

#: Reads a repository file's text by its graph path (None, or "", when it is absent).
ReadText = Callable[[str], "str | None"]
ListFiles = Callable[[], "list[str]"]
#: (file, the module as it writes it) -> the file of the project that an import of TypeScript or JavaScript leads to, None for a package.
Leads = Callable[[str, str], "str | None"]

DEFAULT_MAX_DEPTH = 6
# The first tests to run: the closest ones by hop distance. On click, the first 10 listed are right for 0.39 of
# functions' tests (rich 0.40) while the whole selection finds 0.87 (0.82): run these first, the rest for safety.
CLOSEST_N = 25
_HOP_DECAY = 0.85
_FIXTURE_FACTOR = 0.9
_NAME_SCORE = 0.35
_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_TEST_FILE_RE = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.py|conftest\.py|[^/]+_test\.go|[^/]+\.(test|spec)\.[cm]?[jt]sx?)$")
_PARAM_NAME = re.compile(r"[A-Za-z_]\w*")
_MENTION_WORD = re.compile(r"\w+")
_MIN_MENTION_LENGTH = 3


@dataclass
class SelectedTest:
    """One test the selection picked, and the path that picked it."""

    node: NodeInfo
    score: float
    reason: str  # "is the test" / "calls" / "fixture" / "fixture call" / "name"
    depth: int | None = None
    via: str = ""  # the target / fixture it reaches, for the explanation
    may: bool = False  # the path holds an object of a class whose method reaches the target (an INSTANCE hop)
    named: bool = False  # the test file is named after the target's module or class (a tie-breaker in the ranking)
    target: str = ""  # the id of the target it reaches, of several the one its path starts from
    rust_root: str = ""
    rust_gates: tuple[str, ...] = ()

    @property
    def node_id(self) -> str:
        """The runner's id: ``path::Class::test`` for pytest, the file for a whole-file hit."""
        return runner_id(self.node)

    def as_dict(self) -> dict[str, Any]:
        """The hit as JSON: the test node's fields, its runner id (``run_id``) and how it was reached."""
        return {
            **self.node.as_dict(),
            "run_id": self.node_id,
            "score": round(self.score, 3),
            "reason": self.reason,
            "depth": self.depth,
            "via": self.via,
            "may": self.may,
            "target": self.target,
        }

    def rank(self) -> tuple[int, int, int, float]:
        """Sort key: a path without an INSTANCE hop first; then fewer hops; then a test file named after the target's module
        or class; then confidence."""
        return (int(self.may), self.depth if self.depth is not None else 99, int(not self.named), -self.score)


@dataclass
class SelectionResult:
    """The tests for a query: the targets it resolved to, the hits ranked, and the commands that run them."""

    query: str
    targets: list[NodeInfo] = field(default_factory=list)
    resolution: Resolution | None = None
    diff_ref: str | None = None
    hits: list[SelectedTest] = field(default_factory=list)
    commands: dict[str, str] = field(default_factory=dict)  # every selected test: each command, and what its reader has to know
    closest_commands: dict[str, str] = field(default_factory=dict)  # the first ``closest`` hits
    closest: int = 0
    unmapped_files: list[str] = field(default_factory=list)
    error: str = ""
    elapsed_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        """The selection as JSON (the CLI's ``--json``)."""
        return {
            "query": self.query,
            "diff_ref": self.diff_ref,
            "targets": [t.as_dict() for t in self.targets],
            "tests": [h.as_dict() for h in self.hits],
            "commands": [*self.commands],
            "closest_commands": [*self.closest_commands],
            "notes": {command: note for command, note in (self.closest_commands | self.commands).items() if note},
            "unmapped_files": self.unmapped_files,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


# ---------------------------------------------------------------------------
# What counts as a test
# ---------------------------------------------------------------------------


def runnable_test_file(path: str, source: Source) -> bool:
    """A test folder alone also picks up JS and TS data files."""
    return is_test_file(path) and not source.is_test_data(path)


def is_test_file(path: str) -> bool:
    """Whether a path is test code by its name: a test file name, or a file under a ``tests`` / ``test`` folder."""
    parts = path.split("/")
    return bool(_TEST_FILE_RE.search(path)) or any(p in ("tests", "test", "__tests__") for p in parts[:-1])


# The attributes that make a Rust function a test libtest runs (the Rust plug-in's list, without #[bench]: benches
# run under `cargo bench`, not `cargo test`).
_RUST_TEST_ATTR = re.compile(r"^(?:[\w:]+::)?(?:test|rstest|test_case|quickcheck)\b")
# `go test` runs TestXxx(t *testing.T): "Test", then nothing or a character that is not a lower-case letter.
_GO_TEST = re.compile(r"^Test(?![a-z])")


def rust_tests(graph: GraphView | GraphStore, ids: list[str] | None = None) -> set[str]:
    """Ids of Rust functions with a test attribute (``#[test]``, ``#[tokio::test]``, ``#[rstest]``, ...)."""
    wanted = set(ids) if ids is not None else None
    return {nid for nid, attrs in as_view(graph).rust_attrs().items() if (wanted is None or nid in wanted) and is_rust_test(attrs)}


def is_rust_test(attrs: Any) -> bool:
    """Whether one of a Rust function's attributes (a list, or its JSON text) makes it a test."""
    return any(_RUST_TEST_ATTR.match(a.strip().lstrip("#[").strip()) for a in _attr_list(attrs))


def _attr_list(attrs: Any) -> list[str]:
    if isinstance(attrs, list):
        return [str(a) for a in attrs]
    if isinstance(attrs, str):
        try:
            value = json.loads(attrs)
            return [str(a) for a in value] if isinstance(value, list) else [attrs]
        except ValueError:
            return [attrs]
    return []


_DECORATOR = re.compile(r"@?\s*([\w.]+)")
# https://docs.pytest.org/en/stable/reference/reference.html#pytest-fixture, and the older name of the same thing
_PYTEST_FIXTURES = frozenset({"pytest.fixture", "pytest.yield_fixture"})


def is_fixture(decorators: Any, file_metadata: Callable[[], Any]) -> bool:
    """Whether one of a Python function's decorators surely is pytest's own ``fixture``, under whatever name an import at the top
    level of the file gives it: pytest never collects such a function as a test, however it is called. An import in a function
    binds nothing for the file, and one under a condition may not run. Any other decorator may leave the function a test, and a
    test left out is one that is not run. Who uses a fixture is asked more widely, too (``_may_be_fixture``)."""
    names = [m[1] for d in _attr_list(decorators) if (m := _DECORATOR.match(d))]
    if not names:
        return False
    held = file_metadata() or {}
    origins: defaultdict[str, set[str]] = defaultdict(set)
    always: set[str] = set()  # the names that an import binds under no condition
    for rec in (json.loads(held) if isinstance(held, str) else held).get("py_imports") or ():
        for name, origin in ({} if rec.get("is_star") or rec.get("deferred") else bound_by(rec)).items():
            origins[name].add(origin)
            if not rec.get("branch"):
                always.add(name)
    for name in names:
        first, dot, rest = name.partition(".")
        meant = {f"{origin}{dot}{rest}" for origin in origins.get(first, ())}
        if first in always and meant <= _PYTEST_FIXTURES:
            return True
    return False


def _may_be_fixture(info: NodeInfo, decorators: Any) -> bool:
    """Any decorator with the word in it: ``@trio_fixture``, ``@module_fixture`` after ``module_fixture = pytest.fixture(...)``."""
    return info.kind in ("Function", "Method") and "fixture" in str(decorators or "")


def _fixtures(decorators: dict[str, Any], record: Callable[[str], Any]) -> set[str]:
    """Those of the nodes, given with their *decorators*, that are fixtures. *record*: the metadata of a file, by its path."""
    return {nid for nid, decos in decorators.items() if is_fixture(decos, functools.partial(record, nid.split(":", 1)[0]))}


def file_id(path: str) -> str:
    return f"{path}:{os.path.basename(path)}:File"


def is_test_case(node: NodeInfo, rust: set[str] | None = None, fixtures: Collection[str] = ()) -> bool:
    """A test the language's runner can select by name, or a JS/TS test file.

    - Python: a ``test*`` function or method in test code (pytest's default collection) that is none of ``fixtures``.
    - Go: ``TestXxx`` in a ``_test.go`` file.
    - Rust: a function with a test attribute (``rust``: the ids from :func:`rust_tests`); without that set, a
      ``test*`` function in test code.
    - JS/TS: the test file itself, since ``it`` / ``test`` callbacks have no names in the graph.
    """
    path = node.file_path
    if node.kind == "File":
        return path.endswith(_JS_EXTS) and is_test_file(path)
    if node.kind not in ("Function", "Method"):
        return False
    if path.endswith(".go"):
        return path.endswith("_test.go") and bool(_GO_TEST.match(node.name))
    if path.endswith(".rs"):
        return node.id in rust if rust is not None else node.is_test and node.name.startswith("test")
    if path.endswith(_JS_EXTS):
        return False
    if not (node.is_test or is_test_file(path)):
        return False
    return node.name.startswith(("test", "Test")) and node.id not in fixtures


def runner_id(node: NodeInfo) -> str:
    """The id a runner selects the test by: a pytest node id, a Go or Rust test name with its file, a JS/TS file."""
    if node.kind == "File":
        return node.file_path
    if node.file_path.endswith(".py"):
        return node.file_path + "::" + node.qualified.replace(".", "::")
    return f"{node.file_path}::{node.name}"


def _cargo_manifest(crate: str, source: Source) -> dict[str, Any]:
    path = f"{crate}/Cargo.toml" if crate else "Cargo.toml"
    try:
        return tomllib.loads("\n".join(source.lines(path)))
    except tomllib.TOMLDecodeError:
        return {}


def _rust_file_gates(path: str, source: Source) -> tuple[str, ...]:
    text = "\n".join(source.lines(path))
    if not text:
        return ()
    tree = syntax_tree(path, text.encode(), in_part=True)
    if tree is None:
        return ()
    return _rust_cfg_attributes(
        (attr.text or b"").decode()
        for node in tree.root_node.named_children
        if node.type == "inner_attribute_item"
        for attr in node.named_children
        if attr.type == "attribute"
    )


def _rust_target(path: str, crate: str, source: Source, manifest: dict[str, Any], root: str = "") -> tuple[str, frozenset[str]]:
    """The cargo test target a Rust test file builds into: ``--test <name>`` for tests/foo.rs and tests/foo/main.rs of its *crate*
    (https://doc.rust-lang.org/cargo/guide/project-layout.html), else none: the crate's own code, or a module that the tests share."""
    within = path[len(crate) + 1 :] if crate else path
    targets = manifest.get("test")
    for entry in targets if isinstance(targets, list) else ():
        if isinstance(entry, dict) and isinstance(name := entry.get("name"), str):
            target = entry.get("path", f"tests/{name}.rs")
            if isinstance(target, str) and (
                within == posixpath.normpath(target) or root == posixpath.join(crate, posixpath.normpath(target))
            ):
                features = entry.get("required-features", [])
                return f"--test {shell_word(name)}", frozenset(
                    f for f in (features if isinstance(features, list) else ()) if isinstance(f, str)
                )
    if not source and "/tests/" in path:  # nobody knows where the crate begins
        within = path[path.rindex("/tests/") + 1 :]
    tests, _, rest = within.partition("/")
    name, _, deeper = rest.partition("/")
    if tests != "tests" or not name or (deeper and source and not source.has(path.removesuffix(deeper) + "main.rs")):
        return "", frozenset()
    return f"--test {shell_word(name if deeper else name.removesuffix('.rs'))}", frozenset()


class Source:
    """The text of the repository's files, by graph path: read from folders on disk (``roots``: graph path prefix
    -> folder) or through ``read_text``, for a caller that serves files another way (``review`` reads a side of a
    change with ``git show``). Without either there is no source: steps that read code fall back or are skipped.
    ``listed`` gives the paths of all files beside ``read_text``, for who asks what is in a folder; ``follow`` is what the graph says of
    imports (:func:`imports_of`)."""

    def __init__(
        self,
        roots: dict[str, Path] | None = None,
        read_text: ReadText | None = None,
        listed: ListFiles | None = None,
        follow: Leads | None = None,
    ) -> None:
        self.roots = roots or {}
        self.read_text = read_text
        self.listed = listed
        self.follow = follow
        self._only_values: dict[str, bool] = {}
        self._lines: dict[str, list[str]] = {}

    def __bool__(self) -> bool:
        return bool(self.roots) or self.read_text is not None

    def _text(self, path: str) -> str | None:
        if self.read_text is not None:
            try:
                return self.read_text(path)
            except OSError:
                return None
        disk = resolve_source_path(path, self.roots)
        try:
            return disk.read_text(errors="replace") if disk else None
        except OSError:
            return None

    def is_test_data(self, path: str) -> bool:
        """Only a folder suggests a test here. A test name takes precedence over the contents."""
        if not self or not path.endswith(_JS_EXTS) or _TEST_FILE_RE.search(path):
            return False
        # The diff also selects edited files by the Python naming convention, regardless of language.
        name = os.path.basename(path)
        if is_python_test(name) or os.path.splitext(name)[0] in {"test", "spec"}:
            return False
        if path not in self._only_values:
            self._only_values[path] = js_runner.only_values(path, "\n".join(self.lines(path)))
        return self._only_values[path]

    def lines(self, path: str) -> list[str]:
        """The file's lines ([] when there is no text for it), read once and kept."""
        if path not in self._lines:
            self._lines[path] = (self._text(path) or "").splitlines()
        return self._lines[path]

    def has(self, path: str) -> bool:
        """Whether the file exists (for a reader: whether it gives text)."""
        if self.read_text is None:
            return any(path.startswith(prefix) and (base / path[len(prefix) :]).is_file() for prefix, base in self.roots.items())
        return bool(self._text(path))

    @cached_property
    def _by_folder(self) -> dict[str, list[str]]:
        out: defaultdict[str, list[str]] = defaultdict(list)
        for path in self.listed() if self.listed is not None else ():
            folder, _, name = path.rpartition("/")
            out[folder].append(name)
        return out

    def beside(self, folder: str) -> list[str]:
        """The names of the files in a folder."""
        if self.read_text is not None:
            return self._by_folder.get(folder, [])
        at = f"{folder}/" if folder else ""
        there = [base / at[len(prefix) :] for prefix, base in self.roots.items() if at.startswith(prefix)]
        return [each.name for one in there if one.is_dir() for each in one.iterdir() if each.is_file()]

    def leads(self, path: str, specifier: str) -> str | None:
        """The file of the project that an import leads to. The build says it from the top of the repository that has the file."""
        found = self.follow(path, specifier) if self.follow is not None else None
        return max((at for at in self.roots if path.startswith(at)), key=len, default="") + found if found is not None else None


def imports_of(graph: GraphView | GraphStore) -> Leads:
    """Where the imports of the TypeScript and JavaScript files lead, as the build found it."""
    view = as_view(graph)

    @cache
    def of(path: str) -> dict[str, str]:
        kept = view.field(view.in_files([path], ["File"]), "metadata").values()
        return {module: file for notes in kept for module, file in files_behind(json.loads(notes)).items()}

    return lambda path, specifier: of(path).get(specifier)


def _folder_with(name: str, path: str, source: Source) -> str:
    """The folder of the nearest file *name* above ``path`` (relative), or "" for the repository root."""
    if not source:
        return ""
    parts = path.split("/")[:-1]
    for i in range(len(parts), 0, -1):
        rel = "/".join(parts[:i])
        if source.has(f"{rel}/{name}"):
            return rel
    return ""


def run_commands(
    hits: list[SelectedTest],
    limit: int = 25,
    roots: dict[str, Path] | None = None,
    read_text: ReadText | None = None,
    listed: ListFiles | None = None,
    follow: Leads | None = None,
) -> dict[str, str]:
    """Shell commands that run the selected tests, each with what its reader has to know (:func:`~code_intel.mcp.formatting.notes_of`), one per runner (and per Go package or Rust test target); of a Go or Rust file
    that is given as a whole, its package or target. The source (``roots``, or ``read_text`` with ``listed``) tells which Go module or
    Rust crate a test is in, and how a JS/TS project runs its tests; ``follow`` (:func:`imports_of`) where such a test has its ``test`` from."""
    source = Source(roots, read_text, listed, follow)
    py = [h for h in hits if h.node.file_path.endswith(".py")]
    go = [h for h in hits if h.node.file_path.endswith(".go")]
    rs = [h for h in hits if h.node.file_path.endswith(".rs")]
    js = [h for h in hits if h.node.file_path.endswith(_JS_EXTS)]
    out: dict[str, str] = {}
    if py:
        ids = list(dict.fromkeys(h.node_id for h in py))
        files = list(dict.fromkeys(h.node.file_path for h in py))
        out["pytest " + " ".join(map(shell_word, ids if len(ids) <= limit else files))] = ""
    if go:
        machine = platform.machine().lower()
        arch = os.environ.get("GOARCH") or {"x86_64": "amd64", "x86": "386", "i386": "386", "aarch64": "arm64"}.get(machine, machine)
        system = os.environ.get("GOOS") or platform.system().lower()
        packages: dict[tuple[str, str, tuple[str, ...]], list[NodeInfo]] = {}
        for h in go:
            module = _folder_with("go.mod", h.node.file_path, source)
            head, _, cgo = go_build.head_of("\n".join(source.lines(h.node.file_path)))
            tags = go_build.test_tags(go_build.build_condition(h.node.file_path, head, cgo), system, arch)
            packages.setdefault((module, os.path.dirname(h.node.file_path)[len(module) :].strip("/"), tags), []).append(h.node)
        for (module, folder, tags), tests in packages.items():
            cmd = f"go test {shell_word(f'./{folder}') if folder else '.'}"
            if tags:
                cmd += f" -tags {shell_word(','.join(tags))}"
            names = list(dict.fromkeys(t.name for t in tests if _GO_TEST.match(t.name)))
            # -run chooses functions, and a method is a test of the suite that one of them starts
            if names and all(t.kind == "Function" for t in tests):
                cmd += f" -run '^({'|'.join(names)})$'"
            out[f"(cd {shell_word(module)} && {cmd})" if module else cmd] = ""  # go looks for the module from where it is started
    if rs:
        groups: dict[tuple[str, str, tuple[str, ...]], list[NodeInfo]] = {}
        manifests: dict[str, dict[str, Any]] = {}
        for h in rs:
            crate = _folder_with("Cargo.toml", h.node.file_path, source)
            if crate not in manifests:
                manifests[crate] = _cargo_manifest(crate, source)
            manifest = manifests[crate]
            target, implied = _rust_target(h.node.file_path, crate, source, manifest, h.rust_root)
            default = rust_cfg.features_of(manifest.get("features")).get("default", frozenset()) | {"default"}
            gates = h.rust_gates or (_rust_file_gates(h.node.file_path, source) if h.node.kind == "File" else ())
            features = tuple(sorted((rust_cfg.needed_features(gates) | implied) - default))
            groups.setdefault((crate, target, features), []).append(h.node)
        for (crate, target, features), tests in groups.items():
            cmd = (
                "cargo test" + (f" --manifest-path {shell_word(f'{crate}/Cargo.toml')}" if crate else "") + (f" {target}" if target else "")
            )
            if features:
                cmd += f" --features {shell_word(','.join(features))}"
            named = "" if any(t.kind == "File" for t in tests) else " -- " + " ".join(dict.fromkeys(t.name for t in tests))
            out[cmd + named] = ""  # libtest takes several name filters
    if js:
        out |= js_runner.commands(dict.fromkeys(h.node.file_path for h in js), source)
    return out


def commands_for_files(
    files: list[str],
    hits: list[SelectedTest],
    limit: int = CLOSEST_N,
    roots: dict[str, Path] | None = None,
    read_text: ReadText | None = None,
    listed: ListFiles | None = None,
    follow: Leads | None = None,
) -> tuple[dict[str, str], list[str]]:
    """For who lists test files: the commands that run them, each by the runner of its language, and the files in a language that has none
    here. pytest takes the files as they are. Of the others the tests among *hits* run by name; a file whole where it has none (the diff
    edits it), and all of them where there are more than *limit* names."""
    python = [path for path in files if path.endswith(".py")]
    others = [path for path in files if path.endswith((".go", ".rs", *_JS_EXTS))]
    named = [h for h in hits if h.node.file_path in others]
    named = named if len(named) <= limit else []
    whole = [
        SelectedTest(NodeInfo("", os.path.basename(path), "File", path, None, None, True), 0.0, "the file")
        for path in others
        if path not in {h.node.file_path for h in named}
    ]
    commands = {f"python -m pytest {' '.join(map(shell_word, python))}": ""} if python else {}
    commands |= run_commands([*named, *whole], roots=roots, read_text=read_text, listed=listed, follow=follow)
    return commands, [path for path in files if path not in {*python, *others}]


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _name_leaf(name: str) -> str | None:
    """The snake-case last part of *name* a test can be named after; None when it is under 4 characters."""
    leaf = _snake(name.rsplit(".", 1)[-1]).strip("_")
    return leaf if len(leaf) >= 4 else None


def _name_pattern(name: str) -> re.Pattern[str] | None:
    leaf = _name_leaf(name)
    return None if leaf is None else re.compile(rf"(^|_){re.escape(leaf)}(_|$)")


def _target_stems(target: NodeInfo) -> set[str]:
    """Names a test file is named after: the target's module, its class and its own name, in snake case."""
    parts = target.qualified.split(".") if target.kind != "File" else []
    found = {_module_stem(target.file_path).lstrip("_"), *(_snake(x).strip("_") for x in parts[:1] + parts[-1:])}
    return {x for x in found if len(x) >= 4}


def _file_named_after(test_path: str, stems: set[str]) -> bool:
    stem = _module_stem(test_path)
    return bool(stem) and any(x in stem or stem in x for x in stems)


def _module_stem(path: str) -> str:
    base = os.path.basename(path)
    for kind in (".test", ".spec"):
        base = base.replace(kind + ".", ".")
    stem = base.split(".", 1)[0]
    return stem[5:] if stem.startswith("test_") else stem.removesuffix("_test")


def _all_tests(view: GraphView, rust: set[str], fixtures: set[str]) -> list[NodeInfo]:
    return [n for n in view.infos(view.test_candidates()).values() if is_test_case(n, rust, fixtures)]


def _fixture_users(
    view: GraphView,
    fixtures: dict[str, tuple[NodeInfo, float, int, bool]],
    side: tuple[dict[str, set[str]], dict[str, NodeInfo]] | None = None,
) -> list[tuple[NodeInfo, NodeInfo, float, int, bool]]:
    """(test, fixture, fixture score, fixture depth) for every test that takes a reached fixture as a parameter.
    *side*: the test-side nodes' parameter names and infos (:func:`_side_params`), when the caller read them already."""
    if not fixtures:
        return []
    names = {f.name for f, _, _, _ in fixtures.values()}
    every, known = side if side is not None else _side_params(view)
    params = {nid: ps for nid, ps in every.items() if ps & names}
    infos = {nid: known[nid] for nid in params if nid in known}
    out = []
    for fixture, score, depth, may in fixtures.values():
        scope = os.path.dirname(fixture.file_path)
        same_file_only = os.path.basename(fixture.file_path) != "conftest.py"
        for nid, ps in params.items():
            info = infos.get(nid)
            if info is None or fixture.name not in ps or info.id == fixture.id:
                continue
            in_scope = (info.file_path == fixture.file_path) if same_file_only else (not scope or info.file_path.startswith(scope + "/"))
            if in_scope:
                out.append((info, fixture, score, depth, may))
    return out


def _side_params(view: GraphView) -> tuple[dict[str, set[str]], dict[str, NodeInfo]]:
    """Each test-side node's parameter names (those with any), in the graph's order, and the infos of those nodes."""
    every = {nid: ps for nid, text in view.test_side_params().items() if (ps := set(_PARAM_NAME.findall(text or "")))}
    return every, view.infos(every)


_TYPE_KINDS = ("Class", "Interface", "Enum")
# A method runs on an instance of its class, so whatever builds or receives one (a constructor call, a parameter
# typed with the class, a subclass) may run it. The graph has no edge for "holds an instance", so this hop adds it.
INSTANCE = "INSTANCE"
_INSTANCE_CONF = 0.7
_INSTANCE_FULL_AT = 5  # public methods: up to this many, the hop keeps its full confidence
# Code that names a class may build one: a factory default (`cls = Command`), a registry, a `type[...]` table. The
# graph records calls, not name references, so the hop reads the source of the files that import the class.
MENTION = "MENTION"
_MENTION_CONF = 0.6


def _dispatchable(name: str) -> bool:
    """A method an object's holder calls. A private one (``_parse_decls``) is called by its own class through
    ``self``, which the graph resolves, so an INSTANCE hop adds only noise: on click 0 of 144 such selections ran it.
    Dunder methods stay: the runtime calls them on the holder's behalf (``__call__``, ``__enter__``, ``__iter__``)."""
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def _public_method_counts(view: GraphView, class_ids: list[str]) -> dict[str, int]:
    """Class id -> its number of public methods. Holding an object of a class with many methods says little about
    which one runs, so the INSTANCE hop's confidence falls with the count."""
    out: dict[str, int] = {}
    for cid, _, name, _ in view.defines_from(class_ids, ["Method"]):
        if _dispatchable(name or ""):
            out[cid] = out.get(cid, 0) + 1
    return out


def _owners(view: GraphView, method_ids: list[str]) -> list[tuple[str, str]]:
    """(method id, id of the class, interface or enum that defines it)."""
    return view.defines_into(method_ids, _TYPE_KINDS)


def _importer_files(view: GraphView, classes: list[NodeInfo]) -> dict[str, set[str]]:
    """Class id -> the files that can name it: its own file, files that import it or its file, and files that import
    a file that does (a package ``__init__`` that re-exports it). Two reads for the whole level."""
    own = {c.id: f"{c.file_path}:{os.path.basename(c.file_path)}:File" for c in classes}
    rows = view.importers([*own, *own.values()])
    direct: dict[str, list[tuple[str, str]]] = {}
    for tid, fid, fp in rows:
        direct.setdefault(tid, []).append((fid, fp))
    again: dict[str, set[str]] = {}
    first = sorted({fid for _, fid, _ in rows})
    for tid, _, fp in view.importers(first):
        if fp:
            again.setdefault(tid, set()).add(fp)
    out: dict[str, set[str]] = {}
    for c in classes:
        files = {c.file_path}
        for fid, fp in direct.get(c.id, []) + direct.get(own[c.id], []):
            if fp:
                files.add(fp)
            files |= again.get(fid, set())
        out[c.id] = files
    return out


class _Mentions:
    """Name references to classes, read from source: (enclosing symbol, class) pairs."""

    def __init__(self, view: GraphView, source: Source) -> None:
        self.view = view
        self.source = source
        self.symbols: dict[str, list[NodeInfo]] = {}
        self.found: dict[str, list[tuple[str, str]]] = {}  # class id -> its referrers, once read
        self._words: dict[str, dict[str, list[tuple[int, int]]]] = {}

    def referrers_of(self, classes: list[NodeInfo]) -> list[tuple[str, str]]:
        """:meth:`referrers`, kept per class, so a :class:`Selector` reads a class's names once for all its targets.

        A class's referrers do not depend on the classes read with it: each has its own files, and its name matches as
        a whole word. (A name with a character that is not a word character, such as ``$`` in JavaScript, can hide a
        shorter name read with it; Python, Go, Rust and Java names are words.)
        """
        todo = [c for c in classes if c.id not in self.found]
        for c in todo:
            self.found[c.id] = []
        for sid, cid in self.referrers(todo):
            self.found[cid].append((sid, cid))
        return [pair for c in classes for pair in self.found[c.id]]

    def _symbols(self, path: str) -> list[NodeInfo]:
        if path not in self.symbols:
            ids = self.view.in_files([path], sorted(SCOPE_KINDS))
            self.symbols[path] = sorted(
                (n for n in self.view.infos(ids).values() if n.start_line is not None),
                key=lambda n: (n.start_line or 0, -(n.end_line or 0)),
            )
        return self.symbols[path]

    def _enclosing(self, path: str, line: int) -> NodeInfo | None:
        best = None
        for n in self._symbols(path):
            if (n.start_line or 0) > line:
                break
            if line <= (n.end_line or n.start_line or 0):
                best = n  # sorted by start: the last one that contains the line is the innermost
        return best

    def _name_reads(self, paths: list[str]) -> dict[str, dict[str, list[int]]]:
        """path -> {name: [line, ...]}: the parsed name reads a build stores on Python File nodes."""
        if not paths:
            return {}
        ids = {f"{p}:{os.path.basename(p)}:File": p for p in paths}
        out: dict[str, dict[str, list[int]]] = {}
        for fid, meta in self.view.field(ids, "metadata").items():
            try:
                reads = (json.loads(meta) if isinstance(meta, str) else meta or {}).get("name_reads")
            except (ValueError, AttributeError):
                reads = None
            if isinstance(reads, dict):
                out[ids[fid]] = reads
        return out

    @cached_property
    def _type_words(self) -> set[str]:
        return {name for name in self.view.names(_TYPE_KINDS) if len(name) >= _MIN_MENTION_LENGTH and _MENTION_WORD.fullmatch(name)}

    def _source_hits(self, path: str, names: Collection[str]) -> list[tuple[int, str]]:
        if not self._type_words.issuperset(names):
            # In a mixed group a name with punctuation can consume a shorter ordinary name.
            pattern = re.compile(r"(?<!\w)(" + "|".join(sorted(map(re.escape, names), key=len, reverse=True)) + r")\b")
            return [(line, name) for line, text in self._source_lines(path) for name in set(pattern.findall(text))]
        if (words := self._words.get(path)) is None:
            words = self._words[path] = defaultdict(list)
            for line, text in self._source_lines(path):
                matched = dict.fromkeys(word for word in _MENTION_WORD.findall(text) if word in self._type_words)
                for position, word in enumerate(matched):
                    words[word].append((line, position))
        if len(names) == 1:
            name = next(iter(names))
            return [(line, name) for line, _ in words.get(name, ())]
        positions = sorted((line, position, name) for name in names for line, position in words.get(name, ()))
        # Feed each line's names to the set in the same encounter order as the old regex scan.
        return [(line, name) for line, hits in groupby(positions, key=lambda hit: hit[0]) for name in {hit[2] for hit in hits}]

    def _source_lines(self, path: str) -> Iterator[tuple[int, str]]:
        for line, text in enumerate(self.source.lines(path), 1):
            if not text.lstrip().startswith(("#", "//", "import ", "from ", "use ")):
                yield line, text

    def referrers(self, classes: list[NodeInfo]) -> list[tuple[str, str]]:
        """(symbol id, class id): the innermost function, method or class whose code reads the class's name.

        With the source (``roots`` or ``read_text``), each file is scanned for the name as a word. Without it, a Python file falls
        back to the name reads the build stored. The scan also counts string annotations (``ctx: "Context"``),
        which the parsed reads leave out: on click, the reads alone found 0.775 of the tests that run a function,
        the scan 0.865, at nearly the same precision (0.291 against 0.276).
        """
        classes = [c for c in classes if len(c.name) >= _MIN_MENTION_LENGTH]
        if not classes:
            return []
        by_file: dict[str, list[NodeInfo]] = {}
        for cid, files in _importer_files(self.view, classes).items():
            cls = next(c for c in classes if c.id == cid)
            for path in sorted(files):
                by_file.setdefault(path, []).append(cls)
        reads = {} if self.source else self._name_reads([p for p in by_file if suffix(p) in ("", ".py")])
        out: list[tuple[str, str]] = []
        for path, cands in sorted(by_file.items()):
            named: dict[str, list[NodeInfo]] = {}
            for c in cands:
                named.setdefault(c.name, []).append(c)
            hits: list[tuple[int, str]] = []
            if path in reads:
                hits = [(ln, name) for name in named for ln in reads[path].get(name, [])]
            elif self.source:
                hits = self._source_hits(path, named.keys())
            for line, name in hits:
                sym = self._enclosing(path, line)
                if sym is not None:
                    out.extend((sym.id, c.id) for c in named[name] if c.id != sym.id)
        return out


_State = tuple[str, bool]  # (node, whether the path to it already took its one INSTANCE hop)
_Best = dict[_State, tuple[int, float, str]]  # state -> (depth, path confidence, edge type of its last hop)


def dependents(
    graph: GraphView | GraphStore,
    seeds: set[str],
    max_depth: int,
    roots: dict[str, Path] | None = None,
    *,
    read_text: ReadText | None = None,
) -> dict[str, tuple[int, float, str, bool]]:
    """Everything that depends on ``seeds`` within ``max_depth`` hops: id -> (depth, path confidence, edge type,
    whether the path takes an INSTANCE hop). A node reached both ways keeps the path without one.

    The reverse search of ``trace`` (dependent edges, a base method for its overrides, a class for its constructor),
    plus two hops the graph has no edge for: a method to its class (INSTANCE: whoever holds an instance may run it)
    and a class to the code that names it (MENTION, read from the source when ``roots`` or ``read_text`` give it).

    A path takes at most one INSTANCE hop. A second one says "holds an object that holds an object of this class",
    which selects nearly every test: in the fixture shop it reaches a ``ping`` test from ``Cart.total``, through a
    client whose other method takes a cart.
    """
    view = as_view(graph)
    return _walk(view, seeds, max_depth, _Mentions(view, Source(roots, read_text)))


def _walk(
    view: GraphView, seeds: set[str], max_depth: int, mentions: _Mentions, origins: dict[_State, str] | None = None
) -> dict[str, tuple[int, float, str, bool]]:
    """:func:`dependents`, reading class names through ``mentions`` (a :class:`Selector` keeps one for all its walks).
    ``origins`` holds the target of each seed, and gets that of each state reached: where its first path starts."""
    best: _Best = {(s, False): (0, 1.0, "") for s in seeds}
    kinds: dict[str, str] = {}
    hops = _Hops(view, mentions, kinds)
    frontier: set[_State] = set(best)
    for depth in range(1, max_depth + 1):
        if not frontier:
            break
        edges, groups = hops.into(frontier)
        known = set(best) if origins is not None else set()
        start = {st: best[st][1] for st in frontier}
        came = {st: origins[st] for st in frontier} if origins is not None else {}
        for g, methods in groups.items():  # it stands for all of them: as sure as the surest, and from the first origin
            for flag in (False, True):
                if states := [st for m in methods if (st := (m, flag)) in frontier]:
                    start[g, flag] = max(start[st] for st in states)
                    if origins is not None:
                        came[g, flag] = min(came[st] for st in states)
        reached = _relax(edges, start, best, kinds, depth)
        if origins is not None:
            _note_origins(edges, came, known, origins)
        frontier = _next_frontier(reached, best)
    return _per_node(best, set(seeds))


class _Hops:
    """The edges one level of the reverse search follows back from its frontier: the stored dependent edges (with
    trace's override and constructor hops), then a method to its class (INSTANCE), then a class to the code that
    names it (MENTION, once per class)."""

    def __init__(self, view: GraphView, mentions: _Mentions, kinds: dict[str, str]) -> None:
        self.view, self.kinds = view, kinds
        self.mentions = mentions
        self.mentioned: set[str] = set()

    def into(self, frontier: set[_State]) -> tuple[list[tuple[str, str, EdgeInfo]], dict[str, list[str]]]:
        """The edges, and what stands for several methods of the frontier: the calls that may run any of these through an
        interface lead to it."""
        ids = {n for n, _ in frontier}
        edges = list(self.view.reverse_edges(ids, tuple(DEPENDENT_EDGE_WEIGHTS), self.kinds))
        calls, run = self.view.calls_through(ids, self.kinds)
        edges += [(src, f"may run: {g}", info) for src, g, info in calls]
        infos = self.view.infos(ids)
        edges += self._instance_hops(infos, frontier) + self._mention_hops(infos)
        return edges, {f"may run: {g}": methods for g, methods in run.items()}

    def _instance_hops(self, infos: dict[str, NodeInfo], frontier: set[_State]) -> list[tuple[str, str, EdgeInfo]]:
        free = [i for i, n in infos.items() if n.kind == "Method" and (i, False) in frontier and _dispatchable(n.name)]
        owners = _owners(self.view, free)
        sizes = _public_method_counts(self.view, sorted({cid for _, cid in owners}))
        out = []
        for mid, cid in owners:
            self.kinds[cid] = "Class"
            conf = _INSTANCE_CONF * min(1.0, _INSTANCE_FULL_AT / max(1, sizes.get(cid, 1)))
            out.append((cid, mid, EdgeInfo(INSTANCE, conf, None)))
        return out

    def _mention_hops(self, infos: dict[str, NodeInfo]) -> list[tuple[str, str, EdgeInfo]]:
        classes = [n for i, n in infos.items() if n.kind in _TYPE_KINDS and i not in self.mentioned]
        self.mentioned |= {c.id for c in classes}
        return [(sid, cid, EdgeInfo(MENTION, _MENTION_CONF, None)) for sid, cid in self.mentions.referrers_of(classes)]


def _relax(
    edges: list[tuple[str, str, EdgeInfo]], start: dict[_State, float], best: _Best, kinds: dict[str, str], depth: int
) -> set[_State]:
    """Follow one level's edges back from the frontier into ``best``; returns the states reached for the first time.

    ``start``: the frontier's confidences, read as this level began. A frontier node can be reached again in the same level, along a better
    path; reading its new confidence would make the result depend on the order the store returns edges in (on
    click's review graph, the database and the in-memory graph then scored 149 of 365 selections differently).
    """
    reached: set[_State] = set()
    for src, dst, info in edges:
        for flag in (False, True):
            if (dst, flag) not in start or (info.type == INSTANCE and flag):
                continue  # one INSTANCE hop per path
            state = (src, flag or info.type == INSTANCE)
            conf = start[(dst, flag)] * info.confidence * DEPENDENT_EDGE_WEIGHTS.get(info.type, 1.0)
            if _offer(best, state, (depth, conf, info.type)) and kinds.get(src) != "File":
                reached.add(state)  # nothing depends on a file's code through the file
    return reached


def _note_origins(edges: list[tuple[str, str, EdgeInfo]], came: dict[_State, str], known: set[_State], origins: dict[_State, str]) -> None:
    """The target behind each state that this level reached first; of several the first by id, whatever the store's order.
    ``came``: that of each state of the frontier."""
    found: dict[_State, str] = {}
    for src, dst, info in edges:
        for flag in (False, True):
            state = (src, flag or info.type == INSTANCE)
            if (dst, flag) in came and state not in known and not (info.type == INSTANCE and flag):
                found[state] = min(found.get(state, came[dst, flag]), came[dst, flag])
    origins.update(found)


def _offer(best: _Best, state: _State, path: tuple[int, float, str]) -> bool:
    """Record ``path`` to ``state``; True when it is the first path there. A later one keeps the first depth and
    takes the higher confidence, or on equal confidence the edge type in a fixed order. Seeds never change."""
    old = best.get(state)
    if old is None:
        best[state] = path
        return True
    _, conf, etype = path
    if old[0] > 0 and (conf > old[1] or (conf == old[1] and etype < old[2])):
        best[state] = (old[0], conf, etype)
    return False


def _next_frontier(reached: set[_State], best: _Best) -> set[_State]:
    """The states to expand next: a node reached without an INSTANCE hop needs no second visit with one."""
    return {st for st in reached if not (st[1] and (st[0], False) in best)}


def _per_node(best: _Best, seeds: set[str]) -> dict[str, tuple[int, float, str, bool]]:
    """One answer per node, seeds left out: the path without an INSTANCE hop first, then the shallower, then the
    surer one."""
    out: dict[str, tuple[int, float, str, bool]] = {}
    for (node, flag), (d, conf, etype) in best.items():
        old = out.get(node)
        if d > 0 and (old is None or (flag, d, -conf) < (old[3], old[0], -old[1])):
            out[node] = (d, conf, etype, flag)
    return {k: v for k, v in out.items() if k not in seeds}


def _fixture_types(view: GraphView) -> dict[str, list[tuple[NodeInfo, set[str]]]]:
    """Fixture name -> [(fixture, ids of the classes it constructs)]: what a test's parameter of that name holds."""
    classes: dict[str, set[str]] = {}
    for fid, cid in view.fixture_constructs():
        classes.setdefault(fid, set()).add(cid)
    out: dict[str, list[tuple[NodeInfo, set[str]]]] = {}
    for fid, info in view.infos(classes).items():
        out.setdefault(info.name, []).append((info, classes[fid]))
    return out


def _methods_of(view: GraphView, class_ids: set[str]) -> dict[str, dict[str, str]]:
    """class id -> {method name: method id}, own methods first, then those of up to two levels of bases."""
    out: dict[str, dict[str, str]] = {c: {} for c in class_ids}
    owner = {c: c for c in class_ids}
    frontier = set(class_ids)
    for _ in range(3):
        if not frontier:
            break
        for cid, mid, name, _ in sorted(view.defines_from(frontier, ["Method"])):
            out[owner[cid]].setdefault(name, mid)
        bases = sorted(view.bases(frontier))
        frontier = set()
        for cid, bid in bases:
            if bid not in owner:
                owner[bid] = owner[cid]
                frontier.add(bid)
    return out


@functools.lru_cache(maxsize=1024)
def _called_on(pname: str) -> re.Pattern[str]:
    """The methods called on the object named *pname*: ``pname.method(``."""
    return re.compile(rf"\b{re.escape(pname)}\s*\.\s*([A-Za-z_]\w*)\s*\(")


def _in_scope(test: NodeInfo, fixture: NodeInfo) -> bool:
    if os.path.basename(fixture.file_path) != "conftest.py":
        return test.file_path == fixture.file_path
    scope = os.path.dirname(fixture.file_path)
    return not scope or test.file_path.startswith(scope + "/")


def _members(view: GraphView, node: NodeInfo) -> list[str]:
    """What a class or file stands for in a path, as ``resolve.members`` reads it: a class's or interface's
    members; a file's symbols and the members of its classes and interfaces."""
    if node.kind not in ("Class", "Interface", "File"):
        return []
    out: list[str] = []
    frontier = [node.id]
    for _ in range(2 if node.kind == "File" else 1):
        rows = view.defines_from(frontier)
        out.extend(m for _, m, _, _ in rows)
        frontier = [m for _, m, _, kind in rows if kind in ("Class", "Interface")]
        if not frontier:
            break
    return out


def select_tests(
    graph: GraphView | GraphStore,
    targets: list[NodeInfo],
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    roots: dict[str, Path] | None = None,
    read_text: ReadText | None = None,
) -> list[SelectedTest]:
    """Ranked tests for ``targets`` (each test once, at its best signal): a one-off :class:`Selector`'s answer.

    ``graph``: the store, or any :class:`~code_intel.advanced.graphview.GraphView` (``MemoryView`` over the
    in-memory graph of a review). The source, from ``roots`` (graph path prefix -> folder) or ``read_text`` (graph
    path -> text), lets the search read class names in code and calls on fixture objects. Without it, Python files
    fall back to the name reads the build stores, and fixture-object calls are skipped.

    Each hit's tier is stable: ``depth`` (hops; 0 = the target is the test; None = a name guess), ``may`` (the path
    goes through an object of a class), ``reason``. Direct = ``depth is not None and not may``. Sorted by
    :meth:`SelectedTest.rank`.
    """
    return Selector(graph, roots=roots, read_text=read_text).select(targets, max_depth=max_depth)


class Selector:
    """Test selection over one graph and one source, for as many targets as the caller asks about.

    ``review`` asks once per changed symbol. Each selection reads the source (class names in the files that can
    name a class it reaches) and graph facts that no target changes (the test cases, their parameters, what each
    fixture constructs). A selector reads each of those once and keeps it, so a later selection only walks the
    graph, and answers as :func:`select_tests` does. Keep one per graph snapshot: kept text is not read again.
    """

    def __init__(
        self,
        graph: GraphView | GraphStore,
        *,
        roots: dict[str, Path] | None = None,
        read_text: ReadText | None = None,
        python_cases: Callable[[NodeInfo], list[NodeInfo]] | None = None,
    ) -> None:
        self.view = as_view(graph)
        self.source = Source(roots, read_text)
        self._mentions = _Mentions(self.view, self.source)
        self._python_cases = python_cases

    def _cases(self, node: NodeInfo, fixtures: Collection[str]) -> list[NodeInfo]:
        if self._python_cases is not None and node.file_path.endswith(".py"):
            return self._python_cases(node)
        if node.kind == "File" and node.file_path.endswith(_JS_EXTS):
            return [node] if runnable_test_file(node.file_path, self.source) else []
        return [node] if is_test_case(node, self._rust, fixtures) else []

    def select(self, targets: list[NodeInfo], *, max_depth: int = DEFAULT_MAX_DEPTH) -> list[SelectedTest]:
        """Ranked tests for ``targets``, as :func:`select_tests` gives them: the tests the reverse walk reaches and
        the tests that use a fixture it reaches, then calls on fixture objects, then tests named after a target."""
        hits = _Hits()
        seeds = self._seeds(targets, hits)
        # With one target, even a class whose members are separate seeds has only one origin.
        origins = None if len(targets) == 1 else {(seed, False): target for seed, target in seeds.items()}
        deps = _walk(self.view, set(seeds), max_depth, self._mentions, origins)
        starts = dict(seeds)
        if origins is None:
            starts.update(dict.fromkeys(deps, targets[0].id))
        else:
            starts.update({nid: origins[(nid, may)] for nid, (_, _, _, may) in deps.items()})
        self._graph_hits(deps, starts, {t.id: t.qualified for t in targets}, hits)
        if self.source and self._typed:
            self._fixture_calls({**deps, **dict.fromkeys(seeds, (0, 1.0, "", False))}, starts, hits)
        self._name_guesses(targets, hits)
        ranked = hits.ranked(targets)
        rust = {h.node.id: h for h in ranked if h.node.file_path.endswith(".rs")}
        if rust:
            for node, stored in self.view.field(rust, "metadata").items():
                data = json.loads(stored) if isinstance(stored, str) else {}
                rust[node].rust_root = data.get("root", "")
                rust[node].rust_gates = tuple(data.get("cfg", ()))
        return ranked

    @cached_property
    def _rust(self) -> set[str]:
        return rust_tests(self.view)

    @cached_property
    def _tests(self) -> list[NodeInfo]:
        return _all_tests(self.view, self._rust, self._named_like_tests)

    @cached_property
    def _named_like_tests(self) -> set[str]:
        """The fixtures whose name is a test's."""
        return _fixtures(self.view.field([i for i in self.view.test_candidates() if ".py:" in i], "decorators"), self._record)

    @cached_property
    def _record(self) -> Callable[[str], Any]:
        """The metadata of a file, by its path: all that the build noted of it, so it is decoded once for all of its tests."""
        view = self.view  # The selector stores record. Capturing self would keep the whole view alive in a cycle.

        @functools.cache
        def record(path: str) -> Any:
            held = view.field([file_id(path)], "metadata").get(file_id(path))
            return json.loads(held) if isinstance(held, str) else held

        return record

    @cached_property
    def _typed(self) -> dict[str, list[tuple[NodeInfo, set[str]]]]:
        return _fixture_types(self.view)

    @cached_property
    def _methods(self) -> dict[str, dict[str, str]]:
        return _methods_of(self.view, {c for entries in self._typed.values() for _, cs in entries for c in cs})

    @cached_property
    def _side_params(self) -> tuple[dict[str, set[str]], dict[str, NodeInfo]]:
        """The test-side nodes' parameter names and infos: read once per selector, not once per target."""
        return _side_params(self.view)

    @cached_property
    def _params(self) -> dict[str, Any]:
        return self.view.field([t.id for t in self._tests], "parameters")

    def _seeds(self, targets: list[NodeInfo], hits: _Hits) -> dict[str, str]:
        """The targets and their members (a class's methods), each with its target; a target that is a test selects
        itself."""
        seeds = {t.id: t.id for t in targets}
        for t in targets:
            for member in _members(self.view, t):
                seeds.setdefault(member, t.id)
            for case in self._cases(t, self._named_like_tests):
                hits.offer(SelectedTest(case, 1.0, "is the test", 0, t.qualified, target=t.id))
        return seeds

    def _graph_hits(
        self, deps: dict[str, tuple[int, float, str, bool]], starts: dict[str, str], names: dict[str, str], hits: _Hits
    ) -> None:
        """The tests the walk reached, and the tests that use a fixture it reached. ``starts``: the target that each node was
        reached from; ``names``: what the targets are called."""
        infos = self.view.infos(deps)
        decos = self._test_side_decorators(infos)
        fixed = _fixtures({nid: d for nid, d in decos.items() if ".py:" in nid}, self._record)
        fixtures: dict[str, tuple[NodeInfo, float, int, bool]] = {}
        for nid, (depth, conf, via, may) in deps.items():
            info = infos.get(nid)
            if info is None:
                continue
            score = conf * _HOP_DECAY ** max(0, depth - 1)
            if cases := self._cases(info, fixed):
                for case in cases:
                    hits.offer(SelectedTest(case, score, _reached_by(info, via), depth, names[starts[nid]], may, target=starts[nid]))
            elif (nid in fixed or _may_be_fixture(info, decos.get(nid))) and (nid not in fixtures or score > fixtures[nid][1]):
                fixtures[nid] = (info, score, depth, may)
        for test, fixture, score, depth, may in _fixture_users(self.view, fixtures, self._side_params):
            hits.offer(SelectedTest(test, score * _FIXTURE_FACTOR, "fixture", depth + 1, fixture.name, may, target=starts[fixture.id]))

    def _test_side_decorators(self, infos: dict[str, NodeInfo]) -> dict[str, Any]:
        """The decorators of the reached nodes on the test side, where fixtures are."""
        return self.view.field([i for i, n in infos.items() if n.is_test or is_test_file(n.file_path)], "decorators")

    def _fixture_calls(self, reach: dict[str, tuple[int, float, str, bool]], starts: dict[str, str], hits: _Hits) -> None:
        """Fixture-typed receivers: a test's ``runner`` parameter holds what the ``runner`` fixture constructs, so
        ``runner.invoke(...)`` in its body reaches that class's ``invoke`` (the graph cannot type the parameter)."""
        for test, pname, called, scoped in self._fixture_uses:
            for hit in self._calls_on(test, pname, called, scoped, reach, starts):
                hits.offer(hit)

    @cached_property
    def _fixture_uses(self) -> list[tuple[NodeInfo, str, set[str], list[tuple[NodeInfo, set[str]]]]]:
        """Per test and fixture-typed parameter: the methods its body calls on that parameter, and the fixtures of that
        name in the test's scope. No target changes them, so a selector reads each test's body once and scans it
        once per parameter, not once per fixture and target."""
        out: list[tuple[NodeInfo, str, set[str], list[tuple[NodeInfo, set[str]]]]] = []
        for t in self._tests:
            names = set(_PARAM_NAME.findall(self._params.get(t.id) or "")) & self._typed.keys()
            if names and t.start_line:
                body = "\n".join(self.source.lines(t.file_path)[t.start_line - 1 : t.end_line or t.start_line])
                for pname in names:
                    scoped = [(fixture, class_ids) for fixture, class_ids in self._typed[pname] if _in_scope(t, fixture)]
                    if scoped:
                        out.append((t, pname, set(_called_on(pname).findall(body)), scoped))
        return out

    def _calls_on(
        self,
        test: NodeInfo,
        pname: str,
        called: set[str],
        scoped: list[tuple[NodeInfo, set[str]]],
        reach: dict[str, tuple[int, float, str, bool]],
        starts: dict[str, str],
    ) -> Iterator[SelectedTest]:
        """The hits from the calls *called* on the fixture object ``pname`` in ``test``'s body that reach the walk."""
        for _fixture, class_ids in scoped:
            for name in called:
                for cid in class_ids:
                    mid = self._methods.get(cid, {}).get(name)
                    if mid and mid in reach:
                        depth, conf, _, may = reach[mid]
                        score = conf * _FIXTURE_FACTOR * _HOP_DECAY**depth
                        yield SelectedTest(test, score, "fixture call", depth + 1, f"{pname}.{name}", may, target=starts[mid])

    @cached_property
    def _normalized_names(self) -> list[str]:
        """Test names in the same order as _tests, shared by all targets on this snapshot."""
        return [_snake(t.qualified.rsplit(".", 1)[-1]) for t in self._tests]

    @cached_property
    def _name_words(self) -> tuple[list[list[str]], dict[str, list[tuple[int, int]]]]:
        """Each test's snake name split on ``_`` (in _tests' order), and each word -> (test index, word position)."""
        words = [name.split("_") for name in self._normalized_names]
        index: dict[str, list[tuple[int, int]]] = {}
        for k, ws in enumerate(words):
            for pos, w in enumerate(ws):
                index.setdefault(w, []).append((k, pos))
        return words, index

    def _named_after(self, leaf: str) -> list[int]:
        """The indexes, in order, of the tests whose snake name holds *leaf* as whole ``_``-separated words: exactly
        the names ``(^|_)leaf(_|$)`` matches (:func:`_name_pattern`), found through the word index, not by scanning
        every name."""
        words, index = self._name_words
        want = leaf.split("_")
        return sorted({k for k, pos in index.get(want[0], ()) if words[k][pos : pos + len(want)] == want})

    def _name_guesses(self, targets: list[NodeInfo], hits: _Hits) -> None:
        """Name and file heuristics: tests named after a target, among those the graph did not already select."""
        for target in targets:
            leaf = _name_leaf(target.qualified if target.kind != "File" else _module_stem(target.file_path))
            if leaf is None:
                continue
            for k in self._named_after(leaf):
                t = self._tests[k]
                if t.id not in hits.best:
                    hits.offer(SelectedTest(t, _NAME_SCORE, "name", None, target.qualified, target=target.id))


class _Hits:
    """A selection's tests, each kept at its best signal."""

    def __init__(self) -> None:
        self.best: dict[str, SelectedTest] = {}

    def offer(self, hit: SelectedTest) -> None:
        old = self.best.get(hit.node.id)
        # equal ranks: the reason and label in a fixed order, so the store's row order cannot choose
        if old is None or (hit.rank(), hit.reason, hit.via) < (old.rank(), old.reason, old.via):
            self.best[hit.node.id] = hit

    def ranked(self, targets: list[NodeInfo]) -> list[SelectedTest]:
        """Ranked by hop distance (the tests closest to the code first), then by path confidence. Paths through an
        object of a class (INSTANCE) come after the direct ones, and name guesses, with no path, come last. Guesses
        from a test file named after the module, or from a test file that imports it, were dropped: on click they
        were right for 41 of 1,096 and 2 of 864 selections.

        For several targets, as of a diff, the hops decide first, and among tests equally far each target's best comes before
        any target's second: no target is left out by its place in the list."""
        stems = {t.id: _target_stems(t) for t in targets}
        for hit in self.best.values():
            hit.named = _file_named_after(hit.node.file_path, stems[hit.target])
        ranked = sorted(self.best.values(), key=lambda h: (*h.rank(), h.node.file_path, h.node.start_line or 0))
        if len(targets) == 1:
            return ranked
        before: Counter[tuple[str, tuple[int, int]]] = Counter()
        turns: dict[str, tuple[tuple[int, int], int]] = {}
        for hit in ranked:
            far = hit.rank()[:2]
            turns[hit.node.id] = (far, before[hit.target, far])
            before[hit.target, far] += 1
        return sorted(ranked, key=lambda h: turns[h.node.id])


def _reached_by(info: NodeInfo, via: str) -> str:
    """ "calls", or "imports" for a JS/TS test file reached through its import of the code (the runner takes files)."""
    return "imports" if info.kind == "File" and via == "IMPORTS" else "calls"


def _diff_targets(view: GraphView, repo: Path, spec: str | None) -> tuple[list[NodeInfo], list[str]]:
    """The innermost symbols a diff adds lines to or removes lines from, and changed files with no symbol in the graph.

    ``spec`` as in ``code-intel review``: None or "HEAD" = uncommitted changes, ``A`` = A against the working tree,
    ``A..B``, ``A...B`` (from the merge base, as a PR shows it). A deleted file has no head side and is left out.
    """
    from code_intel.advanced.losses import losses  # review imports this module
    from code_intel.review.touched import range_diff  # review imports this module

    diff = range_diff(repo, None if spec in (None, "", "HEAD") else spec)
    changes = [(f.new_path, f.hunks) for f in diff.files if f.new_path]
    if not changes:
        return [], []
    ids = view.in_files([path for path, _ in changes], [*sorted(DEFINITION_KINDS), "Endpoint"])
    infos = view.infos(ids)
    by_file: dict[str, list[NodeInfo]] = {}
    for n in infos.values():
        by_file.setdefault(n.file_path, []).append(n)
    lost = losses(repo, diff, by_file)
    targets: dict[str, NodeInfo] = {}
    unmapped: list[str] = []
    for path, hunks in changes:
        nodes = by_file.get(path, [])
        hit = {n.id: n for n in nodes if n.id in lost}
        for lo, hi in ((h.new_start, h.new_start + h.new_len - 1) for h in hunks if h.new_len):
            around = [n for n in nodes if n.start_line and (n.end_line or n.start_line) >= lo and n.start_line <= hi]
            # innermost: drop a class when one of its methods is in the hunk too
            for n in around:
                if not any(
                    o is not n and (o.start_line or 0) >= (n.start_line or 0) and (o.end_line or 0) <= (n.end_line or 0) for o in around
                ):
                    hit[n.id] = n
        targets.update(hit)
        if not hit:
            file_rows = view.infos([f"{path}:{os.path.basename(path)}:File"])
            if file_rows and not is_test_file(path):
                targets.update(file_rows)
            elif not file_rows:
                unmapped.append(path)
    return list(targets.values()), unmapped


def tests_for(
    adapter: GraphStore,
    target: str | None = None,
    *,
    diff: str | None = None,
    repo: str | Path | None = None,
    max_depth: int = DEFAULT_MAX_DEPTH,
    roots: dict[str, Path] | None = None,
) -> SelectionResult:
    """Ranked tests for a symbol / file (``target``) or for the code a diff touches (``diff``: a ref, or "HEAD")."""
    start = time.perf_counter()
    result = SelectionResult(query=target or f"diff {diff}", diff_ref=diff)
    targets: list[NodeInfo] = []
    if target:
        res = resolve(adapter, target)
        result.resolution = res
        targets.extend(res.candidates[:3] if res.ambiguous else res.candidates)
    if diff is not None:
        if repo is None:
            result.error = "diff mode needs the repository root"
            return result
        try:
            changed, result.unmapped_files = _diff_targets(as_view(adapter), Path(repo), diff)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            # review's helpers: ValueError for a refused or unknown ref, RuntimeError when git fails
            result.error = str(exc)
            return result
        targets.extend(changed)
    result.targets = targets
    if targets:
        result.hits = select_tests(adapter, targets, max_depth=max_depth, roots=roots)
        follow = imports_of(adapter)
        result.commands = run_commands(result.hits, roots=roots, follow=follow)
        near = sum(h.depth is not None and h.depth <= 1 and not h.may for h in result.hits) if len(targets) > 1 else 0
        result.closest = max(CLOSEST_N, near)
        result.closest_commands = run_commands(result.hits[: result.closest], limit=CLOSEST_N, roots=roots, follow=follow)
    result.elapsed_ms = (time.perf_counter() - start) * 1000
    return result


# ---------------------------------------------------------------------------
# Format
# ---------------------------------------------------------------------------

_REASON = {
    "is the test": "is this test",
    "calls": "reaches it",
    "fixture": "uses fixture",
    "fixture call": "calls",
    "imports": "imports it",
    "name": "named after it",
}


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _in_lines(commands: Mapping[str, str]) -> str:
    return "\n".join([*(f"  {command}" for command in commands), *notes_of(commands)])


def format_tests_for(result: SelectionResult, *, token_budget: int = DEFAULT_TOKEN_BUDGET, max_tests: int = 25) -> str:
    """Plain text: the targets, then at most ``max_tests`` tests closest first, then the commands. Fits
    ``token_budget``."""
    budget = Budget(token_budget)
    budget.add(f"# tests_for: {result.query}")
    if result.error and not result.hits:
        budget.add(f"Error: {result.error}")
        return budget.text()
    if result.error:
        budget.add(f"Note: {result.error}")
    res = result.resolution
    if res is not None and not res.found:
        budget.add(not_found_text("target", res))
        if result.diff_ref is None:
            return budget.text()
    if res is not None and res.found:
        note = resolution_note("Target", res)
        if note:
            budget.add(note)
    if result.diff_ref is not None:
        names = ", ".join(t.qualified for t in result.targets[:8])
        more = f" +{len(result.targets) - 8} more" if len(result.targets) > 8 else ""
        budget.add(
            f"The diff ({result.diff_ref}) touches {_count(len(result.targets), 'symbol')}: {names}{more}"
            if result.targets
            else f"The diff ({result.diff_ref}) touches no symbol in the graph."
        )
        if result.unmapped_files:
            budget.add("Changed files not in the graph: " + ", ".join(result.unmapped_files[:8]))
    hits = result.hits
    if not hits:
        if result.targets:
            budget.add(
                "No test reaches it in the graph, and no test is named after it. Calls through fixtures the "
                "graph cannot see, parametrize, or dynamic dispatch can still exercise it."
            )
        return budget.text()
    direct = sum(1 for h in hits if h.depth is not None and not h.may)
    may = sum(1 for h in hits if h.may)
    named = len(hits) - direct - may
    files = len({h.node.file_path for h in hits})
    parts = [
        f"{direct} reach it",
        f"{may} hold an object of a class that does" if may else "",
        f"{named} are named after it" if named else "",
    ]
    budget.add(
        f"{_count(len(hits), 'test')} in {_count(files, 'file')}: " + "; ".join(p for p in parts if p) + f" ({result.elapsed_ms:.0f} ms)."
    )
    if len(hits) > result.closest:
        budget.add(f"\nRun the closest {result.closest} first:\n" + _in_lines(result.closest_commands))
        budget.add(f"Then all {len(hits)}:\n" + _in_lines(result.commands))
    else:
        budget.add("\nRun:\n" + _in_lines(result.commands))
    budget.add('\nClosest first (hops from the code; "may" = through an object of a class whose method reaches it):')
    shown = 0
    for i, h in enumerate(hits[:max_tests], 1):
        why = _REASON.get(h.reason, h.reason)
        detail = f"{why} {h.via}" if h.reason in ("fixture", "fixture call", "name") else why
        if h.depth is not None and h.reason != "is the test":
            detail = f"{h.depth} hop{'s' if h.depth != 1 else ''}, {detail}"
        if h.may:
            detail = "may: " + detail
        if not budget.add(f"{i}. {h.node_id}  [{detail}]"):
            break
        shown += 1
    if shown < len(hits):
        budget.force(f"…{len(hits) - shown} more, farther away (--json lists all).")
    return budget.text()
