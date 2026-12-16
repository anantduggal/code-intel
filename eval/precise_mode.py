"""Grade precise mode (`code-intel build --scip`). On Python, two graders that are neither pyright nor Jedi
(scip-python is built on pyright, and a grader must stay independent of what it grades); in any language, a report of
what one index changes in one repository's graph (`index`).

PyCG micro-benchmark: 696 small programs whose call graphs were written by hand and checked by running them
(vitsalis/PyCG at 855432172f91, Apache-2.0):

    git clone https://github.com/vitsalis/PyCG /tmp/PyCG && git -C /tmp/PyCG checkout 855432172f91
    npm install -g @sourcegraph/scip-python                      # MIT
    uv run python eval/precise_mode.py pycg --bench /tmp/PyCG/evaluation/micro-benchmark/snippets --out pycg.json

Human labels (eval/labels): the three labelled repositories, at the labels' commits, side by side in one folder:

    git clone -q --depth 1 --branch 8.1.8 https://github.com/pallets/click /tmp/src/click
    git clone -q --depth 1 --branch v13.9.4 https://github.com/Textualize/rich /tmp/src/rich
    git worktree add /tmp/src/code-intel d5d1d2c
    uv run python eval/precise_mode.py labels --src /tmp/src --out labels.json

Each case or repository is indexed with scip-python (`--scip-python`, default `scip-python`; e.g. `"node
/path/to/scip-python/index.js"`), its graph built with code-intel's language phases in-process, and scored three or
four ways: tree-sitter alone (`ts`), scip-python alone (`scip`), their union, and precise mode itself (`overlay`:
`apply_scip_overlay` on the tree-sitter graph, the code path of `build --scip`). A repository laid out under `src/`
gets a `pyrightconfig.json` naming it, without which scip-python cannot resolve the package's own imports (click: 484
call edges instead of 1,720).

Any language (`index`): the graph of every installed plug-in, then the overlay, as `build --scip` runs it. It reports
the timings, the coverage and the outcomes; the added edges by cause; every replaced edge with its source line; and a
seeded sample of new pairs, each to be checked by reading the source. Java, with a scip-java index made at the
repository root (its Maven or Gradle integration, or its javac plug-in over the sources):

    uv run python eval/precise_mode.py index --repo commons-lang --scip index.scip --out commons-lang.json

Agreement with javac before and after is the Java oracle's score (eval/oracle/java_scip.py) of a build without and with
the index. It is not independent: scip-java is javac, and the overlay takes its answers:

    code-intel build --repo commons-lang --db plain/graph.db
    code-intel build --repo commons-lang --db precise/graph.db --scip index.scip
    uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph plain
    uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph precise

TypeScript, whose plug-in parses the `--frontend` repository: an index of it, or of one package of it (scip-typescript
run in the package's folder), lands where the graph mounts that folder:

    scip-typescript index --cwd query/packages/query-core --output query-core.scip    # Apache-2.0
    uv run python eval/precise_mode.py index --repo empty --frontend query --scip query-core.scip --out query-core.json

Naming, PyCG's micro-benchmark rules: module = path without .py, '/' -> '.', '.__init__' dropped; a definition is
module + its enclosing classes and functions + its name; a call to class C is C.__init__ when C defines one; calls in
a class body or at top level belong to the module. The label sheets name symbols `module:Qualified.name` and a call to
a class targets the class, as code-intel's graph does.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.scip.decode import (
    Document,
    Occurrence,
    ScipIndex,
    descriptor_class,
    descriptor_name,
    is_local,
    load_index,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Edge
    from code_intel.scip.overlay import OverlayStats

LABELS = Path(__file__).resolve().parent / "labels"
LABEL_REPOS = ("click", "rich", "code-intel")
# The index-alone arm reads calls its own way (Python only, the call's parenthesis up to two lines on), not by the
# overlay's rules: it is a baseline for them, not a copy.
_CALL = re.compile(r"\s*\(")
_DECORATOR = re.compile(r"@\s*[\w.]*$")
_DEF = re.compile(r"\b(?:def|class)\s+$")  # a (re)definition an indexer records as a reference: not a call
# scratch repositories for the cases are made with git, which must not read the user's configuration or templates
_GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
_PYCG_ARMS = ("ts", "scip", "union", "overlay")


def mod_of(rel: str) -> str:
    """A file's module name, PyCG's way: the path without .py, '/' as '.', a package's ``__init__`` dropped."""
    return rel.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


