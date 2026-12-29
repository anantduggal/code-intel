"""Code the diff does not show: the callers one hop up and the callees two hops down from the changed symbols.

A reviewer reads the diff, and a bug often turns on code outside it: the sink a new value flows into, the caller that
passes an unchecked input. On VulContextBench (53 Java / JS / Python / Go commits that introduced a vulnerability), the
``--context`` pack held 6 % of the human-checked context outside the diff's files, and none of the sinks. The callers
one hop up plus the callees two hops down held 44 %, at about 3,000 lines. Sinks sit down the call graph, reachability
needs the callers, and an undirected walk is too large for a prompt (11,000-15,000 lines at two hops).

The text ranks nearest first: hop 1 before hop 2; at one hop, callees before callers (they held more of that context
per hop), then smaller symbols first, so more of them fit. Each symbol's code is cut after ``SYMBOL_TOKENS``, so one
large symbol cannot crowd out the rest. The text is the longest run of that ranking that fits the token budget, so a
larger budget never shows less. (Filling greedily, skipping what does not fit, did: on diffusers, a 10-line callee two
hops down was shown at 16k tokens and not at 32k, where large symbols one hop away fit and filled the budget.) Each
symbol's code carries its line numbers, so a finding about it can name ``path:line``. Tests are left out: the
``--context`` pack already lists the tests that reach each changed symbol.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from code_intel.advanced.budget import Budget, estimate_tokens
from code_intel.constants import MEMBER_DEPENDENCY, MEMBER_INSTALLATIONS, EdgeType, NodeKind
from code_intel.review.checks import REACHES, SYMBOL_KINDS, Context, Index, qual_of, span

if TYPE_CHECKING:
    from code_intel.review.context_sections import Section

CALLER_HOPS, CALLEE_HOPS = 1, 2
SYMBOL_TOKENS = 1_000  # about 100 lines of code
_LINE_CHARS = 240  # a minified line would otherwise spend a symbol's share on one line
# direction -> (the Index's edges to follow, the edge's far end); callees before callers at the same hop
_WALK = {"callee": (Index.uses, "target_id"), "caller": (Index.used_by, "source_id")}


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


def walk(
    ix: Index,
    start: set[str],
    caller_hops: int = CALLER_HOPS,
    callee_hops: int = CALLEE_HOPS,
    edges: Collection[EdgeType] = REACHES,
    kinds: Collection[NodeKind] = SYMBOL_KINDS,
) -> list[Reached]:
    """Each non-test symbol of these *kinds* within *caller_hops* against the reference *edges* or *callee_hops* along them, nearest
    first. A symbol is reported once, at its nearest hop; callees are walked from callees only, callers from callers."""
    limits = {"callee": callee_hops, "caller": caller_hops}
    frontiers = {d: sorted(start) for d in _WALK}
    seen = set(start)
    found: list[Reached] = []
    for hop in range(1, max(limits.values()) + 1):
        for direction in _WALK:
            nxt: list[str] = []
            for src in frontiers[direction] if hop <= limits[direction] else []:
                for nid in _neighbours(ix, src, direction, edges, kinds):
                    if nid not in seen:
                        seen.add(nid)
                        found.append(Reached(nid, hop, direction, src))
                        nxt.append(nid)
            frontiers[direction] = nxt
    return found


def _neighbours(ix: Index, sid: str, direction: str, edges: Collection[EdgeType], kinds: Collection[NodeKind]) -> list[str]:
    links, end = _WALK[direction]
    ends = {
        getattr(e, end)
        for e in links(ix, sid)
        if e.type in edges
        or (
            EdgeType.CALLS in edges
            and e.type == EdgeType.REFERENCES
            and (
                (e.metadata or {}).get(MEMBER_DEPENDENCY)
                or (
                    (member := ix.nodes.get(e.target_id)) is not None
                    and (meta := member.metadata or {}).get(MEMBER_INSTALLATIONS)
                    and meta.get("nested_in") == e.source_id
                )
            )
        )
    }
    return sorted(n for n in ends if (node := ix.nodes.get(n)) is not None and node.kind in kinds and not ix.is_test(node))


def reach_context(
    ctx: Context,
    max_tokens: int,
    *,
    sections: Sequence[Section] = (),
    rank: Callable[[Reached], tuple[int, ...]] | None = None,
) -> str:
    """The code of the symbols :func:`walk` reaches from the change, nearest first: the longest run of their blocks
    that fits *max_tokens*. *rank*: a key that orders them before that (``--reach-order facts``:
    :func:`code_intel.review.slices.fact_rank`).

    *sections* (:mod:`code_intel.review.context_sections`: history, co-change, tests) go first, in the same budget:
    each is short and capped, and one that does not fit is left out whole. Each one's ``shown`` says whether it did."""
    ix = ctx.hix
    found = walk(ix, changed_symbols(ctx))
    first = rank or (lambda _r: ())
    ranked = sorted(found, key=lambda r: (*first(r), r.hop, list(_WALK).index(r.direction), _size(ix, r.sid), r.sid))
    budget = Budget(max_tokens)
    for s in sections:
        s.shown = bool(s.text) and budget.add(s.text)
    shown = [s.name for s in sections if s.shown]
    dropped = [s.name for s in sections if s.text and not s.shown]
    budget.cut = False  # the head's "did not fit" is about the code; a section that did not fit is named apart
    count = 0
    for block in _blocks(ctx, ranked):
        if not budget.add(block):
            break
        count += 1
    if not count and not shown:
        return ""
    body = budget.text()
    head = (
        f"Code outside the diff, {'the symbols graph findings point at first, then ' if rank else ''}nearest first: "
        f"callers {CALLER_HOPS} hop up, callees {CALLEE_HOPS} hops down. "
        f"{count} of {len(found)} symbols, ~{estimate_tokens(body)} tokens"
        + (f"; the rest did not fit the {max_tokens}-token budget." if budget.cut else ".")
        + (f" Before the code: {', '.join(shown)}." if shown else "")
        + (f" {', '.join(dropped)} did not fit." if dropped else "")
    )
    return f"{head}\n\n{body}"


