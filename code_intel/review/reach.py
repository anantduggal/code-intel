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

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from code_intel.advanced.budget import Budget, estimate_tokens
from code_intel.review.checks import REF_EDGES, Context, Index, qual_of, span

if TYPE_CHECKING:
    from code_intel.review.model import Report

CALLER_HOPS, CALLEE_HOPS = 1, 2
SYMBOL_TOKENS = 1_000  # about 100 lines of code
_LINE_CHARS = 240  # a minified line would otherwise spend a symbol's share on one line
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
    """The code of the symbols :func:`walk` reaches from the change, nearest first: the longest run of their blocks
    that fits *max_tokens*."""
    ix = ctx.hix
    found = walk(ix, changed_symbols(ctx))
    ranked = sorted(found, key=lambda r: (r.hop, list(_WALK).index(r.direction), _size(ix, r.sid), r.sid))
    budget = Budget(max_tokens)
    count = 0
    for block in _blocks(ctx, ranked):
        if not budget.add(block):
            break
        count += 1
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


# -- the prompt's prefetched evidence: what depends on the change, one line each ---------------------------------------

DEPENDENTS = 40  # entries: enough for the nearest callers of a large change, few enough that the model reads them all
DEPENDENTS_NOTE = (
    "CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (code-intel: callers and callees to depth 2, "
    "nearest first). For each listed caller, check it still holds under the new behaviour; its code is "
    "in the last section when it fits."
)


def dependents(report: Report, cap: int = DEPENDENTS) -> str:
    """One line per piece of code that depends on the change, at most *cap*: code-intel's facts first (each caller to
    depth 2 with its calling line, then the tests that reach each changed symbol; ``[id]`` first, ``(PROOF)`` when a
    test run or a binding check proved it), then the callees to depth 2, filling what is left. Empty when nothing
    depends on the change."""
    from code_intel.review.facts import as_lines

    ctx = report.context
    rows = [f"- {line}" for line in as_lines(report.facts)][:cap]
    if ctx is not None:
        found = sorted((r for r in walk(ctx.hix, changed_symbols(ctx), 0, 2)), key=lambda r: (r.hop, r.sid))
        rows += [_dependent(ctx, r) for r in found[: max(0, cap - len(rows))]]
    return "\n".join(rows)


def _dependent(ctx: Context, r: Reached) -> str:
    node = ctx.hix.symbols[r.sid]
    who = f"hop {r.hop} {r.direction} `{qual_of(r.sid)}`"
    if r.direction == "callee":
        return f"- {who}, called by `{qual_of(r.via)}`, defined at {node.file_path}:{node.start_line}"
    site = next((e for e in ctx.hix.incoming.get(r.via, []) if e.source_id == r.sid), None)
    line = (site.metadata or {}).get("call_line") if site else None
    text = ctx.head.line(node.file_path, line).strip()[:160] if line else ""
    return f"- {who} calls `{qual_of(r.via)}` at {node.file_path}:{line or node.start_line}" + (f": {text}" if text else "")
