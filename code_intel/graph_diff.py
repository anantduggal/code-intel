"""Compare two built graphs: the node and edge sets of two ``graph.db`` files.

Refactors gate on this ("graph-diff 0"): build a repo before and after a change, then::

    python -P -m code_intel.graph_diff BEFORE AFTER            # text report, exit 1 if they differ
    python -P -m code_intel.graph_diff BEFORE AFTER --json     # machine-readable report
    python -P -m code_intel.graph_diff BEFORE AFTER --attrs    # also compare node fields and edge confidence/metadata
    python -P -m code_intel.graph_diff BEFORE AFTER --all-columns  # every stored node column (incremental == full)
    python -P -m code_intel.graph_diff BEFORE AFTER --max-ratio 0.005   # pass if at most 0.5 % of items differ

BEFORE / AFTER are ``graph.db`` files or directories that hold one (the ``--db`` parent, e.g. ``.code-intel``).
Nodes are keyed by id; edges by ``(source_id, target_id, type)`` as a multiset.
"""

from __future__ import annotations

import argparse
import errno
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.db import GraphStore, UnreadableDatabase
from code_intel.graph import KnowledgeGraph

# Node fields compared with --attrs (id is the key; everything else that describes the symbol).
_NODE_FIELDS = ("name", "kind", "file_path", "start_line", "end_line", "qualified_name", "decorators", "metadata")

EdgeKey = tuple[str, str, str]


@dataclass
class GraphDiff:
    """Differences between graph A (before) and graph B (after)."""

    nodes_a: int = 0
    nodes_b: int = 0
    edges_a: int = 0
    edges_b: int = 0
    nodes_only_a: list[str] = field(default_factory=list)
    nodes_only_b: list[str] = field(default_factory=list)
    nodes_changed: list[str] = field(default_factory=list)
    edges_only_a: list[EdgeKey] = field(default_factory=list)
    edges_only_b: list[EdgeKey] = field(default_factory=list)
    edges_changed: list[EdgeKey] = field(default_factory=list)
    kind_of: dict[str, str] = field(default_factory=dict)

    @property
    def differing(self) -> int:
        return (
            len(self.nodes_only_a)
            + len(self.nodes_only_b)
            + len(self.nodes_changed)
            + len(self.edges_only_a)
            + len(self.edges_only_b)
            + len(self.edges_changed)
        )

    @property
    def ratio(self) -> float:
        """Differing items over the larger graph's item count."""
        total = max(self.nodes_a + self.edges_a, self.nodes_b + self.edges_b, 1)
        return self.differing / total

    @property
    def identical(self) -> bool:
        return self.differing == 0

    def by_kind(self, ids: list[str]) -> dict[str, int]:
        return dict(sorted(Counter(self.kind_of.get(i, "?") for i in ids).items()))

    @staticmethod
    def by_type(keys: list[EdgeKey]) -> dict[str, int]:
        return dict(sorted(Counter(k[2] for k in keys).items()))

    def to_dict(self, samples: int = 10) -> dict[str, Any]:
        return {
            "identical": self.identical,
            "ratio": round(self.ratio, 6),
            "counts": {"nodes_a": self.nodes_a, "nodes_b": self.nodes_b, "edges_a": self.edges_a, "edges_b": self.edges_b},
            "nodes": {
                "only_a": {"count": len(self.nodes_only_a), "by_kind": self.by_kind(self.nodes_only_a), "sample": self.nodes_only_a[:samples]},
                "only_b": {"count": len(self.nodes_only_b), "by_kind": self.by_kind(self.nodes_only_b), "sample": self.nodes_only_b[:samples]},
                "changed": {"count": len(self.nodes_changed), "by_kind": self.by_kind(self.nodes_changed), "sample": self.nodes_changed[:samples]},
            },
            "edges": {
                "only_a": {"count": len(self.edges_only_a), "by_type": self.by_type(self.edges_only_a), "sample": [list(k) for k in self.edges_only_a[:samples]]},
                "only_b": {"count": len(self.edges_only_b), "by_type": self.by_type(self.edges_only_b), "sample": [list(k) for k in self.edges_only_b[:samples]]},
                "changed": {"count": len(self.edges_changed), "by_type": self.by_type(self.edges_changed), "sample": [list(k) for k in self.edges_changed[:samples]]},
            },
        }


def _value(v: Any) -> Any:
    return getattr(v, "value", v)


def _node_sig(node: Any, fields: tuple[str, ...] = _NODE_FIELDS) -> tuple[str, ...]:
    return tuple(json.dumps(_value(getattr(node, f, None)), sort_keys=True, default=str) for f in fields)


def _edge_key(edge: Any) -> EdgeKey:
    return (edge.source_id, edge.target_id, str(_value(edge.type)))


def _edge_sig(edge: Any) -> str:
    return json.dumps([round(float(edge.confidence), 6), edge.metadata or {}], sort_keys=True, default=str)


