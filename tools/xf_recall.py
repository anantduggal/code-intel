"""XF-RECALL: does code-intel's review evidence point at where a cross-file defect is fixed?

For a reviewed change (``base..head``) and the commit that later fixed a defect it brought in (``fix``), take the fix's
hunks in files the reviewed change did not touch, find the def or class each sits in, and report:

- (a) whether the product's ``evidence_block(report, tools=True)`` at ``head`` names that file or symbol;
- (b) the shortest graph path, up to 3 hops, from any changed symbol to it, by edge type, and how many nodes lie as
  near (a reach means little when the same hops reach most of the graph);
- (c) which evidence sections carried it.

Model-free: the review runs as ``code-intel review --no-model`` does (no test runs, no docs context). Written so that
reviewers who see only the evidence block can be compared with what the graph could have shown them: the answer says
which edges belong in a reviewer's evidence.

usage: python tools/xf_recall.py CASES.jsonl OUT.jsonl [--cache DIR] [--counts-only] [--summary SUMMARY.json]

A case is one JSON object per line: ``{"id", "repo" (a full clone), "base", "head", "fix"}``. ``--counts-only`` writes
booleans, counts and hop types only (no file or symbol names), for private sets.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import statistics
import subprocess
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.checks import Context, is_test_path, qual_of
from code_intel.review.config_keys import find_sites, reads
from code_intel.review.engine import review
from code_intel.review.facts import BLOCK_CAP, CODE_BUDGET, CODE_ENTRIES, Fact, block_layout, evidence_block
from code_intel.review.model import Report
from pipeline.coupling import _build_file_index, _CommitRecord, _compute_coupling, _filter_commits

MAX_HOPS = 3
# pipeline/coupling.py's own defaults, so a co-change hop is what the graph build would call coupled
_COUPLING = {"max_commits": 2000, "min_co_changes": 3, "threshold": 0.3, "max_files_per_commit": 50}
_SYMBOL_KINDS = (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS)

# Stored edges per hop type: (directions, edge types). "out" follows an edge from the node, "in" into it.
_STORED: dict[str, tuple[tuple[str, ...], tuple[EdgeType, ...]]] = {
    "call": (("out",), (EdgeType.CALLS,)),
    "caller": (("in",), (EdgeType.CALLS,)),
    "import": (("out", "in"), (EdgeType.IMPORTS,)),
    "inherit": (("out", "in"), (EdgeType.EXTENDS, EdgeType.IMPLEMENTS)),
    "type_use": (("out", "in"), (EdgeType.USES_TYPE,)),
    "contains": (("out", "in"), (EdgeType.DEFINES, EdgeType.CONTAINS)),
}
HOP_TYPES = (*_STORED, "config_key", "co_change")
# The hop types a walk over the review's own index can follow (its reference edges); the "ref" path uses only these, so
# a ranker that walks that index can use its first hop.
REF_TYPES = ("call", "caller", "import", "inherit", "type_use")
# The hop groups whose neighbourhood sizes each case reports: a reach means little if the same hops reach most nodes.
GROUPS: dict[str, tuple[str, ...]] = {"all": HOP_TYPES, "ref": REF_TYPES, **{h: (h,) for h in HOP_TYPES}}


@dataclass(frozen=True)
class Hunk:
    """One hunk of the fix, on its old side (the code the fix repairs)."""

    path: str  # the file at fix^ (the new path when the fix added the file)
    start: int  # first old line; for a pure insertion, the line it follows (0: the file's start)
    count: int  # old lines replaced; 0 for a pure insertion
    added_file: bool = False


@dataclass(frozen=True)
class Target:
    """Where the fix landed, outside the reviewed diff: a def or class (``qual``), or the file itself."""

    path: str
    qual: str | None  # None: file level (the hunk sits outside every def and class)


@dataclass
class Located:
    """A target found in ``head``'s graph."""

    target: Target
    node_id: str | None  # None: not at head
    start: int = 0
    end: int = 0
    kind: str = ""


