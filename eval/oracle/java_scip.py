"""Score a graph's Java symbols, imports and CALLS against a scip-java index (the Java oracle).

The shared SCIP reader and scorer (``eval/scip_oracle.py``) do the work; this adapter registers the Java profile:
  symbols   types, methods and constructors, and constants: static final fields, interface fields and enum
            constants (the plug-in's rule). Instance fields, parameters and type parameters are not symbols here.
  names     a constructor (``<init>``) is named after its type, as the graph names it
  callers   a call in an instance field's initializer belongs to the field's type (fields are not graph nodes)
  scope     only the documents the index covers count (an index of ``src/main`` does not score the tests)
  calls     a method reference `recv::m` is a call of m (decision 0059). scip-java records `Type::new` as the type
            alone, so a constructor reference is outside this oracle
On top of the shared report, CALLS precision is broken down by how the plug-in resolved each edge (metadata
``via``), which says which resolver rule costs precision.

    python -m eval.oracle.java_scip --index index.scip --repo ROOT --graph OUT_DIR [--detail out.json]
                                    [--no-method-references]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from eval import scip_oracle as so

_LAST_DESCRIPTOR = re.compile(r"(?:`[^`]*`|[^/#.()\[\]`\s]+)(?:\([^)]*\)\.|\.|#|/)$|\[[^\]]*\]$|\([^)]*\)$")
_STATIC_FINAL = re.compile(r"\bstatic\b.*\bfinal\b|\bfinal\b.*\bstatic\b")
_ONLY_ANNOTATIONS = re.compile(r"\s*(?:@[\w.]+(?:\([^()]*\))?\s*)*")
_JAVA_CALL_AFTER = re.compile(r"\s*(?:<[^;{}()]*>\s*)?\(")
_JAVA_CALL_BEFORE = re.compile(r"::\s*(?:<[^;{}()]*>\s*)?$")  # `recv::m`, `Type::<T>m`


def owner_symbol(symbol: str) -> str:
    """The symbol one descriptor up: ``a/B#C#m().`` -> ``a/B#C#``, ``a/B#F.`` -> ``a/B#``."""
    m = _LAST_DESCRIPTOR.search(symbol)
    return symbol[: m.start()] if m else symbol


class JavaProfile:
    """Definition filter and constructor names for scip-java symbols; reads declaration lines from the repository."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.defs: dict[str, so.Definition] = {}
        self._lines: dict[str, list[str]] = {}

    def line(self, path: str, line: int) -> str:
        lines = self._lines.get(path)
        if lines is None:
            try:
                lines = (self.repo / path).read_text(errors="replace").splitlines()
            except OSError:
                lines = []
            self._lines[path] = lines
        return lines[line] if 0 <= line < len(lines) else ""

    def rename(self, d: so.Definition, defs: dict[str, so.Definition]) -> str:
        self.defs = defs
        if so.descriptor_name(d.symbol).strip("`") == "<init>" or d.name.strip("`") == "<init>":
            return so.descriptor_name(owner_symbol(d.symbol)).strip("`")
        return d.name

    def def_filter(self, d: so.Definition) -> bool:
        if d.cls == "method" and self.is_implicit_constructor(d):
            return False
        if d.cls in ("method", "type"):
            return True
        return d.cls == "term" and self.is_constant(d)

    def is_implicit_constructor(self, d: so.Definition) -> bool:
        """scip-java defines a class's implicit default constructor at the class name; no source declares it, so
        the graph has no node for it (and `new T()` of such a class links nothing on either side)."""
        if so.descriptor_name(d.symbol).strip("`") != "<init>":
            return False
        owner = self.defs.get(owner_symbol(d.symbol))
        return owner is not None and owner.path == d.path and owner.line == d.line

    def is_constant(self, d: so.Definition) -> bool:
        text = self.line(d.path, d.line)
        m = re.search(r"(?<![\w$])" + re.escape(d.name) + r"(?![\w$])", text)
        before = text[: m.start()] if m else text
        if _STATIC_FINAL.search(before):
            return True
        owner = self.defs.get(owner_symbol(d.symbol))
        if owner is None:
            return False
        head = self.line(owner.path, owner.line)
        if re.search(r"\binterface\b", head):  # interface and annotation fields are implicitly static final
            return True
        return bool(re.search(r"\benum\b", head)) and _ONLY_ANNOTATIONS.fullmatch(before) is not None

    def profile(self, method_references: bool = True) -> so.LanguageProfile:
        """The Java profile. ``method_references=False`` is the truth before decision 0059: only `name(` calls."""
        base = so.PROFILES.get("java")
        # a call may put type arguments before its `(` (`new Box<>(1)`, `new Box<Item>(x)`): without them in
        # call_after those constructor calls are missing from the truth, and the graph's edges to them count as extras
        return so.LanguageProfile(extensions=(".java",), def_filter=self.def_filter, rename=self.rename,
                                  import_line=base.import_line if base else None, path_separator=".",
                                  call_after=_JAVA_CALL_AFTER,
                                  call_before=_JAVA_CALL_BEFORE if method_references else None)


def attribute_field_calls(truth: so.Truth, keep) -> int:
    """Move calls made in instance field initializers to the field's type. Returns how many sites moved."""
    moved, calls, sites = 0, set(), []
    for path, line, caller, callee in truth.call_sites:
        c = caller
        while c in truth.definitions and truth.definitions[c].cls == "term" and not keep(truth.definitions[c]):
            c = owner_symbol(c)
        moved += c != caller
        calls.add((c, callee))
        sites.append((path, line, c, callee))
    truth.calls, truth.call_sites = calls, sites
    return moved


