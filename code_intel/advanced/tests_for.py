"""``tests_for``: which tests exercise this code? Test-impact selection for a symbol, a file or a diff.

Signals, strongest first:

1. **Graph reach.** Tests that reach the target through dependent edges (CALLS, EXTENDS, IMPLEMENTS, IMPORTS,
   USES_TYPE), found by the same reverse breadth-first search as ``impact``, but deeper (6 hops by default). Score:
   path confidence, decayed by 0.85 per hop past the first.
2. **Fixtures.** A pytest fixture (``@pytest.fixture``) that reaches the target selects the tests that take it as a
   parameter, in the fixture's own file or under its conftest's folder. The graph cannot see injection by
   parameter name, so this step adds it. Score: the fixture's score x 0.9.
3. **Names.** Tests named after the target (``test_parse_args`` for ``parse_args``, ``test_order_service`` for
   ``OrderService``) and test files named after its module (``tests/test_parser.py`` for ``parser.py``). Lower
   scores; labelled, because a name match is a guess.

A test is a test function or method (``test*`` / ``Test*``) in test code; in TS/JS the test file itself (``it`` /
``test`` callbacks have no names in the graph). Commands are built per runner: pytest node ids, ``go test -run``,
and the file list for vitest / jest.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.resolve import (
    NodeInfo,
    Resolution,
    node_infos,
    not_found_text,
    resolution_note,
    resolve,
)
from code_intel.db import KuzuAdapter

DEFAULT_MAX_DEPTH = 6
# The first tests to run: the closest ones by hop distance. On click, the first 10 listed are right for 0.39 of
# functions' tests (rich 0.40) while the whole selection finds 0.87 (0.82): run these first, the rest for safety.
CLOSEST_N = 25
_HOP_DECAY = 0.85
_FIXTURE_FACTOR = 0.9
_NAME_SCORE = 0.35
_MAX_DIFF_TARGETS = 60
_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_TEST_FILE_RE = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.py|conftest\.py|[^/]+_test\.go|[^/]+\.(test|spec)\.[cm]?[jt]sx?)$")
_PARAM_NAME = re.compile(r"[A-Za-z_]\w*")


@dataclass
class SelectedTest:
    node: NodeInfo
    score: float
    reason: str  # "is the test" / "calls" / "fixture" / "fixture call" / "name"
    depth: int | None = None
    via: str = ""  # the target / fixture it reaches, for the explanation
    may: bool = False  # the path holds an object of a class whose method reaches the target (an INSTANCE hop)
    named: bool = False  # the test file is named after the target's module or class (a tie-breaker in the ranking)

    @property
    def node_id(self) -> str:
        """The runner's id: ``path::Class::test`` for pytest, the file for a whole-file hit."""
        return runner_id(self.node)

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.node.as_dict(),
            "run_id": self.node_id,
            "score": round(self.score, 3),
            "reason": self.reason,
            "depth": self.depth,
            "via": self.via,
            "may": self.may,
        }

    def rank(self) -> tuple[int, int, int, float]:
        """Sort key: a path without an INSTANCE hop first; then a test file named after the target's module or class
        (on click it raised the precision of the first 10 from 0.357 to 0.391); then fewer hops; then confidence."""
        return (int(self.may), int(not self.named), self.depth if self.depth is not None else 99, -self.score)


@dataclass
class SelectionResult:
    query: str
    targets: list[NodeInfo] = field(default_factory=list)
    resolution: Resolution | None = None
    diff_ref: str | None = None
    hits: list[SelectedTest] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)  # every selected test
    closest_commands: list[str] = field(default_factory=list)  # the first CLOSEST_N, ranked by hop distance
    unmapped_files: list[str] = field(default_factory=list)
    error: str = ""
    elapsed_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "diff_ref": self.diff_ref,
            "targets": [t.as_dict() for t in self.targets],
            "tests": [h.as_dict() for h in self.hits],
            "commands": self.commands,
            "closest_commands": self.closest_commands,
            "unmapped_files": self.unmapped_files,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


# ---------------------------------------------------------------------------
# What counts as a test
# ---------------------------------------------------------------------------


