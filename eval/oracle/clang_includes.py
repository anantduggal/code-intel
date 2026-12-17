"""Grade C and C++ imports (L2) against the compiler's own record of every ``#include``.

clang reports, for each file it enters, each include directive and the file it opened, guarded re-includes too.
Use ``CC_PRINT_HEADERS_FORMAT=json`` with ``CC_PRINT_HEADERS_FILTERING=direct-per-file`` (clang 17 and later, Apple
clang 15 and later).

    python -m eval.oracle.clang_includes collect --compdb compile_commands.json --repo REPO --out truth.json
    python -m eval.oracle.clang_includes score --truth truth.json --graph GRAPH_DIR --language c [--detail out.json]

``collect`` runs each compile-database entry with -fsyntax-only (no object file). An edge is (including file, target):
a repository path, or ``<external>:<written path>`` for a header from outside the repository, which is how the plug-in
names its ExternalModule nodes. ``score`` counts a file's edges only if the compiler entered that file. An extra
edge whose directive the compiler never reached sits in a preprocessor branch the build did not take.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind

_DIRECTIVE = re.compile(r'^\s*#\s*(?:include_next|include|import)\s*(?:"([^"]*)"|<([^>]*)>)')
_DROP_WITH_VALUE = {"-o", "-MF", "-MT", "-MQ"}
_DROP = {"-c", "-MD", "-MMD", "-M", "-MM"}
_ENV = {"CC_PRINT_HEADERS_FORMAT": "json", "CC_PRINT_HEADERS_FILTERING": "direct-per-file"}


# -- collect -------------------------------------------------------------------------------------------------------
def syntax_only(arguments: list[str]) -> list[str]:
    """A compile command that only checks the file: no object file and no dependency file."""
    out: list[str] = []
    skip = False
    for a in arguments:
        if skip:
            skip = False
        elif a in _DROP_WITH_VALUE:
            skip = True
        elif a not in _DROP:
            out.append(a)
    return [*out, "-fsyntax-only", "-w"]


@dataclass
class _Truth:
    """The compiler's include edges inside one repository, and the files it entered there."""

    repo: Path
    edges: set[tuple[str, int, str]] = field(default_factory=set)  # (includer, line, target)
    entered: set[str] = field(default_factory=set)
    _lines: dict[Path, list[str]] = field(default_factory=dict)

    def rel(self, path: Path) -> str | None:
        """A path relative to the repository, or None outside it."""
        try:
            return path.relative_to(self.repo).as_posix()
        except ValueError:
            return None

    def add_report(self, directory: Path, report: dict) -> None:
        """Every directive of one translation unit's report whose includer is in the repository."""
        for dep in report.get("dependencies", ()):
            source = Path(os.path.realpath(directory / dep["source"]))
            includer = self.rel(source)
            if includer is None:
                continue
            self.entered.add(includer)
            for inc in dep.get("includes", ()):
                self._add(includer, source, directory, inc)

    def _add(self, includer: str, source: Path, directory: Path, inc: dict) -> None:
        line = int(inc["location"].rsplit(":", 2)[1])
        target = self.rel(Path(os.path.realpath(directory / inc["file"])))
        if target is None:
            written = self._written(source, line)
            if written is None:
                return
            target = f"<external>:{written}"
        else:
            self.entered.add(target)
        self.edges.add((includer, line, target))

    def _written(self, source: Path, line: int) -> str | None:
        """The path a directive spells, read from its line (a header from outside is named as written)."""
        if source not in self._lines:
            self._lines[source] = source.read_text(errors="replace").splitlines()
        lines = self._lines[source]
        m = _DIRECTIVE.match(lines[line - 1]) if 0 < line <= len(lines) else None
        return (m.group(1) if m.group(1) is not None else m.group(2)).strip() if m else None

    def as_json(self) -> dict:
        """The edges and entered files, sorted."""
        return {"edges": sorted(self.edges), "entered": sorted(self.entered)}


def _entries(compdb: Path) -> Iterator[tuple[Path, list[str]]]:
    for e in json.loads(compdb.read_text()):
        args = e.get("arguments") or shlex.split(e["command"])
        yield Path(e["directory"]), args


def collect(compdb: Path, repo: Path) -> tuple[dict, Counter]:
    """Run every entry of a compile database and gather the include edges inside ``repo``."""
    truth = _Truth(Path(os.path.realpath(repo)))
    stats: Counter = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        for i, (directory, args) in enumerate(_entries(compdb)):
            report = Path(tmp) / f"{i}.json"
            env = {**os.environ, **_ENV, "CC_PRINT_HEADERS_FILE": str(report)}
            done = subprocess.run(syntax_only(args), cwd=directory, env=env, capture_output=True, check=False)
            stats["failed" if done.returncode else "compiled"] += 1
            if report.exists():
                truth.add_report(Path(os.path.realpath(directory)), json.loads(report.read_text()))
    return truth.as_json(), stats