def _read_lines(path: Path) -> list[str] | None:
    try:
        return path.read_text(errors="replace").splitlines()
    except OSError:
        return None


# -- scip-python alone ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Definition:
    path: str
    kind: str  # "method" or "type"
    name: str
    enclosing: tuple[int, int, int, int] | None
    line: int  # 0-based


def _first_definitions(index: ScipIndex) -> dict[str, _Definition]:
    """Each function, method and class symbol at its first definition (nested functions included)."""
    defs: dict[str, _Definition] = {}
    for doc in index.documents:
        for o in doc.occurrences:
            if o.is_definition and o.symbol and not is_local(o.symbol) and o.symbol not in defs:
                kind = descriptor_class(o.symbol)
                if kind in ("method", "type"):
                    defs[o.symbol] = _Definition(doc.path, kind, descriptor_name(o.symbol), o.enclosing, o.line)
    return defs


def _strictly_inside(inner: tuple[int, int, int, int], outer: tuple[int, int, int, int]) -> bool:
    return (outer[0], outer[1]) <= (inner[0], inner[1]) and (inner[2], inner[3]) <= (outer[2], outer[3]) and outer != inner


def _extent(r: tuple[int, int, int, int]) -> tuple[int, int]:
    return (r[2] - r[0], r[3] - r[1])


class _IndexNames:
    """An index's own definitions, named the way a ground truth names them: module + ``sep`` + the enclosing classes and
    functions + the name ('.' for PyCG, ':' for the label sheets)."""

    def __init__(self, index: ScipIndex, sep: str) -> None:
        self.defs = _first_definitions(index)
        self.ranges: dict[str, list[tuple[tuple[int, int, int, int], str]]] = defaultdict(list)  # path -> (range, symbol)
        for sym, d in self.defs.items():
            if d.enclosing is not None:
                self.ranges[d.path].append((d.enclosing, sym))
        self.names = {sym: mod_of(d.path) + sep + ".".join(self._chain(sym)) for sym, d in self.defs.items()}
        self.inits = {
            sym: s2
            for sym in self.defs
            if self.defs[sym].kind == "type"
            for s2 in self.defs
            if self.defs[s2].name == "__init__" and s2.startswith(sym)
        }

    def _chain(self, sym: str) -> list[str]:
        """The names of the definitions around a definition, outermost first, then its own."""
        d = self.defs[sym]
        if d.enclosing is None:
            return [d.name]
        enclosing = d.enclosing
        outer = [(_extent(r), other) for r, other in self.ranges[d.path] if other != sym and _strictly_inside(enclosing, r)]
        outer.sort(key=lambda t: t[0], reverse=True)
        return [self.defs[o].name for _extent_, o in outer] + [d.name]

    def references(self, doc: Document) -> Iterator[Occurrence]:
        """The document's uses of the index's own definitions."""
        for o in doc.occurrences:
            if not o.is_definition and o.symbol and not is_local(o.symbol) and o.symbol in self.defs:
                yield o

    def caller_of(self, path: str, line: int, col: int) -> str:
        """The innermost function around a position, else the module."""
        best: tuple[tuple[int, int], str] | None = None
        for r, sym in self.ranges[path]:
            # a definition's range starts at its decorators, but they run in the scope around it
            if self.defs[sym].kind == "method" and (r[0], r[1]) <= (line, col) <= (r[2], r[3]) and self.defs[sym].line <= line:
                if best is None or _extent(r) < best[0]:
                    best = (_extent(r), sym)
        return self.names[best[1]] if best else mod_of(path)

    def target(self, sym: str, class_calls: str, notes: Counter) -> str | None:
        """A call's target: with ``class_calls`` 'init', a class's ``__init__`` (None when it has none)."""
        if self.defs[sym].kind != "type" or class_calls != "init":
            return self.names[sym]
        if sym not in self.inits:
            notes["class_call_without_init"] += 1
            return None
        return self.names[self.inits[sym]]