def is_test_file(path: str) -> bool:
    parts = path.split("/")
    return bool(_TEST_FILE_RE.search(path)) or any(p in ("tests", "test", "__tests__") for p in parts[:-1])


# The attributes that make a Rust function a test libtest runs (the Rust plug-in's list, without #[bench]: benches
# run under `cargo bench`, not `cargo test`).
_RUST_TEST_ATTR = re.compile(r"^(?:[\w:]+::)?(?:test|rstest|test_case|quickcheck)\b")
# `go test` runs TestXxx(t *testing.T): "Test", then nothing or a character that is not a lower-case letter.
_GO_TEST = re.compile(r"^Test(?![a-z])")


def rust_tests(adapter: KuzuAdapter, ids: list[str] | None = None) -> set[str]:
    """Ids of Rust functions with a test attribute (``#[test]``, ``#[tokio::test]``, ``#[rstest]``, ...)."""
    where = "n.id IN $ids AND " if ids is not None else ""
    rows = adapter.query(
        f"MATCH (n:CodeNode) WHERE {where}n.kind IN ['Function', 'Method'] AND n.file_path ENDS WITH '.rs' "
        "AND n.decorators IS NOT NULL RETURN n.id, n.decorators",
        {"ids": ids} if ids is not None else {},
    )
    return {nid for nid, attrs in rows if any(_RUST_TEST_ATTR.match(a.strip().lstrip("#[").strip()) for a in _attr_list(attrs))}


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


def is_test_case(node: NodeInfo, rust: set[str] | None = None) -> bool:
    """A test the language's runner can select by name, or a JS/TS test file.

    - Python: a ``test*`` function or method in test code (pytest's default collection).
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
    return node.name.startswith(("test", "Test"))


def runner_id(node: NodeInfo) -> str:
    """The id a runner selects the test by: a pytest node id, a Go or Rust test name with its file, a JS/TS file."""
    if node.kind == "File":
        return node.file_path
    if node.file_path.endswith(".py"):
        return node.file_path + "::" + node.qualified.replace(".", "::")
    return f"{node.file_path}::{node.name}"


def _rust_target(path: str) -> str:
    """The cargo test target a Rust test file builds into: ``--test <name>`` for tests/, else the crate's own."""
    parts = path.split("/")
    if "tests" in parts[:-1]:
        i = len(parts) - 1 - parts[::-1].index("tests")
        rest = parts[i + 1 :]
        name = rest[0] if len(rest) > 1 else rest[0].removesuffix(".rs")  # tests/foo/main.rs or tests/foo.rs
        return f"--test {name}"
    return ""


def _crate_dir(path: str, roots: dict[str, Path] | None) -> str:
    """The folder of the nearest Cargo.toml above ``path`` (relative), or "" for the repository root."""
    if not roots:
        return ""
    parts = path.split("/")[:-1]
    for i in range(len(parts), 0, -1):
        rel = "/".join(parts[:i])
        for prefix, base in roots.items():
            if rel.startswith(prefix) and (base / rel[len(prefix) :] / "Cargo.toml").is_file():
                return rel
    return ""