# --- git


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, errors="replace", check=False)
    if out.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {out.stderr.strip()[:200]}")
    return out.stdout


def changed_files(repo: Path, base: str, head: str) -> set[str]:
    """Every path the reviewed diff touches, old and new names of a rename both."""
    out: set[str] = set()
    for row in _git(repo, "diff", "--name-status", "-M", base, head).splitlines():
        out.update(row.split("\t")[1:])
    return out


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def fix_hunks(diff_text: str) -> list[Hunk]:
    """The hunks of a ``git diff -U0`` text, on the old side."""
    hunks: list[Hunk] = []
    sides: dict[str, str | None] = {"---": None, "+++": None}
    for line in diff_text.splitlines():
        if line[:4] in ("--- ", "+++ "):
            sides[line[:3]] = None if line.endswith("/dev/null") else line[6:]
        elif (m := _HUNK.match(line)) and (sides["---"] or sides["+++"]):
            hunks.append(_hunk(m, sides["---"], sides["+++"]))
    return hunks


def _hunk(m: re.Match[str], old: str | None, new: str | None) -> Hunk:
    count = 1 if m.group(2) is None else int(m.group(2))
    return Hunk(old or new or "", int(m.group(1)), count, added_file=old is None)


# --- targets


def _defs(tree: ast.Module) -> list[tuple[str, int, int]]:
    """(qualified name, first line, last line) of every def and class, decorators included, outer first."""
    out: list[tuple[str, int, int]] = []

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                out.append((prefix + node.name, first, node.end_lineno or node.lineno))
                walk(node.body, prefix + node.name + ".")

    walk(tree.body, "")
    return out


def _innermost(defs: list[tuple[str, int, int]], line: int) -> str | None:
    inside = [(end - start, qual) for qual, start, end in defs if start <= line <= end]
    return min(inside)[1] if inside else None


def targets_of(hunks: list[Hunk], source: Callable[[str], str | None]) -> list[Target]:
    """One target per (file, innermost def or class) the hunks' old lines fall in; file level outside any def, in a
    file that is not Python, or in a file the fix adds."""
    found: dict[Target, None] = {}
    trees: dict[str, list[tuple[str, int, int]] | None] = {}
    for h in hunks:
        if h.path not in trees:
            trees[h.path] = None if h.added_file else _parse_defs(source(h.path), h.path)
        defs = trees[h.path]
        lines = range(h.start, h.start + h.count) if h.count else [h.start]
        for line in lines:
            found[Target(h.path, _innermost(defs, line) if defs else None)] = None
    return list(found)


def _parse_defs(text: str | None, path: str) -> list[tuple[str, int, int]] | None:
    if text is None or not path.endswith(".py"):
        return None
    try:
        return _defs(ast.parse(text))
    except (SyntaxError, ValueError):
        return None


def locate(ctx: Context, target: Target) -> Located:
    """The target's node at ``head``: by file and qualified name, or the file node for a file-level target."""
    if target.qual is None:
        fid = f"{target.path}:{target.path.rsplit('/', 1)[-1]}:{NodeKind.FILE}"
        node = ctx.hix.nodes.get(fid)
    else:
        nodes = [n for n in ctx.hix.by_file.get(target.path, []) if n.kind in _SYMBOL_KINDS and qual_of(n.id) == target.qual]
        node = nodes[0] if nodes else None
    if node is None:
        return Located(target, None)
    return Located(target, node.id, node.start_line or 0, node.end_line or 0, str(node.kind))


# --- (a) and (c): the evidence block


@dataclass(frozen=True)
class Shown:
    section: str  # graph | docs
    fact: Fact
    with_code: bool


def shown_facts(report: Report, text: str) -> list[Shown]:
    """The facts the block shows: each is printed as ``[id] …``. Graph facts are laid out as the block lays them."""
    graph = [
        Shown("graph", p.fact, bool(p.code))
        for p in block_layout(report, CODE_ENTRIES, CODE_BUDGET, cap=BLOCK_CAP)
        if not p.dropped and f"[{p.fact.id}]" in text
    ]
    docs = [Shown("docs", f, bool(f.passage)) for f in report.facts if f.kind == "doc" and f"[{f.id}]" in text]
    return graph + docs


