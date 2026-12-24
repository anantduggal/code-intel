"""What breaks after an edit, judged by a compiler: which edits to make, and how impact's direct answers compare.

A checker (``go_breaks`` for Go) applies each edit in memory and lists every place that no longer type-checks. A place
belongs to the top-level declaration around it, else to its file. Against that stand the symbols the graph links
directly to the edited one, with impact's own weights: "will break" at its threshold, any direct link otherwise.
"""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import NotRequired, TypedDict

from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.impact import _CUMULATIVE_WILL_BREAK_THRESHOLD, dependent_weight, is_dependent_edge
from code_intel.models import Node
from eval.oracle.core import wilson

FUNCTIONS, TYPES = ("Function", "Method"), ("Class", "Interface", "TypeAlias")
EDITS = {**dict.fromkeys(FUNCTIONS, ("param", "type", "remove")), **dict.fromkeys(TYPES, ("remove",))}


class Edit(TypedDict):
    id: str
    file: str
    line: int | None
    name: str
    edit: str


class Break(TypedDict):
    file: str
    line: int


class Outcome(TypedDict):
    """What a checker says of one edit: the places it breaks, or why it was ``skipped``."""

    id: str
    edit: str
    breaks: list[Break]
    skipped: NotRequired[str]


class Declarations:
    """The graph's symbols by place."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self.nodes = {n.id: n for n in graph.iter_nodes() if str(n.kind) in EDITS and n.start_line and n.end_line}
        self.files = {n.file_path: n.id for n in graph.iter_nodes() if str(n.kind) == "File"}
        self._by_file: dict[str, list[tuple[int, int, str]]] = defaultdict(list)  # first and last line, id
        for n in self.nodes.values():
            self._by_file[n.file_path].append((n.start_line or 0, n.end_line or 0, n.id))
        self.members: dict[str, set[str]] = defaultdict(set)
        self.dependents: dict[str, dict[str, float]] = defaultdict(dict)
        for e in graph.iter_edges():
            kind, source, target = str(e.type), graph.get_node(e.source_id), graph.get_node(e.target_id)
            if kind == "DEFINES" and e.source_id in self.nodes:
                self.members[e.source_id].add(e.target_id)
            if source is not None and target is not None and is_dependent_edge(kind, str(source.kind), str(target.kind)):
                weight = e.confidence * dependent_weight(kind)
                self.dependents[e.target_id][e.source_id] = max(weight, self.dependents[e.target_id].get(e.source_id, 0.0))

    def around(self, path: str, line: int) -> str:
        """The top-level declaration that holds a line, else the file."""
        holding = [(start, -end, i) for start, end, i in self._by_file.get(path, ()) if start <= line <= end]
        return min(holding, key=lambda held: held[:2])[2] if holding else self.files.get(path, path)


def pick(at: Declarations, n: int, seed: int) -> list[Edit]:
    """Edits to ``n`` declarations of product code, drawn evenly over kind and whether anything is linked to them."""
    groups: dict[tuple[str, bool], list[Node]] = defaultdict(list)
    for node in sorted(at.nodes.values(), key=lambda n: n.id):
        meta = node.metadata or {}
        if not node.is_test and not meta.get("generated") and not meta.get("dead_code_root", "").startswith("alive_entry"):
            groups[str(node.kind), bool(at.dependents.get(node.id))].append(node)
    rng = random.Random(seed)
    drawn = [rng.sample(group, len(group)) for _key, group in sorted(groups.items())]
    picked: list[Node] = []
    while len(picked) < n and any(drawn):
        picked += [group.pop() for group in drawn if group][: n - len(picked)]
    return [
        {"id": node.id, "file": node.file_path, "line": node.start_line, "name": node.name, "edit": edit}
        for node in picked
        for edit in EDITS[str(node.kind)]
    ]


def score(
    at: Declarations, files: Iterable[str], outcomes: Iterable[Outcome]
) -> tuple[dict[str, dict[str, int | dict[str, float | None]]], list[dict[str, str | list[str]]]]:
    """Of the ``files`` a checker compiled and what it says of each edit: counts and rates, overall and per edit, and one row per edit whose answer differs from the compiler's."""
    compiled = set(files)  # the checker says nothing about a file of another build
    totals: dict[str, Counter] = defaultdict(Counter)
    rows: list[dict[str, str | list[str]]] = []
    for o in outcomes:
        edited, c = o["id"], Counter(edits=1)
        if o.get("skipped"):
            totals[o["edit"]]["skipped"] += 1
            totals["all"]["skipped"] += 1
            continue
        own = {edited, *at.members.get(edited, ())}
        broken = {at.around(b["file"], b["line"]) for b in o["breaks"]} - own
        linked = {s: w for s, w in at.dependents.get(edited, {}).items() if s not in own and s.split(":", 1)[0] in compiled}
        will = {s for s, w in linked.items() if w >= _CUMULATIVE_WILL_BREAK_THRESHOLD}
        c.update(
            broken=len(broken),
            found=len(broken & linked.keys()),
            found_as_will=len(broken & will),
            will=len(will),
            will_right=len(will & broken),
            exact=will == broken,
        )
        totals[o["edit"]] += c
        totals["all"] += c
        if will != broken:
            rows.append(
                {
                    "id": edited,
                    "edit": o["edit"],
                    "unseen": sorted(broken - linked.keys()),
                    "only_possible": sorted(broken & (linked.keys() - will)),
                    "not_broken": sorted(will - broken),
                }
            )
    return {
        name: {
            "edits": c["edits"],
            "skipped": c["skipped"],
            "exactly right": wilson(c["exact"], c["edits"]),
            "breaks found": wilson(c["found"], c["broken"]),
            "breaks called will-break": wilson(c["found_as_will"], c["broken"]),
            "will-break is right": wilson(c["will_right"], c["will"]),
        }
        for name, c in totals.items()
    }, rows