# -- score ---------------------------------------------------------------------------------------------------------
def graph_edges(graph) -> dict[tuple[str, str], tuple[str, int]]:
    """The plug-ins' IMPORTS edges, named the way the truth names them: (includer, target) -> (language, line)."""
    paths = {n.id: n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
    out: dict[tuple[str, str], tuple[str, int]] = {}
    for e in graph.iter_edges():
        meta = e.metadata or {}
        if e.type != EdgeType.IMPORTS or meta.get("language") not in ("c", "cpp") or e.source_id not in paths:
            continue
        target = paths.get(e.target_id) or "<external>:" + e.target_id.removeprefix("<external>:").removesuffix(":ExternalModule")
        out[(paths[e.source_id], target)] = (meta["language"], meta.get("line", 0))
    return out


@dataclass
class Grading:
    """One language's import edges against the compiler's."""

    truth: set[tuple[str, str]]
    reached: dict[str, set[int]]  # includer -> the directive lines the compiler reached
    entered: set[str]  # the files the compiler entered
    graph: dict[tuple[str, str], int]  # edge -> the line of its first directive
    tracked: set[str]  # the repository files the graph holds

    def report(self) -> tuple[dict, dict]:
        """The scores, and the extra and missed edges with their causes."""
        scored = {e for e in self.graph if e[0] in self.entered}
        found = self.truth & scored
        extra = {e: self.extra_cause(e) for e in sorted(scored - self.truth)}
        missed = {e: self.missed_cause(e) for e in sorted(self.truth - scored)}
        built = len(scored) - sum(c == "in_preprocessor_branches" for c in extra.values())
        report = {
            "truth_edges": len(self.truth),
            "graph_edges_in_entered_files": len(scored),
            "found": len(found),
            "recall": _ratio(len(found), len(self.truth)),
            "precision": _ratio(len(found), len(scored)),
            "precision_on_branches_built": _ratio(len(found), built),
            "extra_by_cause": dict(sorted(Counter(extra.values()).items())),
            "missed_by_cause": dict(sorted(Counter(missed.values()).items())),
        }
        return report, {"extra": [[*e, c] for e, c in extra.items()], "missed": [[*e, c] for e, c in missed.items()]}

    def extra_cause(self, edge: tuple[str, str]) -> str:
        """Why the graph has an edge the compiler did not make: its directive is in a branch the build did not
        take, or the compiler reached the directive and opened another file."""
        return "wrong" if self.graph[edge] in self.reached.get(edge[0], ()) else "in_preprocessor_branches"

    def missed_cause(self, edge: tuple[str, str]) -> str:
        """Why the graph lacks an edge the compiler made."""
        if edge[0] not in self.tracked:
            return "file_not_read"
        if not edge[1].startswith("<external>:") and edge[1] not in self.tracked:
            return "target_not_in_graph"
        return "missed"


def _ratio(a: int, b: int) -> float | None:
    return round(a / b, 4) if b else None


def score(truth: dict, graph, language: str) -> tuple[dict, dict]:
    """Grade one language of a graph against collected truth."""
    from eval.oracle.cfamily_scip import FileLanguages

    ours = graph_edges(graph)
    langs = FileLanguages(graph, language, also={a: lang for (a, _t), (lang, _l) in ours.items()})
    reached: dict[str, set[int]] = {}
    for a, line, _t in truth["edges"]:
        reached.setdefault(a, set()).add(line)
    grading = Grading(
        truth={(a, t) for a, _line, t in truth["edges"] if langs.of(a) == language},
        reached=reached,
        entered=set(truth["entered"]),
        graph={e: line for e, (lang, line) in ours.items() if lang == language},
        tracked=langs.tracked,
    )
    return grading.report()


def main(argv: list[str] | None = None) -> int:
    """collect | score, as the module docstring shows."""
    ap = argparse.ArgumentParser(prog="python -m eval.oracle.clang_includes")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--compdb", required=True, type=Path)
    c.add_argument("--repo", required=True, type=Path)
    c.add_argument("--out", required=True, type=Path)
    s = sub.add_parser("score")
    s.add_argument("--truth", required=True, type=Path)
    s.add_argument("--graph", required=True, type=Path)
    s.add_argument("--language", required=True, choices=("c", "cpp"))
    s.add_argument("--detail", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "collect":
        truth, stats = collect(a.compdb, a.repo)
        a.out.write_text(json.dumps(truth))
        print(json.dumps({**stats, "edges": len(truth["edges"]), "entered": len(truth["entered"])}))
        return 0
    from code_intel.graph_diff import load_graph

    report, detail = score(json.loads(a.truth.read_text()), load_graph(a.graph), a.language)
    if a.detail is not None:
        a.detail.write_text(json.dumps(detail, indent=1))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