def _in_span(fact: Fact, loc: Located) -> bool:
    return loc.target.qual is not None and fact.line is not None and loc.start <= fact.line <= loc.end


def evidence_of(loc: Located, text: str, shown: list[Shown], report: Report) -> dict[str, Any]:
    """(a) and (c) for one target."""
    path = loc.target.path
    here = [s for s in shown if s.fact.path == path]
    return {
        "a_file_named": path in text,
        "a_symbol_named": _symbol_named(loc, here, text),
        "c_sections": [_section(s, loc) for s in here],
        "c_code_only": not here and _qual_in(loc.target.qual, "\n".join(_code_text(s) for s in shown)),
        "c_finding": any(e.path == path for f in report.findings for e in f.evidence),
    }


def _symbol_named(loc: Located, here: list[Shown], text: str) -> bool:
    """A shown fact inside the target's span, or its dotted qualified name in the text (a bare name is too common)."""
    qual = loc.target.qual
    return any(_in_span(s.fact, loc) for s in here) or (qual is not None and "." in qual and qual in text)


def _section(s: Shown, loc: Located) -> dict[str, Any]:
    level = "symbol" if _in_span(s.fact, loc) else "file"
    return {"section": s.section, "fact_kind": s.fact.kind, "proof": s.fact.proof, "with_code": s.with_code, "level": level}


def _code_text(shown: Shown) -> str:
    return "\n".join(p for _, p in shown.fact.passage) if shown.section == "docs" else shown.fact.text


def _qual_in(qual: str | None, text: str) -> bool:
    return qual is not None and re.search(rf"\b{re.escape(qual)}\b", text) is not None


# --- (b): the shortest path


@dataclass
class Graph:
    """The hops of ``head``'s review graph by type, with the two that are not stored edges: one config key read by
    both nodes, and files coupled by co-change. Stored edges are read from the graph the review built, not from the
    review's index, which keeps only the edge types its checks use (no DEFINES or CONTAINS)."""

    ctx: Context
    coupled: dict[str, set[str]]
    _key_sites: dict[str, list[str]] = field(default_factory=dict)
    _out: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    _in: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        wanted = {str(t) for _, types in _STORED.values() for t in types}
        for e in self.ctx.head.graph.iter_edges():
            etype = str(e.type)
            if etype in wanted:
                self._out.setdefault((e.source_id, etype), []).append(e.target_id)
                self._in.setdefault((e.target_id, etype), []).append(e.source_id)

    def neighbors(self, node: str, hop: str) -> Iterable[str]:
        if hop in _STORED:
            return self._stored(node, *_STORED[hop])
        return self._config(node) if hop == "config_key" else self._co_change(node)

    def _stored(self, node: str, directions: tuple[str, ...], types: tuple[EdgeType, ...]) -> Iterator[str]:
        for direction in directions:
            edges = self._out if direction == "out" else self._in
            for t in types:
                yield from edges.get((node, str(t)), [])

    def _config(self, node: str) -> Iterator[str]:
        for key in sorted(self._keys(node)):
            if key not in self._key_sites:
                sites = find_sites(self.ctx.head, {key}).get(key, [])
                self._key_sites[key] = [n for s in sites if (n := self._node_at(s.path, s.line)) is not None]
            yield from self._key_sites[key]

    def _keys(self, node: str) -> set[str]:
        n = self.ctx.hix.nodes.get(node)
        if n is None or n.kind == NodeKind.FILE or not n.start_line:
            return set()
        lines = self.ctx.head.lines(n.file_path)[n.start_line - 1 : n.end_line or n.start_line]
        return {use.key for line in lines for use in reads(line)}

    def _node_at(self, path: str, line: int) -> str | None:
        inside = [
            ((n.end_line or 0) - (n.start_line or 0), n.id)
            for n in self.ctx.hix.by_file.get(path, [])
            if n.kind in _SYMBOL_KINDS and (n.start_line or 0) <= line <= (n.end_line or 0)
        ]
        return min(inside)[1] if inside else None

    def _co_change(self, node: str) -> Iterator[str]:
        n = self.ctx.hix.nodes.get(node)
        for other in sorted(self.coupled.get(n.file_path, set())) if n else ():
            yield f"{other}:{other.rsplit('/', 1)[-1]}:{NodeKind.FILE}"