def _is_call(o: Occurrence, lines: list[str]) -> bool:
    text = lines[o.line] if o.line < len(lines) else ""
    after = text[o.end_col :] + "\n" + "\n".join(lines[o.line + 1 : o.line + 3])
    before = text[: o.col]
    return not _DEF.search(before) and bool(_CALL.match(after) or (_DECORATOR.search(before) and not after.startswith(".")))


def scip_call_edges(
    index_path: Path, root: Path, *, sep: str = ".", class_calls: str = "init", refs: set[tuple[str, str]] | None = None
) -> tuple[set[tuple[str, str]], Counter]:
    """The index's own call graph, by its own definitions (nested functions included). ``sep`` joins module and
    qualified name ('.' PyCG, ':' the label sheets); ``class_calls`` 'init' names a call to C ``C.__init__`` (PyCG),
    'class' names it C; ``refs``, when given, collects every non-definition use (a value reference counts there)."""
    index = load_index(index_path)
    names = _IndexNames(index, sep)
    notes: Counter = Counter()
    edges: set[tuple[str, str]] = set()
    for doc in index.documents:
        lines = _read_lines(root / doc.path)
        if lines is None:
            notes["document_missing"] += 1
            continue
        for o in names.references(doc):
            if refs is not None:
                refs.add((names.caller_of(doc.path, o.line, o.col), names.names[o.symbol]))
            target = names.target(o.symbol, class_calls, notes) if _is_call(o, lines) else None
            if target is not None:
                edges.add((names.caller_of(doc.path, o.line, o.col), target))
    return edges, notes


# -- code-intel's graph, alone and with the overlay ---------------------------------------------------------------


def graph(root: Path) -> KnowledgeGraph:
    """The language phases' graph of ``root``: files, symbols, imports and the plug-ins' calls."""
    from pipeline.call_tracer import trace_calls
    from pipeline.file_walker import DEFAULT_EXTENSIONS, walk_repo
    from pipeline.import_resolver import resolve_imports
    from pipeline.parser import parse_repo

    g = walk_repo(root, extensions=frozenset(DEFAULT_EXTENSIONS))
    g, symtab = parse_repo(g, root)
    g = resolve_imports(g, symtab, root)
    return trace_calls(g, symtab, root)


def precise_graph(root: Path, index: Path) -> tuple[KnowledgeGraph, OverlayStats]:
    """:func:`graph` with precise mode's overlay of ``index`` laid over it, and the overlay's stats."""
    from code_intel.scip.overlay import apply_scip_overlay

    g = graph(root)
    return g, apply_scip_overlay(g, index, root)


def languages_graph(root: Path, frontend: Path | None = None) -> KnowledgeGraph:
    """The language phases' graph of ``root`` (and of a ``--frontend`` repository) through every installed plug-in
    (Java, TypeScript, Go, Rust ...), as a build makes it before precise mode's overlay."""
    from pipeline.build import build_languages, legacy_plans
    from pipeline.languages import load_plugins

    return build_languages(legacy_plans(root, frontend, load_plugins(), disabled=set())).graph


def _mounted_file(mounts: dict[Path, str], path: str) -> Path:
    """The file a graph path names: in the repository mounted at the longest prefix of it."""
    root, mount = max(((r, m) for r, m in mounts.items() if path.startswith(m)), key=lambda rm: len(rm[1]))
    return root / path.removeprefix(mount)


# -- any language: what the overlay does to a repository's graph ---------------------------------------------------


def _call_line(e: Edge) -> int:
    return (e.metadata or {}).get("call_line") or 0