def _size(ix: Index, sid: str) -> int:
    a, b = span(ix.symbols[sid])
    return b - a + 1


def _blocks(ctx: Context, ranked: list[Reached]) -> Iterator[str]:
    """Each ranked symbol's block. A symbol overlapping lines already shown in its file (a method of a class shown
    before it, or the class around one) is skipped, so each line is in the text once."""
    shown: dict[str, list[tuple[int, int]]] = {}
    for r in ranked:
        node = ctx.hix.symbols[r.sid]
        a, b = span(node)
        if any(x <= b and a <= y for x, y in shown.get(node.file_path, [])):
            continue
        block, last = _block(ctx, r)
        if block:
            shown.setdefault(node.file_path, []).append((a, last))
            yield block


def _block(ctx: Context, r: Reached) -> tuple[str, int]:
    """The symbol's heading and numbered code, cut after ``SYMBOL_TOKENS``, and the last line shown; ("", 0) if the
    symbol has no code to show.

    The heading names the lines shown, so ``path:a-b`` in it is exactly what the text holds."""
    node = ctx.hix.symbols[r.sid]
    a, b = span(node)
    rows: list[str] = []
    used = 0
    for n, line in enumerate(ctx.head.lines(node.file_path)[a - 1 : b], a):
        row = f"{n:>5} | {line.rstrip()[:_LINE_CHARS]}"
        used += estimate_tokens(row + "\n")
        if rows and used > SYMBOL_TOKENS:
            break
        rows.append(row)
    if not rows:
        return "", 0
    last = a + len(rows) - 1
    more = f"\n      … {b - last} more lines, to {node.file_path}:{b}" if last < b else ""
    head = f"#### hop {r.hop}, {r.direction} of `{qual_of(r.via)}`: `{qual_of(r.sid)}` ({node.kind}) at {node.file_path}:{a}-{last}"
    return f"{head}\n" + "\n".join(rows) + more + "\n", last