def run_commands(hits: list[SelectedTest], limit: int = 25, roots: dict[str, Path] | None = None) -> list[str]:
    """Shell commands that run the selected tests, one per runner (and per Go package or Rust test target)."""
    py = [h for h in hits if h.node.file_path.endswith(".py")]
    go = [h for h in hits if h.node.file_path.endswith(".go")]
    rs = [h for h in hits if h.node.file_path.endswith(".rs")]
    js = [h for h in hits if h.node.file_path.endswith(_JS_EXTS)]
    out: list[str] = []
    if py:
        ids = list(dict.fromkeys(h.node_id for h in py))
        files = list(dict.fromkeys(h.node.file_path for h in py))
        out.append("pytest " + " ".join(ids) if len(ids) <= limit else "pytest " + " ".join(files))
    if go:
        by_dir: dict[str, list[str]] = {}
        for h in go:
            by_dir.setdefault(os.path.dirname(h.node.file_path) or ".", []).append(h.node.name)
        for d, names in by_dir.items():
            names = list(dict.fromkeys(n for n in names if _GO_TEST.match(n)))
            pattern = "^(" + "|".join(names) + ")$" if names else "."
            out.append(f"go test ./{d} -run '{pattern}'" if d != "." else f"go test . -run '{pattern}'")
    if rs:
        groups: dict[tuple[str, str], list[str]] = {}
        for h in rs:
            groups.setdefault((_crate_dir(h.node.file_path, roots), _rust_target(h.node.file_path)), []).append(h.node.name)
        for (crate, target), names in groups.items():
            cmd = "cargo test" + (f" --manifest-path {crate}/Cargo.toml" if crate else "") + (f" {target}" if target else "")
            out.append(cmd + " -- " + " ".join(dict.fromkeys(names)))  # libtest takes several name filters
    if js:
        files = list(dict.fromkeys(h.node.file_path for h in js))
        out.append("npx vitest run " + " ".join(files) + "   # or: npx jest " + " ".join(files))
    return out


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _name_pattern(name: str) -> re.Pattern[str] | None:
    leaf = _snake(name.rsplit(".", 1)[-1]).strip("_")
    if len(leaf) < 4:
        return None
    return re.compile(rf"(^|_){re.escape(leaf)}(_|$)")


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
    for suffix in (".test", ".spec"):
        base = base.replace(suffix + ".", ".")
    stem = base.split(".", 1)[0]
    return stem[5:] if stem.startswith("test_") else stem.removesuffix("_test")


def _all_tests(adapter: KuzuAdapter, rust: set[str]) -> list[NodeInfo]:
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method'] AND (n.is_test OR n.name STARTS WITH 'test' "
        "OR n.name STARTS WITH 'Test') RETURN n.id"
    )
    return [n for n in node_infos(adapter, [r[0] for r in rows]).values() if is_test_case(n, rust)]


def _fixture_users(
    adapter: KuzuAdapter, fixtures: dict[str, tuple[NodeInfo, float, int, bool]]
) -> list[tuple[NodeInfo, NodeInfo, float, int, bool]]:
    """(test, fixture, fixture score, fixture depth) for every test that takes a reached fixture as a parameter."""
    if not fixtures:
        return []
    names = {f.name for f, _, _, _ in fixtures.values()}
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method'] AND n.parameters IS NOT NULL "
        "AND (n.is_test OR n.file_path CONTAINS 'test') RETURN n.id, n.parameters"
    )
    params = {r[0]: ps for r in rows if (ps := set(_PARAM_NAME.findall(r[1] or ""))) & names}
    infos = node_infos(adapter, list(params))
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


_DEP_TYPES = ("CALLS", "EXTENDS", "IMPLEMENTS", "IMPORTS", "USES_TYPE")
_DEP_WEIGHTS = {"CALLS": 1.0, "EXTENDS": 1.0, "IMPLEMENTS": 1.0, "IMPORTS": 0.9, "USES_TYPE": 0.8}
_FRONTIER_CAP = 20_000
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
_MAX_MENTION_FILES = 400


def _dispatchable(name: str) -> bool:
    """A method an object's holder calls. A private one (``_parse_decls``) is called by its own class through
    ``self``, which the graph resolves, so an INSTANCE hop adds only noise: on click 0 of 144 such selections ran it.
    Dunder methods stay: the runtime calls them on the holder's behalf (``__call__``, ``__enter__``, ``__iter__``)."""
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def _public_method_counts(adapter: KuzuAdapter, class_ids: list[str]) -> dict[str, int]:
    """Class id -> its number of public methods. Holding an object of a class with many methods says little about
    which one runs, so the INSTANCE hop's confidence falls with the count."""
    if not class_ids:
        return {}
    rows = adapter.query(
        "MATCH (c:CodeNode)-[r:CodeRelation]->(m:CodeNode) WHERE c.id IN $ids AND r.type = 'DEFINES' "
        "AND m.kind = 'Method' RETURN c.id, m.name",
        {"ids": class_ids},
    )
    out: dict[str, int] = {}
    for cid, name in rows:
        if _dispatchable(name or ""):
            out[cid] = out.get(cid, 0) + 1
    return out