class _EdgeChanges:
    """What the overlay did to a graph's CALLS edges (``plain`` before, ``after`` after), with each edge's source line,
    so it can be checked by reading the source."""

    def __init__(self, g: KnowledgeGraph, mounts: dict[Path, str], plain: list[Edge], after: list[Edge]) -> None:
        self.g, self.mounts, self.plain, self.after = g, mounts, plain, after
        old, now = {id(e) for e in plain}, {id(e) for e in after}
        self.added = [e for e in after if id(e) not in old]
        self.replaced = [e for e in plain if id(e) not in now]
        self._pairs = {(e.source_id, e.target_id) for e in plain}
        self._site_callers: dict[tuple[str, int, str], str] = {}  # (file, line, callee) -> the plug-in's caller
        for e in plain:
            if (path := self._file(e.source_id)) is not None:
                self._site_callers.setdefault((path, _call_line(e), e.target_id), e.source_id)
        self._lines: dict[str, list[str]] = {}

    def _file(self, node_id: str) -> str | None:
        n = self.g.get_node(node_id)
        return n.file_path if n is not None else None

    def _kind(self, node_id: str) -> str:
        n = self.g.get_node(node_id)
        return n.kind.name if n is not None else "?"

    def cause(self, e: Edge) -> str:
        """Why the plug-in did not have an added edge: the pair was linked at another line (a plug-in that writes one
        edge per caller and callee), the call was linked from another caller (a caller convention), or the pair is new
        (by caller and callee kind)."""
        if (e.source_id, e.target_id) in self._pairs:
            return "pair linked at another line"
        other = self._site_callers.get((self._file(e.source_id) or "", _call_line(e), e.target_id))
        if other is not None and other != e.source_id:
            return f"call linked from another caller ({self._kind(other)} in the plug-in)"
        return f"new pair {self._kind(e.source_id)} -> {self._kind(e.target_id)}"

    def pairs_with_more_than_one_edge(self) -> dict[str, int]:
        """Where a plug-in writes one edge per caller and callee (Java, TS), the overlay must not add a second: pairs
        with more than one edge, before and after (other stages may have made some before)."""
        from code_intel.scip.overlay import writes_one_edge_per_pair

        def count(edges: list[Edge]) -> int:
            """Pairs with more than one edge, in files of such plug-ins."""
            pairs = Counter((e.source_id, e.target_id) for e in edges if writes_one_edge_per_pair(self._file(e.source_id) or ""))
            return sum(1 for c in pairs.values() if c > 1)

        return {"plain": count(self.plain), "precise": count(self.after)}

    def where(self, e: Edge) -> dict:
        """An edge as a row to check by hand: caller, callee, file:line, and that line's source."""
        path, line = self._file(e.source_id) or "", _call_line(e)
        if path not in self._lines:
            self._lines[path] = _read_lines(_mounted_file(self.mounts, path)) or []
        lines = self._lines[path]
        text = lines[line - 1].strip() if 0 < line <= len(lines) else ""
        return {"caller": e.source_id, "callee": e.target_id, "at": f"{path}:{line}", "source": text}


def _call_like_edges(g: KnowledgeGraph) -> list[Edge]:
    """The edges plug-ins write for calls: CALLS, and the TS plug-in's RENDERS (a JSX tag) and USES_HOOK."""
    from code_intel.constants import EdgeType

    return [e for t in (EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK) for e in g.get_edges(edge_type=t)]


def _repositories(args: argparse.Namespace) -> tuple[Path, Path | None, dict[Path, str]]:
    """The root repository, the ``--frontend`` one if given, and where the graph mounts each."""
    root: Path = args.repo.resolve()
    frontend: Path | None = args.frontend.resolve() if args.frontend else None
    return root, frontend, {root: "", **({frontend: "frontend/"} if frontend else {})}