def shortest(graph: Graph, starts: set[str], goal: set[str], hops: tuple[str, ...]) -> tuple[int | None, list[str], list[str]]:
    """(hops, hop types, node ids) of one shortest path from *starts* to *goal* using *hops*, within MAX_HOPS. Of equally
    short paths, the one from the first start in sorted order, then the first hop type in *hops*, so a run is
    reproducible (a set's order changes with the process's hash seed)."""
    ordered = sorted(starts)
    parent: dict[str, tuple[str, str] | None] = dict.fromkeys(ordered)
    frontier = deque((s, 0) for s in ordered)
    while frontier:
        node, depth = frontier.popleft()
        if node in goal:
            return depth, *_path(parent, node)
        if depth == MAX_HOPS:
            continue
        for hop in hops:
            for nxt in graph.neighbors(node, hop):
                if nxt not in parent:
                    parent[nxt] = (node, hop)
                    frontier.append((nxt, depth + 1))
    return None, [], []


def within(graph: Graph, starts: set[str]) -> dict[str, list[int]]:
    """Per hop group, how many nodes lie within 1, 2 and 3 hops of *starts* (the starts not counted)."""
    return {name: _layers(graph, starts, hops) for name, hops in GROUPS.items()}


def _layers(graph: Graph, starts: set[str], hops: tuple[str, ...]) -> list[int]:
    seen, frontier, sizes = set(starts), set(starts), []
    for _ in range(MAX_HOPS):
        frontier = {nxt for node in frontier for hop in hops for nxt in graph.neighbors(node, hop)} - seen
        seen |= frontier
        sizes.append(len(seen) - len(starts))
    return sizes


def _path(parent: dict[str, tuple[str, str] | None], node: str) -> tuple[list[str], list[str]]:
    types: list[str] = []
    nodes = [node]
    while (step := parent[node]) is not None:
        node, hop = step
        types.append(hop)
        nodes.append(node)
    return types[::-1], nodes[::-1]


def paths_of(graph: Graph, starts: set[str], loc: Located) -> dict[str, Any]:
    """(b) for one target: over all hop types, and for each type alone."""
    if loc.node_id is None or not starts:
        return {"b_hops": None, "b_path": [], "b_by_type": dict.fromkeys(HOP_TYPES), "b_ref_hops": None, "b_ref_path": [], "_nodes": []}
    goal = {loc.node_id}
    hops, types, nodes = shortest(graph, starts, goal, HOP_TYPES)
    ref_hops, ref_types, _ = shortest(graph, starts, goal, REF_TYPES)
    by_type = {hop: shortest(graph, starts, goal, (hop,))[0] for hop in HOP_TYPES}
    return {"b_hops": hops, "b_path": types, "b_by_type": by_type, "b_ref_hops": ref_hops, "b_ref_path": ref_types, "_nodes": nodes}


def coupled_files(repo: Path, head: str, current: set[str]) -> dict[str, set[str]]:
    """Files coupled by co-change at *head*, as pipeline/coupling.py couples them (its parser reads the working tree's
    HEAD; this reads *head*, in the same format)."""
    text = _git(repo, "log", "--no-merges", "--format=COMMIT%x00%H%x00%aI%x00%aN", "--name-only", f"-n{_COUPLING['max_commits']}", head)
    commits = _filter_commits(_records(text), _COUPLING["max_files_per_commit"])
    file_to_commits, commit_to_files, dates = _build_file_index(commits, current)
    out: dict[str, set[str]] = {}
    for a, b, *_ in _compute_coupling(file_to_commits, commit_to_files, dates, _COUPLING["min_co_changes"], _COUPLING["threshold"]):
        out.setdefault(a, set()).add(b)
        out.setdefault(b, set()).add(a)
    return out