def _owners(adapter: KuzuAdapter, method_ids: list[str]) -> list[tuple[str, str]]:
    """(method id, id of the class, interface or enum that defines it)."""
    if not method_ids:
        return []
    rows = adapter.query(
        "MATCH (c:CodeNode)-[r:CodeRelation]->(m:CodeNode) WHERE m.id IN $ids AND r.type = 'DEFINES' "
        "AND c.kind IN $kinds RETURN m.id, c.id",
        {"ids": method_ids, "kinds": list(_TYPE_KINDS)},
    )
    return [(m, c) for m, c in rows]


def _importer_files(adapter: KuzuAdapter, classes: list[NodeInfo]) -> dict[str, set[str]]:
    """Class id -> the files that can name it: its own file, files that import it or its file, and files that import
    a file that does (a package ``__init__`` that re-exports it). Two queries for the whole level."""
    own = {c.id: f"{c.file_path}:{os.path.basename(c.file_path)}:File" for c in classes}
    rows = adapter.query(
        "MATCH (f:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE t.id IN $ids AND r.type = 'IMPORTS' RETURN t.id, f.id, f.file_path",
        {"ids": [*own, *own.values()]},
    )
    direct: dict[str, list[tuple[str, str]]] = {}
    for tid, fid, fp in rows:
        direct.setdefault(tid, []).append((fid, fp))
    again: dict[str, set[str]] = {}
    first = sorted({fid for _, fid, _ in rows})
    if first:
        for tid, fp in adapter.query(
            "MATCH (f:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE t.id IN $ids AND r.type = 'IMPORTS' RETURN t.id, f.file_path",
            {"ids": first},
        ):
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

    def __init__(self, adapter: KuzuAdapter, roots: dict[str, Path] | None) -> None:
        self.adapter = adapter
        self.roots = roots or {}
        self.lines: dict[str, list[str]] = {}
        self.symbols: dict[str, list[NodeInfo]] = {}

    def _symbols(self, path: str) -> list[NodeInfo]:
        if path not in self.symbols:
            rows = self.adapter.query(
                "MATCH (n:CodeNode) WHERE n.file_path = $p AND n.kind IN ['Function', 'Method', 'Class'] "
                "AND n.start_line IS NOT NULL RETURN n.id",
                {"p": path},
            )
            self.symbols[path] = sorted(
                node_infos(self.adapter, [r[0] for r in rows]).values(), key=lambda n: (n.start_line or 0, -(n.end_line or 0))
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
        for fid, meta in self.adapter.query("MATCH (n:CodeNode) WHERE n.id IN $ids RETURN n.id, n.metadata", {"ids": list(ids)}):
            try:
                reads = (json.loads(meta) if isinstance(meta, str) else meta or {}).get("name_reads")
            except (ValueError, AttributeError):
                reads = None
            if isinstance(reads, dict):
                out[ids[fid]] = reads
        return out

    def referrers(self, classes: list[NodeInfo]) -> list[tuple[str, str]]:
        """(symbol id, class id): the innermost function, method or class whose code reads the class's name.

        With the source (``roots``), each file is scanned for the name as a word. Without it, a Python file falls
        back to the name reads the build stored. The scan also counts string annotations (``ctx: "Context"``),
        which the parsed reads leave out: on click, the reads alone found 0.775 of the tests that run a function,
        the scan 0.865, at nearly the same precision (0.291 against 0.276).
        """
        classes = [c for c in classes if len(c.name) >= 3]
        if not classes:
            return []
        by_file: dict[str, list[NodeInfo]] = {}
        for cid, files in _importer_files(self.adapter, classes).items():
            cls = next(c for c in classes if c.id == cid)
            for path in sorted(files)[:_MAX_MENTION_FILES]:
                by_file.setdefault(path, []).append(cls)
        reads = {} if self.roots else self._name_reads([p for p in by_file if p.endswith(".py")])
        out: list[tuple[str, str]] = []
        for path, cands in sorted(by_file.items()):
            named: dict[str, list[NodeInfo]] = {}
            for c in cands:
                named.setdefault(c.name, []).append(c)
            hits: list[tuple[int, str]] = []
            if path in reads:
                hits = [(ln, name) for name in named for ln in reads[path].get(name, [])]
            elif self.roots:
                pattern = re.compile(r"(?<!\w)(" + "|".join(sorted(map(re.escape, named), key=len, reverse=True)) + r")\b")
                for i, text in enumerate(_lines(self.roots, path, self.lines), 1):
                    if not text.lstrip().startswith(("#", "//", "import ", "from ", "use ")):
                        hits.extend((i, name) for name in set(pattern.findall(text)))
            for line, name in hits:
                sym = self._enclosing(path, line)
                if sym is not None:
                    out.extend((sym.id, c.id) for c in named[name] if c.id != sym.id)
        return out


def dependents(
    adapter: KuzuAdapter,
    seeds: set[str],
    max_depth: int,
    roots: dict[str, Path] | None = None,
) -> dict[str, tuple[int, float, str, bool]]:
    """Everything that depends on ``seeds`` within ``max_depth`` hops: id -> (depth, path confidence, edge type,
    whether the path takes an INSTANCE hop). A node reached both ways keeps the path without one.

    The reverse search of ``trace`` (dependent edges, a base method for its overrides, a class for its constructor),
    plus two hops the graph has no edge for: a method to its class (INSTANCE: whoever holds an instance may run it)
    and a class to the code that names it (MENTION, read from the source when ``roots`` are given).

    A path takes at most one INSTANCE hop. A second one says "holds an object that holds an object of this class",
    which selects nearly every test: in the fixture shop it reaches a ``ping`` test from ``Cart.total``, through a
    client whose other method takes a cart.
    """
    from code_intel.advanced.trace import EdgeInfo, _expand

    # state: (node, an INSTANCE hop already used on the path)
    best: dict[tuple[str, bool], tuple[int, float, str]] = {(s, False): (0, 1.0, "") for s in seeds}
    kinds: dict[str, str] = {}
    mentions = _Mentions(adapter, roots)
    mentioned: set[str] = set()
    frontier: set[tuple[str, bool]] = set(best)
    for depth in range(1, max_depth + 1):
        if not frontier:
            break
        ids = {n for n, _ in frontier}
        edges = list(_expand(adapter, ids, False, _DEP_TYPES, kinds))
        infos = node_infos(adapter, list(ids))
        free_methods = [i for i, n in infos.items() if n.kind == "Method" and (i, False) in frontier and _dispatchable(n.name)]
        owners = _owners(adapter, free_methods)
        sizes = _public_method_counts(adapter, sorted({cid for _, cid in owners}))
        for mid, cid in owners:
            kinds[cid] = "Class"
            conf = _INSTANCE_CONF * min(1.0, _INSTANCE_FULL_AT / max(1, sizes.get(cid, 1)))
            edges.append((cid, mid, EdgeInfo(INSTANCE, conf, None)))
        classes = [n for i, n in infos.items() if n.kind in _TYPE_KINDS and i not in mentioned]
        mentioned |= {c.id for c in classes}
        for sid, cid in mentions.referrers(classes):
            edges.append((sid, cid, EdgeInfo(MENTION, _MENTION_CONF, None)))
        nxt: set[tuple[str, bool]] = set()
        for src, dst, info in edges:
            for flag in (False, True):
                if (dst, flag) not in frontier:
                    continue
                if info.type == INSTANCE and flag:
                    continue  # one INSTANCE hop per path
                state = (src, flag or info.type == INSTANCE)
                conf = best[(dst, flag)][1] * info.confidence * _DEP_WEIGHTS.get(info.type, 1.0)
                old = best.get(state)
                if old is None:
                    best[state] = (depth, conf, info.type)
                    if kinds.get(src) != "File":  # nothing depends on a file's code through the file
                        nxt.add(state)
                elif old[0] > 0 and conf > old[1]:
                    best[state] = (old[0], conf, info.type)
        # a node reached without an INSTANCE hop needs no second visit with one
        frontier = {st for st in nxt if not (st[1] and (st[0], False) in best)}
        if len(frontier) > _FRONTIER_CAP:
            frontier = set(sorted(frontier)[:_FRONTIER_CAP])
    out: dict[str, tuple[int, float, str, bool]] = {}
    for (node, flag), (d, conf, etype) in best.items():
        if d == 0:
            continue
        old = out.get(node)
        if old is None or (flag, d, -conf) < (old[3], old[0], -old[1]):
            out[node] = (d, conf, etype, flag)
    seed_ids = set(seeds)
    return {k: v for k, v in out.items() if k not in seed_ids}


def _fixture_types(adapter: KuzuAdapter) -> dict[str, list[tuple[NodeInfo, set[str]]]]:
    """Fixture name -> [(fixture, ids of the classes it constructs)]: what a test's parameter of that name holds."""
    rows = adapter.query(
        "MATCH (f:CodeNode)-[r:CodeRelation]->(c:CodeNode) WHERE f.kind IN ['Function', 'Method'] AND "
        "f.decorators CONTAINS 'fixture' AND r.type = 'CALLS' AND c.kind = 'Class' RETURN f.id, c.id"
    )
    classes: dict[str, set[str]] = {}
    for fid, cid in rows:
        classes.setdefault(fid, set()).add(cid)
    out: dict[str, list[tuple[NodeInfo, set[str]]]] = {}
    for fid, info in node_infos(adapter, list(classes)).items():
        out.setdefault(info.name, []).append((info, classes[fid]))
    return out


def _methods_of(adapter: KuzuAdapter, class_ids: set[str]) -> dict[str, dict[str, str]]:
    """class id -> {method name: method id}, own methods first, then those of up to two levels of bases."""
    out: dict[str, dict[str, str]] = {c: {} for c in class_ids}
    owner = {c: c for c in class_ids}
    frontier = set(class_ids)
    for _ in range(3):
        if not frontier:
            break
        for cid, mid, name in adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(m:CodeNode) WHERE c.id IN $ids AND r.type = 'DEFINES' AND "
            "m.kind = 'Method' RETURN c.id, m.id, m.name",
            {"ids": list(frontier)},
        ):
            out[owner[cid]].setdefault(name, mid)
        bases = adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE c.id IN $ids AND r.type = 'EXTENDS' RETURN c.id, b.id",
            {"ids": list(frontier)},
        )
        frontier = set()
        for cid, bid in bases:
            if bid not in owner:
                owner[bid] = owner[cid]
                frontier.add(bid)
    return out