def run_index(args: argparse.Namespace) -> dict:
    """Lay one SCIP index over one repository's graph and report what changed: the timings, the coverage and the
    outcomes; the added edges by cause (:meth:`_EdgeChanges.cause`); every replaced edge with its source line; and a
    seeded sample of new pairs, each to be checked by reading the source."""
    from code_intel.scip.overlay import apply_scip_overlay

    root, frontend, mounts = _repositories(args)
    t0 = time.perf_counter()
    g = languages_graph(root, frontend)
    t1 = time.perf_counter()
    index = load_index(args.scip)
    t2 = time.perf_counter()
    plain = _call_like_edges(g)
    stats = apply_scip_overlay(g, index, root, mounts)
    t3 = time.perf_counter()
    changes = _EdgeChanges(g, mounts, plain, _call_like_edges(g))
    causes = [(e, changes.cause(e)) for e in changes.added]
    new_pairs = [e for e, cause in causes if cause.startswith("new pair ")]
    sample = random.Random(args.seed).sample(new_pairs, min(args.sample, len(new_pairs)))
    report = {
        "repo": (frontend or root).name,
        "index": {"tool": f"{index.tool} {index.version}".strip(), "documents": len(index.documents)},
        "seconds": {"graph": round(t1 - t0, 2), "read_index": round(t2 - t1, 2), "overlay": round(t3 - t2, 2)},
        "overlay": stats.summary(),
        "outcomes": {
            k: getattr(stats, k, None)
            for k in ("call_sites", "confirmed", "added", "replaced", "kept", "unmapped_callee", "implicit_constructor")
        },
        "coverage": {"covered": stats.covered, "expected": stats.files_expected, "stale": len(stats.stale)},
        "calls_edges": {"plain": len(plain), "precise": len(changes.after), "added": len(changes.added), "replaced": len(changes.replaced)},
        "added_by_cause": dict(Counter(cause for _e, cause in causes).most_common()),
        "pairs_with_more_than_one_edge": changes.pairs_with_more_than_one_edge(),
        "replaced_edges": [changes.where(e) for e in changes.replaced],
        "sample_of_new_pairs": sorted((changes.where(e) for e in sample), key=lambda w: w["at"]),
    }
    print(stats.summary())
    print("seconds:", report["seconds"], "| added by cause:", report["added_by_cause"])
    print("pairs with more than one edge (one-edge-per-pair plug-ins):", report["pairs_with_more_than_one_edge"])
    return report


# -- naming the graph's edges as the ground truths do ---------------------------------------------------------------


def pycg_names(g: KnowledgeGraph) -> tuple[set[tuple[str, str]], set[str]]:
    """The graph's CALLS edges in PyCG's names, and the names the graph can hold."""
    from code_intel.constants import EdgeType, NodeKind

    def name(nid: str, as_target: bool) -> str | None:
        n = g.get_node(nid)
        if n is None:
            return None
        mod = mod_of(n.file_path)
        if n.kind == NodeKind.FILE:
            return None if as_target else mod
        qual = nid.rsplit(":", 2)[1]
        if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD):
            return f"{mod}.{qual}"
        if n.kind == NodeKind.CLASS:
            if not as_target:
                return mod  # a class body's calls belong to the module
            init = g.get_node(f"{n.file_path}:{qual}.__init__:{NodeKind.METHOD}")
            return f"{mod}.{qual}.__init__" if init is not None else None
        return None

    edges = set()
    for e in g.get_edges(edge_type=EdgeType.CALLS):
        s, t = name(e.source_id, False), name(e.target_id, True)
        if s and t:
            edges.add((s, t))
    nameable = {mod_of(n.file_path) for n in g.iter_nodes() if n.kind == NodeKind.FILE}
    nameable |= {
        f"{mod_of(n.file_path)}.{n.id.rsplit(':', 2)[1]}" for n in g.iter_nodes() if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD)
    }
    return edges, nameable


def label_names(g: KnowledgeGraph) -> set[tuple[str, str]]:
    """The graph's CALLS edges in the label sheets' names (`module:Qualified.name`, a file as its module)."""
    from code_intel.constants import EdgeType, NodeKind

    def name(nid: str) -> str | None:
        n = g.get_node(nid)
        if n is None:
            return None
        return mod_of(n.file_path) if n.kind == NodeKind.FILE else f"{mod_of(n.file_path)}:{nid.rsplit(':', 2)[1]}"

    out = set()
    for e in g.get_edges(edge_type=EdgeType.CALLS):
        s, t = name(e.source_id), name(e.target_id)
        if s and t:
            out.add((s, t))
    return out