def _records(text: str) -> list[_CommitRecord]:
    records: list[_CommitRecord] = []
    for block in text.split("COMMIT\x00")[1:]:
        head, *files = [line.strip() for line in block.splitlines() if line.strip()]
        sha, date, author = ([*head.split("\x00"), "", "", ""])[:3]
        records.append(_CommitRecord(sha, date, author, [f for f in files if f.endswith(".py")], len(files)))
    return records


# --- one case


def run_case(case: dict[str, Any], cache: Path | None) -> dict[str, Any]:
    """One case, as the pre-registered schema has it. Errors become ``status``, so one bad case does not end a run."""
    t = time.perf_counter()
    try:
        return {"id": case["id"], "status": "ok", **_measure(case, cache), "review_s": round(time.perf_counter() - t, 1)}
    except Exception as exc:  # noqa: BLE001 -- the run reports every case
        return {"id": case.get("id"), "status": f"error: {type(exc).__name__}: {str(exc)[:200]}"}


def _measure(case: dict[str, Any], cache: Path | None) -> dict[str, Any]:
    repo, base, head, fix = Path(case["repo"]), case["base"], case["head"], case["fix"]
    touched = changed_files(repo, base, head)
    hunks = fix_hunks(_git(repo, "diff", "-U0", "-M", f"{fix}^", fix))
    outside = [h for h in hunks if h.path not in touched]
    report = review(repo, f"{base}..{head}", cache_dir=cache)
    ctx = report.context
    if ctx is None:
        raise RuntimeError("the review built no graph")
    text = evidence_block(report, tools=True)
    shown = shown_facts(report, text)
    current = {n.file_path for n in ctx.hix.nodes.values() if n.kind == NodeKind.FILE}
    graph = Graph(ctx, coupled_files(repo, head, current))
    starts = {c.id for c in report.changed if c.id in ctx.hix.nodes}
    near = within(graph, starts)
    targets = [_target_row(locate(ctx, t), text, shown, report, graph, starts, near) for t in targets_of(outside, _source(repo, f"{fix}^"))]
    return {
        "changed_symbols": len(report.changed),
        "evidence_chars": len(text),
        "facts_shown": len(shown),
        "same_file_hunks": len(hunks) - len(outside),
        "starts": len(starts),
        "within": near,
        "targets": targets,
    }


def _source(repo: Path, ref: str) -> Callable[[str], str | None]:
    def read(path: str) -> str | None:
        out = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=repo, capture_output=True, text=True, errors="replace", check=False)
        return out.stdout if out.returncode == 0 else None

    return read


def _target_row(
    loc: Located, text: str, shown: list[Shown], report: Report, graph: Graph, starts: set[str], near: dict[str, list[int]]
) -> dict[str, Any]:
    paths = paths_of(graph, starts, loc)
    target = loc.target
    return {
        "test": is_test_path(target.path),
        "found_at_head": loc.node_id is not None,
        "level": "symbol" if target.qual else "file",
        **evidence_of(loc, text, shown, report),
        **{k: v for k, v in paths.items() if not k.startswith("_")},
        "b_within": _size_at(near["all"], paths["b_hops"]),
        "b_ref_within": _size_at(near["ref"], paths["b_ref_hops"]),
        "detail": {"file": target.path, "qual": target.qual, "kind": loc.kind, "path_nodes": paths["_nodes"]},
    }


def _size_at(sizes: list[int], hops: int | None) -> int | None:
    """The neighbourhood a target was reached in: the nodes within its hop count (none when it was not reached)."""
    return None if hops is None else [0, *sizes][hops]


# --- the run and its summary