def _in_scope(test: NodeInfo, fixture: NodeInfo) -> bool:
    if os.path.basename(fixture.file_path) != "conftest.py":
        return test.file_path == fixture.file_path
    scope = os.path.dirname(fixture.file_path)
    return not scope or test.file_path.startswith(scope + "/")


def _lines(roots: dict[str, Path], path: str, cache: dict[str, list[str]]) -> list[str]:
    if path not in cache:
        cache[path] = []
        for prefix in sorted(roots, key=len, reverse=True):
            if path.startswith(prefix):
                try:
                    cache[path] = (roots[prefix] / path[len(prefix) :]).read_text(errors="replace").splitlines()
                except OSError:
                    pass
                break
    return cache[path]


def select_tests(
    adapter: KuzuAdapter,
    targets: list[NodeInfo],
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    roots: dict[str, Path] | None = None,
) -> list[SelectedTest]:
    """Ranked tests for ``targets`` (each test once, at its best signal)."""
    from code_intel.advanced.resolve import members

    best: dict[str, SelectedTest] = {}

    def offer(hit: SelectedTest) -> None:
        old = best.get(hit.node.id)
        if old is None or hit.rank() < old.rank():
            best[hit.node.id] = hit

    rust = rust_tests(adapter)
    seeds: set[str] = set()
    for t in targets:
        seeds.add(t.id)
        seeds.update(members(adapter, t))
        if is_test_case(t, rust):
            offer(SelectedTest(t, 1.0, "is the test", 0, t.qualified))
    deps = dependents(adapter, seeds, max_depth, roots)
    infos = node_infos(adapter, list(deps))
    label = targets[0].qualified if len(targets) == 1 else f"{len(targets)} changed symbols"
    test_side = [i for i in deps if infos.get(i) and (infos[i].is_test or is_test_file(infos[i].file_path))]
    decos = (
        dict(
            adapter.query(
                "MATCH (n:CodeNode) WHERE n.id IN $ids AND n.decorators IS NOT NULL RETURN n.id, n.decorators",
                {"ids": test_side},
            )
        )
        if test_side
        else {}
    )
    fixtures: dict[str, tuple[NodeInfo, float, int, bool]] = {}
    for nid, (depth, conf, via, may) in deps.items():
        info = infos.get(nid)
        if info is None:
            continue
        score = conf * _HOP_DECAY ** max(0, depth - 1)
        if is_test_case(info, rust):
            # a JS/TS test file reached through its import of the code: the file is the unit the runner takes
            reason = "imports" if info.kind == "File" and via == "IMPORTS" else "calls"
            offer(SelectedTest(info, score, reason, depth, label, may))
        elif (
            info.kind in ("Function", "Method")
            and "fixture" in str(decos.get(nid) or "")
            and (nid not in fixtures or score > fixtures[nid][1])
        ):
            fixtures[nid] = (info, score, depth, may)
    for test, fixture, score, depth, may in _fixture_users(adapter, fixtures):
        offer(SelectedTest(test, score * _FIXTURE_FACTOR, "fixture", depth + 1, fixture.name, may))

    # Fixture-typed receivers: a test's ``runner`` parameter holds what the ``runner`` fixture constructs, so
    # ``runner.invoke(...)`` in its body reaches that class's ``invoke`` (the graph cannot type the parameter).
    tests = _all_tests(adapter, rust)
    if roots:
        typed = _fixture_types(adapter)
        if typed:
            methods = _methods_of(adapter, {c for entries in typed.values() for _, cs in entries for c in cs})
            params = dict(
                adapter.query(
                    "MATCH (n:CodeNode) WHERE n.id IN $ids AND n.parameters IS NOT NULL RETURN n.id, n.parameters",
                    {"ids": [t.id for t in tests]},
                )
            )
            cache: dict[str, list[str]] = {}
            reach = {**deps, **dict.fromkeys(seeds, (0, 1.0, "", False))}
            for t in tests:
                names = set(_PARAM_NAME.findall(params.get(t.id) or "")) & typed.keys()
                if not names or not t.start_line:
                    continue
                body = "\n".join(_lines(roots, t.file_path, cache)[t.start_line - 1 : t.end_line or t.start_line])
                for pname in names:
                    for fixture, class_ids in typed[pname]:
                        if not _in_scope(t, fixture):
                            continue
                        for called in set(re.findall(rf"\b{re.escape(pname)}\s*\.\s*([A-Za-z_]\w*)\s*\(", body)):
                            for cid in class_ids:
                                mid = methods.get(cid, {}).get(called)
                                if mid and mid in reach:
                                    depth, conf, _, may = reach[mid]
                                    offer(
                                        SelectedTest(
                                            t,
                                            conf * _FIXTURE_FACTOR * _HOP_DECAY**depth,
                                            "fixture call",
                                            depth + 1,
                                            f"{pname}.{called}",
                                            may,
                                        )
                                    )

    # Name and file heuristics (only tests the graph did not already select).
    for target in targets:
        pattern = _name_pattern(target.qualified if target.kind != "File" else _module_stem(target.file_path))
        for t in tests:
            if t.id in best:
                continue
            leaf = _snake(t.qualified.rsplit(".", 1)[-1])
            if pattern is not None and pattern.search(leaf):
                offer(SelectedTest(t, _NAME_SCORE, "name", None, target.qualified))
    stems = {stem for t in targets for stem in _target_stems(t)}
    for hit in best.values():
        hit.named = _file_named_after(hit.node.file_path, stems)
    # Ranked by hop distance (the tests closest to the code first), then by path confidence. Paths through an object
    # of a class (INSTANCE) come after the direct ones, and name guesses, with no path, come last. Guesses from a
    # test file named after the module, or from a test file that imports it, were dropped: on click they were right
    # for 41 of 1,096 and 2 of 864 selections.
    return sorted(best.values(), key=lambda h: (*h.rank(), h.node.file_path, h.node.start_line or 0))