def diff_graphs(
    a: KnowledgeGraph,
    b: KnowledgeGraph,
    *,
    attrs: bool = False,
    ignore_kinds: frozenset[str] = frozenset(),
    ignore_types: frozenset[str] = frozenset(),
    all_columns: bool = False,
) -> GraphDiff:
    """Diff graph *a* (before) against graph *b* (after).

    ``all_columns`` compares every column the database stores for a node (size, line count, source, docstring,
    parameters, flags too) and implies ``attrs``.
    """
    from pipeline.invariants import STORED_NODE_COLUMNS

    attrs = attrs or all_columns
    fields = STORED_NODE_COLUMNS if all_columns else _NODE_FIELDS
    out = GraphDiff()
    na = {n.id: n for n in a.iter_nodes() if str(_value(n.kind)) not in ignore_kinds}
    nb = {n.id: n for n in b.iter_nodes() if str(_value(n.kind)) not in ignore_kinds}
    out.nodes_a, out.nodes_b = len(na), len(nb)
    out.kind_of = {i: str(_value(n.kind)) for i, n in {**na, **nb}.items()}
    out.nodes_only_a = sorted(na.keys() - nb.keys())
    out.nodes_only_b = sorted(nb.keys() - na.keys())
    if attrs:
        out.nodes_changed = sorted(i for i in na.keys() & nb.keys() if _node_sig(na[i], fields) != _node_sig(nb[i], fields))

    def edges(g: KnowledgeGraph) -> tuple[Counter[EdgeKey], dict[EdgeKey, Counter[str]]]:
        keys: Counter[EdgeKey] = Counter()
        sigs: dict[EdgeKey, Counter[str]] = {}
        for e in g.iter_edges():
            k = _edge_key(e)
            if k[2] in ignore_types:
                continue
            keys[k] += 1
            if attrs:
                sigs.setdefault(k, Counter())[_edge_sig(e)] += 1
        return keys, sigs

    ea, sa = edges(a)
    eb, sb = edges(b)
    out.edges_a, out.edges_b = sum(ea.values()), sum(eb.values())
    out.edges_only_a = sorted((ea - eb).elements())
    out.edges_only_b = sorted((eb - ea).elements())
    if attrs:
        out.edges_changed = sorted(k for k in ea.keys() & eb.keys() if ea[k] == eb[k] and sa[k] != sb[k])
    return out


def load_graph(path: str | Path) -> KnowledgeGraph:
    """Load a graph from its database file, the directory that holds one, or a state directory.

    A state directory with published revisions (``CURRENT``) reads the current revision. FileNotFoundError when there is none,
    UnreadableDatabase when it is not one of this version's.
    """
    path = Path(path)
    with GraphStore(path / "graph.db" if path.is_dir() else path) as store:
        if not store.path.exists():
            raise FileNotFoundError(errno.ENOENT, "no graph", str(store.path))
        store.init_db(read_only=True)
        return store.read()


def format_text(d: GraphDiff, samples: int = 10) -> str:
    rep = d.to_dict(samples)
    c = rep["counts"]
    lines = [
        f"nodes {c['nodes_a']} -> {c['nodes_b']}, edges {c['edges_a']} -> {c['edges_b']}",
        "IDENTICAL" if d.identical else f"DIFFERENT: {d.differing} items ({d.ratio:.4%})",
    ]
    for section, group in (("nodes", "by_kind"), ("edges", "by_type")):
        for side, label in (("only_a", "only in A"), ("only_b", "only in B"), ("changed", "changed")):
            item = rep[section][side]
            if not item["count"]:
                continue
            lines.append(f"{section} {label}: {item['count']}  {item[group]}")
            lines.extend(f"    {s if isinstance(s, str) else ' -> '.join(s[:2]) + f'  [{s[2]}]'}" for s in item["sample"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -P -m code_intel.graph_diff", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("before", help="graph.db, or a directory containing one")
    ap.add_argument("after", help="graph.db, or a directory containing one")
    ap.add_argument("--attrs", action="store_true", help="also compare node fields and edge confidence/metadata")
    ap.add_argument("--all-columns", action="store_true",
                    help="compare every stored node column (size, line count, source, ...); implies --attrs")
    ap.add_argument("--json", action="store_true", help="print a JSON report")
    ap.add_argument("--samples", type=int, default=10, help="sample ids per category (default 10)")
    ap.add_argument("--ignore-kind", action="append", default=[], help="node kind to leave out (repeatable)")
    ap.add_argument("--ignore-type", action="append", default=[], help="edge type to leave out (repeatable)")
    ap.add_argument("--max-ratio", type=float, default=0.0, help="exit 0 if differing/total <= this (default 0: identical)")
    args = ap.parse_args(argv)

    try:
        before, after = load_graph(args.before), load_graph(args.after)
    except UnreadableDatabase as exc:
        ap.exit(2, f"{exc}\n")
    d = diff_graphs(
        before,
        after,
        attrs=args.attrs,
        all_columns=args.all_columns,
        ignore_kinds=frozenset(args.ignore_kind),
        ignore_types=frozenset(args.ignore_type),
    )
    print(json.dumps(d.to_dict(args.samples), indent=2) if args.json else format_text(d, args.samples))
    return 0 if d.ratio <= args.max_ratio else 1


if __name__ == "__main__":
    sys.exit(main())