class _Scoped:
    """The graph seen through the files an index covers: their nodes, and the edges that start in them."""

    def __init__(self, graph, files: set[str]) -> None:
        self.graph, self.files = graph, files

    def iter_nodes(self):
        return (n for n in self.graph.iter_nodes() if n.file_path in self.files)

    def iter_edges(self):
        for e in self.graph.iter_edges():
            src = self.graph.get_node(e.source_id)
            if src is not None and src.file_path in self.files:
                yield e

    def get_node(self, node_id):
        return self.graph.get_node(node_id)


def calls_by_resolution(truth: so.Truth, graph, profile: JavaProfile, kinds) -> dict:
    """Precision of the graph's Java CALLS per resolution route (edge metadata ``via``)."""
    nodes = [n for n in graph.iter_nodes() if n.kind in kinds and (n.metadata or {}).get("language") == "java"]
    sym2node, node2sym, _missed, _extra = so.match_definitions(truth, nodes, def_filter=profile.def_filter)
    expected = {(s, t) for s, t in truth.calls if s in sym2node and t in sym2node}
    tally: dict[str, Counter] = defaultdict(Counter)
    for e in graph.iter_edges():
        meta = e.metadata or {}
        if e.type.value != "CALLS" or meta.get("language") != "java":
            continue
        s, t = node2sym.get(e.source_id), node2sym.get(e.target_id)
        if s is None or t is None:
            continue
        route = meta.get("via", "?")
        tally[route]["produced"] += 1
        tally[route]["correct"] += (s, t) in expected
    return {k: {**v, "precision": round(v["correct"] / v["produced"], 4) if v["produced"] else None}
            for k, v in sorted(tally.items())}


def main(argv: list[str] | None = None) -> int:
    from code_intel.constants import NodeKind
    from code_intel.graph_diff import load_graph

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--index", required=True, help="scip-java index (index.scip)")
    ap.add_argument("--repo", required=True, help="repository root the index was built from")
    ap.add_argument("--graph", required=True, help="code-intel graph directory (holds graph.pickle)")
    ap.add_argument("--detail", help="write the missed/extra lists as JSON here")
    ap.add_argument("--no-method-references", action="store_true",
                    help="score against the truth before decision 0059: a method reference `recv::m` is not a call")
    args = ap.parse_args(argv)
    repo = Path(args.repo)
    profile = JavaProfile(repo)
    so.register_profile("java", profile.profile(method_references=not args.no_method_references))
    index = so.load_index(args.index)
    truth = so.build_truth(index, repo, "java")
    moved = attribute_field_calls(truth, profile.def_filter)
    files = {d.path for d in index.documents}
    graph = _Scoped(load_graph(Path(args.graph)), files)
    kinds = {NodeKind.METHOD, NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.ENUM, NodeKind.CONSTANT}
    result = so.score(truth, graph, symbol_kinds=kinds, def_filter=profile.def_filter, language="java")
    detail = result.pop("_detail")
    by_route = calls_by_resolution(truth, graph, profile, kinds)
    result["calls_by_resolution"] = by_route
    # `new T() {..}` -> T's constructor: true at run time (the anonymous class's constructor calls it), absent from
    # SCIP, which attributes the creation to the anonymous class; precision is also given with these set apart
    anon = by_route.get("anonymous_subclass", {})
    c = result["calls"]
    produced, hits = c["produced"] - anon.get("produced", 0), c["hits"] - anon.get("correct", 0)
    result["calls_excluding_anonymous_subclass_edges"] = {
        "recall": c["recall"], "precision": round(hits / produced, 4) if produced else None, "hits": hits,
        "expected": c["expected"], "produced": produced, "anonymous_subclass_edges": anon.get("produced", 0)}
    result["field_initializer_sites_moved_to_type"] = moved
    if args.detail:
        Path(args.detail).write_text(json.dumps(detail, indent=1))
    print(json.dumps({"index": f"{index.tool} {index.version}", "documents": len(files), **result}, indent=1,
                     default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