def index_with_scip_python(root: Path, out: Path, scip_python: str, project: str, timeout: int) -> float:
    """Index ``root`` into ``out``; returns seconds. The environment list is empty: only the code's own symbols
    count here, and listing installed packages would make the run depend on the machine."""
    env_json = out.with_suffix(".env.json")
    env_json.write_text("[]")
    if (root / "src").is_dir() and not (root / "pyrightconfig.json").exists():
        (root / "pyrightconfig.json").write_text('{"extraPaths": ["src"]}\n')
        print(f"  {root.name}: wrote pyrightconfig.json (src layout)", file=sys.stderr)
    t0 = time.time()
    r = subprocess.run(
        [
            *shlex.split(scip_python),
            "index",
            "--project-name",
            project,
            "--project-version",
            "0",
            "--environment",
            str(env_json),
            "--output",
            str(out),
            "--quiet",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if r.returncode:
        raise RuntimeError(f"scip-python failed on {root}: {r.stderr[-400:]}")
    return time.time() - t0


# -- the PyCG micro-benchmark ---------------------------------------------------------------------------------------


def _inside(name: str, tops: set[str]) -> bool:
    """Is this PyCG name one of the program's own definitions (not a builtin or ``<...>``)?"""
    return not name.startswith("<") and name.split(".")[0] in tops


def _own_edges(edges: set[tuple[str, str]], tops: set[str]) -> set[tuple[str, str]]:
    """The edges between two of the program's own definitions: the only ones the benchmark grades."""
    return {(s, t) for s, t in edges if _inside(s, tops) and _inside(t, tops)}


def _scratch_copy(case: Path, work: Path) -> Path:
    """A fresh git repository holding the case's program (an indexer and the build both expect one)."""
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(case, work, ignore=shutil.ignore_patterns("callgraph.json", "README.md"))
    env = dict(os.environ, **_GIT_ENV)
    subprocess.run(["git", "init", "-q", "--template=", str(work)], check=True, env=env)
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, env=env)
    return work


@dataclass
class _PycgRun:
    """One run of the micro-benchmark: each case scored four ways, and what the run as a whole spent."""

    scip_python: str
    keep: bool
    stale: list[str] = field(default_factory=list)
    overlay_seconds: list[float] = field(default_factory=list)
    scip_seconds: float = 0.0

    def case(self, case: Path, scratch: Path) -> dict:
        """One case's row: its truth size, any error, and each arm's true positives, false positives and misses."""
        cat, cname = case.parent.name, case.name
        work = _scratch_copy(case, scratch / f"{cat}__{cname}")
        tops = {mod_of(str(p.relative_to(work))).split(".")[0] for p in work.rglob("*.py")}
        truth = _own_edges({(s, t) for s, ts in json.loads((case / "callgraph.json").read_text()).items() for t in ts}, tops)
        row: dict = {"category": cat, "case": cname, "truth": len(truth), "error": None}
        arms: dict[str, set] = {k: set() for k in _PYCG_ARMS}
        self._index_alone(work, row, arms)
        self._graphs(work, f"{cat}/{cname}", row, arms, truth)
        arms["union"] = arms["ts"] | arms["scip"]
        for k in _PYCG_ARMS:
            edges = _own_edges(arms[k], tops)
            row[k] = {"tp": sorted(edges & truth), "fp": sorted(edges - truth), "fn": sorted(truth - edges)}
        if not self.keep:
            shutil.rmtree(work)
        return row

    def _index_alone(self, work: Path, row: dict, arms: dict[str, set]) -> None:
        try:
            self.scip_seconds += index_with_scip_python(work, work / "index.scip", self.scip_python, "bench", 300)
            arms["scip"], notes = scip_call_edges(work / "index.scip", work)
            row["notes"] = dict(notes)
        except Exception as exc:  # noqa: BLE001 (a case scip-python cannot index still scores tree-sitter)
            row["error"] = f"scip: {type(exc).__name__}: {exc}"

    def _graphs(self, work: Path, case_id: str, row: dict, arms: dict[str, set], truth: set) -> None:
        try:
            arms["ts"], nameable = pycg_names(graph(work))
            if (work / "index.scip").exists():
                g, stats = precise_graph(work, work / "index.scip")
                arms["overlay"] = pycg_names(g)[0]
                self.stale += [f"{case_id}/{p}" for p in stats.stale]
                self.overlay_seconds.append(stats.seconds)
            else:
                arms["overlay"] = set(arms["ts"])
            row["fn_nameable_ts"] = sum(1 for s, t in truth - arms["ts"] if s in nameable and t in nameable)
        except Exception as exc:  # noqa: BLE001 (recorded per case; one broken case must not stop the run)
            row["error"] = (row["error"] or "") + f" graph: {type(exc).__name__}: {exc}"


def _pycg_summary(per_case: list[dict], arm: str) -> dict:
    """One arm's precision and recall over all cases, and its counts per category."""
    by_cat: dict[str, Counter] = defaultdict(Counter)
    for row in per_case:
        c = by_cat[row["category"]]
        c["truth"] += row["truth"]
        c["tp"] += len(row[arm]["tp"])
        c["fp"] += len(row[arm]["fp"])
        c["exact"] += not row[arm]["fp"] and not row[arm]["fn"]
        c["cases"] += 1
    tot = sum(by_cat.values(), Counter())
    return {
        "precision": round(tot["tp"] / (tot["tp"] + tot["fp"]), 4) if tot["tp"] + tot["fp"] else None,
        "recall": round(tot["tp"] / tot["truth"], 4) if tot["truth"] else None,
        **tot,
        "by_category": {c: dict(v) for c, v in sorted(by_cat.items())},
    }


def run_pycg(args: argparse.Namespace) -> dict:
    """Score the four arms on every case of the PyCG micro-benchmark (or those under ``--only``)."""
    cases = sorted(p.parent for p in args.bench.glob("*/*/callgraph.json"))
    cases = [c for c in cases if f"{c.parent.name}/{c.name}".startswith(args.only)]
    if not cases:
        raise SystemExit(f"no cases under {args.bench} (expected <category>/<case>/callgraph.json)")
    scratch = args.scratch or Path(os.environ.get("TMPDIR", "/tmp")) / "precise-mode-pycg"
    scratch.mkdir(parents=True, exist_ok=True)
    run, t0 = _PycgRun(args.scip_python, args.keep), time.time()
    per_case = [run.case(case, scratch) for case in cases]
    summary = {k: _pycg_summary(per_case, k) for k in _PYCG_ARMS}
    _print_pycg(summary, per_case, run, time.time() - t0)
    return {"summary": summary, "stale_documents": run.stale, "per_case": per_case}


def _print_pycg(summary: dict[str, dict], per_case: list[dict], run: _PycgRun, seconds: float) -> None:
    for k, s in summary.items():
        print(
            f"{k:8s} P {s['precision']}  R {s['recall']}  tp {s['tp']}  fp {s['fp']}  truth {s['truth']}  exact {s['exact']}/{s['cases']}"
        )
    print(
        f"cases {len(per_case)}, errors {sum(1 for r in per_case if r['error'])}, {seconds:.0f} s "
        f"(scip-python {run.scip_seconds:.0f} s); overlay: stale documents {len(run.stale)}, {sum(run.overlay_seconds):.2f} s in all"
    )


# -- the human labels -----------------------------------------------------------------------------------------------


def _rows(path: Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def _callers(arms: dict[str, set[tuple[str, str]]]) -> dict[str, dict[str, set[str]]]:
    """Per arm, each callee's callers (a symbol calling itself does not count)."""
    callers: dict[str, dict[str, set[str]]] = {k: defaultdict(set) for k in arms}
    for k, edges in arms.items():
        for s, t in edges:
            if s != t:
                callers[k][t].add(s)
    return callers


def _alive_rows(repo: str, callers: dict[str, dict[str, set[str]]]) -> dict[str, int]:
    """Of the symbols the tool called dead and a human found in use, how many have a caller in each arm, by reason."""
    alive: Counter = Counter()
    for row in _rows(LABELS / f"{repo}-dead.tsv"):
        if row["label"] == "alive":
            alive[(row["reason"], "rows")] += 1
            for k in callers:
                alive[(row["reason"], f"has_{k}")] += bool(callers[k][row["symbol_id"]])
    return {f"{r}/{k}": v for (r, k), v in sorted(alive.items())}


def _call_sheet(repo: str, sheet: str, arms: dict[str, set[tuple[str, str]]]) -> dict[str, int]:
    """Of the labelled call edges of one sheet, how many each arm has, by label."""
    c: Counter = Counter()
    for row in _rows(LABELS / f"{repo}-calls-{sheet}.tsv"):
        e = (row["caller"], row["callee"])
        c[(row["label"], "rows")] += 1
        for k in ("ts", "scip", "overlay"):
            c[(row["label"], f"in_{k}")] += e in arms[k]
    return {f"{w}/{k}": v for (w, k), v in sorted(c.items())}


def _label_repo(src: Path, repo: str, scip_python: str) -> dict:
    root, index = src / repo, src / f"{repo}.scip"
    scip_s = index_with_scip_python(root, index, scip_python, repo, 1800)
    refs: set[tuple[str, str]] = set()
    scip, _notes = scip_call_edges(index, root, sep=":", class_calls="class", refs=refs)
    t0 = time.time()
    ts = label_names(graph(root))
    ts_s = time.time() - t0
    g, stats = precise_graph(root, index)
    overlay = label_names(g)
    arms = {"ts": ts, "scip": scip, "overlay": overlay, "scip_reference": refs}
    out: dict = {
        "seconds": {"scip_python": round(scip_s, 1), "graph": round(ts_s, 1), "overlay": round(stats.seconds, 2)},
        "overlay": stats.summary(),
        "edges": {
            "ts": len(ts),
            "scip": len(scip),
            "overlay": len(overlay),
            "overlay_minus_ts": len(overlay - ts),
            "ts_minus_overlay": len(ts - overlay),
        },
        "dead_rows_labelled_alive": _alive_rows(repo, _callers(arms)),
        **{f"calls_{sheet}": _call_sheet(repo, sheet, arms) for sheet in ("fuzzy", "receiver")},
    }
    print(repo, out["overlay"])
    return out


def run_labels(args: argparse.Namespace) -> dict:
    """Score the arms against the human labels of each repository in ``--repos``."""
    report = {repo: _label_repo(args.src, repo, args.scip_python) for repo in args.repos.split(",")}
    _print_label_totals(report)
    return report


def _print_label_totals(report: dict[str, dict]) -> None:
    tot: Counter = Counter()
    for out in report.values():
        tot.update({k: v for k, v in out["dead_rows_labelled_alive"].items() if k.startswith("in_repo_call/")})
        tot.update({f"receiver/{k}": v for k, v in out["calls_receiver"].items() if k.startswith("correct/")})
    print(
        "dead rows labelled alive by an in-repo call, with a caller:",
        {k.split("/", 1)[1]: v for k, v in sorted(tot.items()) if k.startswith("in_repo_call/")},
    )
    print("receiver edges labelled correct, found:", {k.split("/", 2)[2]: v for k, v in sorted(tot.items()) if k.startswith("receiver/")})


def main() -> None:
    """The command line: one grader or report per run, written as JSON to ``--out``."""
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="grader", required=True)
    p = sub.add_parser("pycg", help="the PyCG micro-benchmark")
    p.add_argument("--bench", type=Path, required=True, help="PyCG's evaluation/micro-benchmark/snippets")
    p.add_argument("--scratch", type=Path, help="where each case is copied and indexed (default: $TMPDIR)")
    p.add_argument("--only", default="", help="a category or category/case prefix")
    p.add_argument("--keep", action="store_true", help="keep each case's scratch copy and index")
    q = sub.add_parser("labels", help="the human labels in eval/labels")
    q.add_argument("--src", type=Path, required=True, help="a folder holding click/, rich/ and code-intel/")
    q.add_argument("--repos", default=",".join(LABEL_REPOS))
    for x in (p, q):
        x.add_argument("--scip-python", default="scip-python", help="the indexer's command line")
    r = sub.add_parser("index", help="any language: what one index does to one repository's graph, by cause")
    r.add_argument("--repo", type=Path, required=True, help="the repository root")
    r.add_argument("--frontend", type=Path, help="a TS/JS repository, mounted at frontend/ as `build --frontend` does")
    r.add_argument("--scip", type=Path, required=True, help="the SCIP index")
    r.add_argument("--sample", type=int, default=30, help="new pairs to list for checking by reading the source")
    r.add_argument("--seed", type=int, default=0)
    for x in (p, q, r):
        x.add_argument("--out", type=Path, required=True, help="JSON report")
    args = ap.parse_args()
    logging.disable(logging.WARNING)
    report = {"pycg": run_pycg, "labels": run_labels, "index": run_index}[args.grader](args)
    args.out.write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