def counts_only(row: dict[str, Any]) -> dict[str, Any]:
    """The row without names: what a private set may leave the machine with."""
    return {**row, "targets": [{k: v for k, v in t.items() if k != "detail"} for t in row.get("targets", [])]}


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The pre-registered summary: over non-test targets found at head, then all targets, then test targets."""
    ok = [r for r in rows if r.get("status") == "ok"]
    every = [t for r in ok for t in r["targets"]]
    return {
        "cases": len(rows),
        "cases_ok": len(ok),
        "cases_with_targets": _with_targets(ok),
        **_neighbourhoods(ok),
        "primary": _tally([t for t in every if not t["test"] and t["found_at_head"]]),
        "all_targets": _tally(every),
        "test_targets": _tally([t for t in every if t["test"]]),
    }


def _with_targets(rows: list[dict[str, Any]]) -> int:
    return sum(bool(r["targets"]) for r in rows)


def _neighbourhoods(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per hop group and hop count, the median neighbourhood over cases with a changed symbol in the index."""
    moved = [r["within"] for r in rows if r["starts"]]
    return {
        "within_cases": len(moved),
        "within_median": {g: [_median(w[g][k] for w in moved) for k in range(MAX_HOPS)] for g in GROUPS},
    }


def _tally(targets: list[dict[str, Any]]) -> dict[str, Any]:
    flags = ("a_file_named", "a_symbol_named", "c_finding", "c_code_only")
    return {
        "n": len(targets),
        **{flag: sum(t[flag] for t in targets) for flag in flags},
        **_reach(targets),
        "c_sections": dict(Counter(f"{s['section']}:{s['fact_kind']}:{s['level']}" for t in targets for s in t["c_sections"])),
    }


def _reach(targets: list[dict[str, Any]]) -> dict[str, Any]:
    """(b) over a group of targets: how far, by which first hop, and inside how many nodes."""
    return {
        "b_hops": _hop_counts(t["b_hops"] for t in targets),
        "reachable_by_type_alone": {h: sum(t["b_by_type"][h] is not None for t in targets) for h in HOP_TYPES},
        "b_by_type_hops": {h: _hop_counts(t["b_by_type"][h] for t in targets) for h in HOP_TYPES},
        "first_hop": _first_hops(targets, "b_path"),
        "b_within_median": _median(t["b_within"] for t in targets),
        "b_ref_hops": _hop_counts(t["b_ref_hops"] for t in targets),
        "first_hop_ref": _first_hops(targets, "b_ref_path"),
        "b_ref_within_median": _median(t["b_ref_within"] for t in targets),
    }


def _first_hops(targets: list[dict[str, Any]], key: str) -> dict[str, int]:
    """How many targets' shortest path starts with each hop type: the edge to take first from a changed symbol."""
    return dict(Counter(t[key][0] for t in targets if t[key]))


def _hop_counts(hops: Iterable[int | None]) -> dict[str, int]:
    counts = Counter("none" if h is None else str(h) for h in hops)
    return {k: counts.get(k, 0) for k in ("0", "1", "2", "3", "none")}


def _median(values: Iterable[int | None]) -> float | None:
    """The median of the values that are set (a target that was not reached has no neighbourhood)."""
    known = [v for v in values if v is not None]
    return statistics.median(known) if known else None


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="XF-RECALL: does code-intel's review evidence point at where a cross-file defect is fixed?")
    ap.add_argument("cases", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--cache", type=Path, default=None, help="graph cache directory (reused across cases)")
    ap.add_argument("--counts-only", action="store_true", help="no file or symbol names in the output")
    ap.add_argument("--summary", type=Path, default=None)
    args = ap.parse_args(argv)
    rows = []
    with args.out.open("w") as fh:
        for line in args.cases.read_text().splitlines():
            if line.strip():
                row = run_case(json.loads(line), args.cache)
                rows.append(row)
                fh.write(json.dumps(counts_only(row) if args.counts_only else row) + "\n")
                fh.flush()
    if args.summary:
        args.summary.write_text(json.dumps(summary(rows), indent=1) + "\n")


if __name__ == "__main__":
    main()