def changed_ranges(repo: Path, spec: str | None) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    """(path, head-side line ranges) for each file a diff touches, read the way ``code-intel review`` reads a range.

    ``spec`` as in ``review``: None or "HEAD" = uncommitted changes, ``A`` = A against the working tree, ``A..B``,
    ``A...B`` (from the merge base, as a PR shows it). A pure deletion keeps the line it happened at, so the symbol
    around it is still selected. A deleted file has no head side and is left out.
    """
    from code_intel.review.engine import parse_range
    from code_intel.review.linemap import git_diff
    from code_intel.review.snapshot import WORKTREE, resolve_ref

    base, head = parse_range(repo, None if spec in (None, "", "HEAD") else spec)
    diff = git_diff(repo, resolve_ref(repo, base), head if head == WORKTREE else resolve_ref(repo, head))
    out = []
    for f in diff.files:
        if not f.new_path:
            continue
        spans = tuple((max(1, h.new_start), max(1, h.new_start) + max(h.new_len, 1) - 1) for h in f.hunks)
        out.append((f.new_path, spans))
    return out


def _diff_targets(adapter: KuzuAdapter, repo: Path, spec: str | None) -> tuple[list[NodeInfo], list[str]]:
    """The innermost symbols whose lines a diff touches, and changed files with no symbol in the graph."""
    changes = changed_ranges(repo, spec)
    files = [path for path, _ in changes]
    if not files:
        return [], []
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.file_path IN $files AND n.kind IN ['Function', 'Method', 'Class', 'Component', "
        "'Hook', 'Constant', 'Endpoint'] RETURN n.id",
        {"files": files},
    )
    infos = list(node_infos(adapter, [r[0] for r in rows]).values())
    by_file: dict[str, list[NodeInfo]] = {}
    for n in infos:
        by_file.setdefault(n.file_path, []).append(n)
    targets: dict[str, NodeInfo] = {}
    unmapped: list[str] = []
    for path, spans in changes:
        nodes = by_file.get(path, [])
        hit = False
        for lo, hi in spans:
            around = [n for n in nodes if n.start_line and (n.end_line or n.start_line) >= lo and n.start_line <= hi]
            # innermost: drop a class when one of its methods is in the hunk too
            inner = [
                n
                for n in around
                if not any(
                    o is not n and (o.start_line or 0) >= (n.start_line or 0) and (o.end_line or 0) <= (n.end_line or 0) for o in around
                )
            ]
            for n in inner:
                targets[n.id] = n
                hit = True
        if not hit:
            file_rows = node_infos(adapter, [f"{path}:{os.path.basename(path)}:File"])
            if file_rows and not is_test_file(path):
                targets.update(file_rows)
            elif not file_rows:
                unmapped.append(path)
    return list(targets.values()), unmapped


