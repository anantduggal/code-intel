"""Score a graph's Kotlin symbols, imports and CALLS against a Kotlin SCIP index (scip-java's Kotlin indexer, the oracle).

The shared reader and scorer (``eval/scip_oracle.py``) do the work; this adapter registers the Kotlin profile:
  symbols    what a declaration in the source names. The identifier at a definition must be the definition's name,
             which leaves out what the compiler synthesises: a data class's ``copy``, ``componentN`` and ``equals``,
             property getters and setters, an object's ``INSTANCE``. A constructor counts where the source declares
             one (``(..)`` or ``constructor`` after the class name, or a ``constructor(..)`` in the body), named after
             its class as the graph names it. Properties count as the plug-in's constants: a ``const val``, a plain
             ``val`` at the top level or in an object or companion, an enum entry. Type aliases do not count.
  calls      a reference in call position: ``f(..)``, ``f<T>(..)``, or a trailing lambda on the same line ``f { .. }``
  expect     an ``expect`` declaration and its ``actual`` share one symbol, defined at each. The symbol counts as found
             when the graph has any of them (the index lists documents in no fixed order, and the shared scorer keeps
             the first definition), and graph nodes left over because their other half matched are reported apart
  scope      only the documents the index covers count

    python -m eval.oracle.kotlin_scip --index index.scip --repo ROOT --graph OUT_DIR [--detail out.json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from eval import scip_oracle as so
from eval.oracle.java_scip import _Scoped, owner_symbol

_WORD = re.compile(r"`[^`]*`|[\w$]+")
_DECLARED_CONSTRUCTOR = re.compile(r"\s*(?:<[^{}()]*>)?\s*(?:(?:@[\w.]+(?:\([^()]*\))?|\w+)\s+)*?(?:constructor\s*)?\(")
_CONSTANT_VAL = re.compile(r"\bval\s+$")
_KOTLIN_CALL_AFTER = re.compile(r"\s*(?:<[^;{}()]*>\s*)?\(|[ \t]*(?:<[^;{}()]*>[ \t]*)?\{")
_IMPORT = re.compile(r"^[ \t]*import[ \t]+[\w.`]+(?:[ \t]*\.[ \t]*\*)?(?:[ \t]+as[ \t]+\w+)?", re.MULTILINE)


class KotlinProfile:
    """Which Kotlin definitions are symbols, and constructor names; reads definition positions from the index and
    declaration lines from the repository."""

    def __init__(self, repo: Path, index: so.ScipIndex) -> None:
        self.repo = repo
        self.defs: dict[str, so.Definition] = {}
        self._lines: dict[str, list[str]] = {}
        self.at: dict[str, tuple[int, int]] = {}  # symbol -> (line, column) of the definition scored
        self.sites: dict[str, list[tuple[str, int, int]]] = defaultdict(list)  # symbol -> every (path, line, column)
        for doc in index.documents:
            for occ in doc.occurrences:
                if occ.is_definition:
                    self.sites[occ.symbol].append((doc.path, occ.line, occ.col))
                    self.at.setdefault(occ.symbol, (occ.line, occ.col))

    def line(self, path: str, line: int) -> str:
        if path not in self._lines:
            try:
                self._lines[path] = (self.repo / path).read_text(errors="replace").splitlines()
            except OSError:
                self._lines[path] = []
        lines = self._lines[path]
        return lines[line] if 0 <= line < len(lines) else ""

    def rename(self, d: so.Definition, defs: dict[str, so.Definition]) -> str:
        self.defs = defs
        if so.descriptor_name(d.symbol).strip("`") == "<init>":
            return so.descriptor_name(owner_symbol(d.symbol)).strip("`")
        return d.name

    def def_filter(self, d: so.Definition) -> bool:
        line, col = self.at.get(d.symbol, (d.line, 0))
        text = self.line(d.path, line)
        m = _WORD.match(text, col)
        word = m.group(0).strip("`") if m else ""
        own = so.descriptor_name(d.symbol).strip("`")  # its own name: a getter is `getCents`, displayed as `cents`
        if own == "<init>":
            return word == "constructor" or (m is not None and _DECLARED_CONSTRUCTOR.match(text, m.end()) is not None)
        if word != own and (word, own) != ("companion", "Companion"):  # synthesised: nothing in the source names it
            return False
        if d.cls == "type":
            return not re.search(r"\btypealias\s+$", text[:col])
        return d.cls == "method" or (d.cls == "term" and self.is_constant(d, text[:col], text[col:]))

    def is_constant(self, d: so.Definition, before: str, after: str) -> bool:
        if re.search(r"\bconst\b", before):
            return True
        owner = self.defs.get(owner_symbol(d.symbol))
        head = self.line(owner.path, owner.line) if owner is not None else ""
        if owner is not None and re.search(r"\benum\s+class\b", head):  # an enum entry: only annotations since `{` or `,`
            return re.fullmatch(r"\s*(?:@[\w.]+(?:\([^()]*\))?\s*)*", re.split(r"[{,;]", before)[-1]) is not None
        static = owner is None or owner_symbol(d.symbol).endswith("/") or re.search(r"\bobject\b", head) is not None
        getter = "get(" in after or self.line(d.path, d.line + 1).lstrip().startswith(("get(", "get ="))
        return static and _CONSTANT_VAL.search(before) is not None and not getter

    def settle(self, truth, nodes) -> int:
        """Point each symbol defined in several files (an ``expect`` and its ``actual``s) at the first of them, in path
        order, where the graph has a node of its name over the line, else at the first: found when any half is, and
        the same whatever order the index lists its documents in. Returns how many moved."""
        spans: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        for n in nodes:
            spans[(n.file_path, n.name)].append((n.start_line or 0, n.end_line or n.start_line or 0))
        moved = 0
        for d in truth.definitions.values():
            sites = sorted(set(self.sites.get(d.symbol, ())))
            if len({path for path, _, _ in sites}) < 2:
                continue
            held = [s for s in sites if any(a <= s[1] + 1 <= b for a, b in spans.get((s[0], d.name), ()))]
            path, line, col = (held or sites)[0]
            moved += int((path, line) != (d.path, d.line))
            d.path, d.line, self.at[d.symbol] = path, line, (line, col)
        return moved

    def profile(self) -> so.LanguageProfile:
        return so.LanguageProfile(
            extensions=(".kt",),
            def_filter=self.def_filter,
            rename=self.rename,
            import_line=_IMPORT,
            path_separator=".",
            call_after=_KOTLIN_CALL_AFTER,
        )


def expect_actual_halves(result: dict, graph) -> list[str]:
    """Unmatched graph nodes whose expect/actual counterpart matched the shared symbol (same qualified name). The
    compiler gives both halves one symbol. A member of an ``expect`` or ``actual`` type is a half too: an expect
    class's members are expect without the modifier."""
    extras = set(result["_detail"]["extra_nodes"])
    nodes = {n.id: n for n in graph.iter_nodes()}
    matched = {nodes[i].qualified_name for i in nodes if i not in extras and nodes[i].qualified_name}
    in_file = {(n.file_path, n.qualified_name): n for n in nodes.values() if n.qualified_name}
    return sorted(i for i in extras if i in nodes and nodes[i].qualified_name in matched and _is_half(nodes[i], in_file))


