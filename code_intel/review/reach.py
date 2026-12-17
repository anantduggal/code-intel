"""Code the diff does not show: the callers one hop up and the callees two hops down from the changed symbols.

A reviewer reads the diff, and a bug often turns on code outside it: the sink a new value flows into, the caller that
passes an unchecked input. On VulContextBench (53 Java / JS / Python / Go commits that introduced a vulnerability), the
``--context`` pack held 6 % of the human-checked context outside the diff's files, and none of the sinks. The callers
one hop up plus the callees two hops down held 44 %, at about 3,000 lines. Sinks sit down the call graph, reachability
needs the callers, and an undirected walk is too large for a prompt (11,000-15,000 lines at two hops).

The text ranks nearest first: hop 1 before hop 2; at one hop, callees before callers (they held more of that context
per hop), then smaller symbols first, so more of them fit. It is cut at a token budget, whole symbols only. Each
symbol's code carries its line numbers, so a finding about it can name ``path:line``. Tests are left out: the
``--context`` pack already lists the tests that reach each changed symbol.
"""

from __future__ import annotations

from dataclasses import dataclass

from code_intel.advanced.budget import Budget, estimate_tokens
from code_intel.review.checks import REF_EDGES, Context, Index, qual_of, span

CALLER_HOPS, CALLEE_HOPS = 1, 2
_LINE_CHARS = 240  # a minified line would otherwise spend the budget on one symbol
# direction -> (the Index's edge map to follow, the edge's far end); callees before callers at the same hop
_WALK = {"callee": ("outgoing", "target_id"), "caller": ("incoming", "source_id")}


@dataclass(frozen=True)
class Reached:
    """A symbol the walk reached: how many hops from the change, in which direction, and from which symbol."""

    sid: str
    hop: int
    direction: str  # "callee" or "caller"
    via: str


def changed_symbols(ctx: Context) -> set[str]:
    """The head side's changed symbols outside tests: added, modified, and the new ids of renamed or moved ones."""
    ids = ctx.added_ids | ctx.modified_ids | set(ctx.renamed.values()) | set(ctx.moved.values())
    return {i for i in ids if i in ctx.hix.symbols and not ctx.hix.is_test(ctx.hix.symbols[i])}


def walk(ix: Index, start: set[str], caller_hops: int = CALLER_HOPS, callee_hops: int = CALLEE_HOPS) -> list[Reached]:
    """Each non-test symbol within *caller_hops* against the reference edges or *callee_hops* along them, nearest
    first. A symbol is reported once, at its nearest hop; callees are walked from callees only, callers from callers."""
    limits = {"callee": callee_hops, "caller": caller_hops}
    frontiers = {d: sorted(start) for d in _WALK}
    seen = set(start)
    found: list[Reached] = []
    for hop in range(1, max(limits.values()) + 1):
        for direction in _WALK:
            nxt: list[str] = []
            for src in frontiers[direction] if hop <= limits[direction] else []:
                for nid in _neighbours(ix, src, direction):
                    if nid not in seen:
                        seen.add(nid)
                        found.append(Reached(nid, hop, direction, src))
                        nxt.append(nid)
            frontiers[direction] = nxt
    return found


def _neighbours(ix: Index, sid: str, direction: str) -> list[str]:
    edge_map, end = _WALK[direction]
    ends = {getattr(e, end) for e in getattr(ix, edge_map).get(sid, []) if e.type in REF_EDGES}
    return sorted(n for n in ends if n in ix.symbols and not ix.is_test(ix.symbols[n]))


def reach_context(ctx: Context, max_tokens: int) -> str:
    """The code of the symbols :func:`walk` reaches from the change, nearest first, cut at *max_tokens*.

    A symbol inside one already shown (a method of a class shown whole), or around one, is skipped: its lines are
    in the text once."""
    ix = ctx.hix
    found = walk(ix, changed_symbols(ctx))
    ranked = sorted(found, key=lambda r: (r.hop, list(_WALK).index(r.direction), _size(ix, r.sid), r.sid))
    budget = Budget(max_tokens)
    shown: dict[str, list[tuple[int, int]]] = {}
    for r in ranked:
        node = ix.symbols[r.sid]
        lines = span(node)
        if any(a <= lines[1] and lines[0] <= b for a, b in shown.get(node.file_path, [])):
            continue
        if budget.add(_block(ctx, r)):
            shown.setdefault(node.file_path, []).append(lines)
    count = sum(len(v) for v in shown.values())
    if not count:
        return ""
    body = budget.text()
    head = (
        f"Code outside the diff, nearest first: callers {CALLER_HOPS} hop up, callees {CALLEE_HOPS} hops down. "
        f"{count} of {len(found)} symbols, ~{estimate_tokens(body)} tokens"
        + (f"; the rest did not fit the {max_tokens}-token budget." if budget.cut else ".")
    )
    return f"{head}\n\n{body}"


def _size(ix: Index, sid: str) -> int:
    a, b = span(ix.symbols[sid])
    return b - a + 1


def _block(ctx: Context, r: Reached) -> str:
    node = ctx.hix.symbols[r.sid]
    a, b = span(node)
    text = ctx.head.lines(node.file_path)[a - 1 : b]
    code = "\n".join(f"{n:>5} | {line.rstrip()[:_LINE_CHARS]}" for n, line in enumerate(text, a))
    return f"#### hop {r.hop}, {r.direction} of `{qual_of(r.via)}`: `{qual_of(r.sid)}` ({node.kind}) at {node.file_path}:{a}-{b}\n{code}\n"