def tests_for(
    adapter: KuzuAdapter,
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
            changed, result.unmapped_files = _diff_targets(adapter, Path(repo), diff)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            # review's helpers: ValueError for a refused or unknown ref, RuntimeError when git fails
            result.error = str(exc)
            return result
        if len(changed) > _MAX_DIFF_TARGETS:
            result.error = (
                f"the diff touches {len(changed)} symbols; selecting for the first {_MAX_DIFF_TARGETS} "
                "(narrow the ref for an exact selection)"
            )
            changed = changed[:_MAX_DIFF_TARGETS]
        targets.extend(changed)
    result.targets = targets
    if targets:
        result.hits = select_tests(adapter, targets, max_depth=max_depth, roots=roots)
        result.commands = run_commands(result.hits, roots=roots)
        result.closest_commands = run_commands(result.hits[:CLOSEST_N], limit=CLOSEST_N, roots=roots)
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


def format_tests_for(result: SelectionResult, *, token_budget: int = DEFAULT_TOKEN_BUDGET, max_tests: int = 25) -> str:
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
    if len(hits) > CLOSEST_N:
        budget.add(f"\nRun the closest {CLOSEST_N} first:\n" + "\n".join(f"  {c}" for c in result.closest_commands))
        budget.add(f"Then all {len(hits)}:\n" + "\n".join(f"  {c}" for c in result.commands))
    else:
        budget.add("\nRun:\n" + "\n".join(f"  {c}" for c in result.commands))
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
