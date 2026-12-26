"""``code-intel review --reach-order facts``: the code outside the diff (:mod:`code_intel.review.reach`), the symbols
code-intel's graph findings point at first.

A bug often turns on code outside the diff, and the callers one hop up plus the callees two hops down hold much of it
(44 % of the human-checked context on VulContextBench, at about 3,000 lines, against 6 % in the ``--context`` pack; see
:mod:`code_intel.review.reach`). A token budget shows only a prefix of that walk, so its order decides what the reviewer
reads. The graph already knows which of those symbols its findings are about: the callers a contract change puts at
risk, the sites that build a record without a required field, the code a swallowed exception returns into, the readers
of a changed config key. Those come first.

A reached symbol's rank, smallest first:

1. minus the number of distinct :data:`FACT_RULES` whose graph findings point into it: an evidence site of the head
   inside its lines, or the finding is about it;
2. the position in :data:`EDGE_ORDER` of the kind of edge it was reached by; one past the end for a kind it does not
   list;
3. then reach's own order: the hop, callees before callers, the smaller symbol first.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any

from code_intel.constants import RUNS, EdgeType
from code_intel.review.checks import Index, qual_of, span
from code_intel.review.model import Report
from code_intel.review.reach import Reached, changed_symbols, walk

#: Graph rules whose evidence sites are code outside the diff that the change can break.
FACT_RULES = frozenset(
    {
        "contract-change",
        "required-field",
        "swallowed-exception",
        "config-key",
        "public-api-break",
        "broken-call",
        "removed-still-referenced",
        "member-became-value",
        "unchecked-none",
        "field-contract",
    }
)
#: The kinds of edge that most often reach the code a cross-file fix touched, most first. Empty until measured.
EDGE_ORDER: tuple[str, ...] = ()
_KIND = {EdgeType.IMPORTS: "import", EdgeType.EXTENDS: "inherit", EdgeType.IMPLEMENTS: "inherit", EdgeType.USES_TYPE: "type_use"}

Rank = Callable[[Reached], tuple[int, int]]
TOP = 10  # fact-ranked symbols listed in the stats


def fact_rules(report: Report) -> Callable[[Reached], set[str]]:
    """The :data:`FACT_RULES` whose graph findings point into a reached symbol (key 1 of the module's rank)."""
    ix: Index = report.context.hix
    sites, about = _facts(report)

    def rules(r: Reached) -> set[str]:
        node = ix.symbols[r.sid]
        a, b = span(node)
        return {rule for line, rule in sites.get(node.file_path, []) if a <= line <= b} | about.get(r.sid, set())

    return rules


def fact_rank(report: Report, edge_order: tuple[str, ...] = EDGE_ORDER) -> Rank:
    """The rank of a reached symbol (the module docstring, keys 1 and 2) over *report*'s graph findings."""
    ix: Index = report.context.hix
    rules = fact_rules(report)

    def rank(r: Reached) -> tuple[int, int]:
        kinds = [edge_order.index(k) for k in edge_kinds(ix, r) if k in edge_order]
        return -len(rules(r)), min(kinds, default=len(edge_order))

    return rank


def _facts(report: Report) -> tuple[dict[str, list[tuple[int, str]]], dict[str, set[str]]]:
    """The head-side evidence sites of the fact rules' findings, by file, and the rules about each symbol."""
    sites: dict[str, list[tuple[int, str]]] = defaultdict(list)
    about: dict[str, set[str]] = defaultdict(set)
    for f in report.findings:
        if f.rule not in FACT_RULES:
            continue
        if f.symbol:
            about[f.symbol].add(f.rule)
        for e in f.evidence:
            if e.side == "RIGHT" and e.line:
                sites[e.path].append((e.line, f.rule))
    return sites, about


def edge_kinds(ix: Index, r: Reached) -> set[str]:
    """The kinds of edge (call, caller, import, inherit, type_use) between *r* and the symbol it was reached from."""
    if r.direction == "callee":
        types = {e.type for e in ix.uses(r.via) if e.target_id == r.sid}
    else:
        types = {e.type for e in ix.used_by(r.via) if e.source_id == r.sid}
    return {r.direction.replace("callee", "call") if t in RUNS else _KIND.get(t, "") for t in types} - {""}


def describe(report: Report, rank: Rank) -> dict[str, Any]:
    """What the ranking did, for the report's stats: the symbols reached, how many graph facts point into, and the
    first :data:`TOP` of those, each with the rules that put it first."""
    found = walk(report.context.hix, changed_symbols(report.context))
    rules = fact_rules(report)
    hit = sorted((r for r in found if rules(r)), key=lambda r: (*rank(r), r.hop, r.sid))
    top = [{"symbol": qual_of(r.sid), "hop": r.hop, "direction": r.direction, "facts": sorted(rules(r))} for r in hit[:TOP]]
    return {"order": "facts", "reached": len(found), "with_facts": len(hit), "edge_order": list(EDGE_ORDER), "top": top}