def _is_half(node, in_file: dict) -> bool:
    """``node`` or a type around it in its file is marked ``expect`` or ``actual``."""
    qname = node.qualified_name
    while qname:
        around = in_file.get((node.file_path, qname))
        if around is not None and {"expect", "actual"} & set((around.metadata or {}).get("modifiers", [])):
            return True
        package, _, local = qname.rpartition(":")
        qname = f"{package}:{local.rsplit('.', 1)[0]}" if "." in local else ""
    return False


def _definitions_apart(result: dict, graph) -> list[str]:
    halves = expect_actual_halves(result, graph)
    d = result["definitions"]
    produced = d["produced"] - len(halves)
    result["definitions_excluding_expect_actual_halves"] = {
        "recall": d["recall"],
        "precision": round(d["hits"] / produced, 4) if produced else None,
        "hits": d["hits"],
        "expected": d["expected"],
        "produced": produced,
        "expect_actual_halves": len(halves),
    }
    return halves


def main(argv: list[str] | None = None) -> int:
    from code_intel.constants import NodeKind
    from code_intel.graph_diff import load_graph

    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--index", required=True, help="Kotlin SCIP index (index.scip)")
    ap.add_argument("--repo", required=True, help="repository root the index was built from")
    ap.add_argument("--graph", required=True, help="code-intel graph directory (holds graph.pickle)")
    ap.add_argument("--detail", help="write the missed/extra lists as JSON here")
    args = ap.parse_args(argv)
    repo = Path(args.repo)
    index = so.load_index(args.index)
    profile = KotlinProfile(repo, index)
    so.register_profile("kotlin", profile.profile())
    truth = so.build_truth(index, repo, "kotlin")
    files = {d.path for d in index.documents}
    graph = _Scoped(load_graph(Path(args.graph)), files)
    kinds = {NodeKind.METHOD, NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.ENUM, NodeKind.CONSTANT}
    nodes = [n for n in graph.iter_nodes() if n.kind in kinds and (n.metadata or {}).get("language") == "kotlin"]
    moved = profile.settle(truth, nodes)
    result = so.score(truth, graph, symbol_kinds=kinds, def_filter=profile.def_filter, language="kotlin")
    result["definitions_moved_to_a_half_the_graph_has"] = moved
    halves = _definitions_apart(result, graph)
    detail = result.pop("_detail")
    detail["expect_actual_halves"] = halves
    if args.detail:
        Path(args.detail).write_text(json.dumps(detail, indent=1))
    print(json.dumps({"index": f"{index.tool} {index.version}", "documents": len(files), **result}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
