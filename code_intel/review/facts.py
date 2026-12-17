"""Facts a model review cites: what code-intel established about each changed symbol, each with a stable id and a kind.

A model reviewing a change misses most cross-file bugs because it never opens the caller that breaks (an agent miss
analysis on a private set of Python PRs: the gold file was never opened in 76 of 85 cross-file misses). So the review
hands the model the places to open, and holds it to them:

- ``caller``: a call site of a changed symbol, to depth 2 (a caller of a caller follows a wrapper that passes the
  result or exception on), nearest first: depth 1 before depth 2, then sites outside the diff (the author did not
  look at them). A site a ``broken-call`` finding binds as failing is ``proof``.
- ``callee``: a function a changed symbol calls, to depth 2, at its definition: what the changed lines rely on.
- ``test``: a test the selection finds for a changed symbol, and, with ``--run-tests``, what running it showed: a
  test that passed at the base and fails at the head is ``proof``; the same inputs giving a different result at the
  head is a fact, not a proof (an intended change changes results too).

An id names its place (``caller:shop/api.py:5``, ``test:tests/test_cart.py::test_total``, ``result:shop.cart.total``),
so the same change gives the same ids on every run and the grounding can check a cited id exists. ``proof`` is what
lets an issue be a blocker.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, dataclass
from typing import Any

from code_intel.constants import EdgeType
from code_intel.review.checks import Context, Index, is_test_path, qual_of
from code_intel.review.model import ChangedSymbol, Finding

KINDS = ("caller", "callee", "test")
MAX_CALLERS = 15  # per changed symbol: the review recipe opens the 15 nearest and says how many it did not
MAX_TESTS = 5  # per changed symbol, closest first
MAX_CALLEES = 10  # per changed symbol: what the changed code relies on, for judging its own lines
BLOCK_CAP = 40  # entries in a prompt's evidence block: more is context the model reads instead of the change


@dataclass(frozen=True)
class Fact:
    id: str
    kind: str  # one of KINDS
    symbol: str  # the changed symbol this is about
    path: str
    line: int | None
    text: str  # the code at path:line, or what the test run showed
    fact: str  # what code-intel established, in a few words
    proof: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def changed_symbol_facts(ctx: Context, changed: list[ChangedSymbol], findings: list[Finding]) -> list[Fact]:
    """Callers to depth 2 and selected tests for every changed symbol the head still has, ids unique (a site two
    changed symbols share is listed once, for the first)."""
    broken = {(e.path, e.line) for f in findings if f.rule == "broken-call" for e in f.evidence}
    out: dict[str, Fact] = {}
    for c in changed:
        node = ctx.hix.symbols.get(c.id)
        if node is None or ctx.hix.is_test(node):
            continue  # removed symbols: removed-still-referenced already lists what still uses them
        for fact in [*caller_facts(ctx, c.id, broken), *callee_facts(ctx, c.id), *test_facts(ctx.hix, c.id)]:
            out.setdefault(fact.id, fact)
    return list(out.values())


def caller_facts(ctx: Context, sid: str, broken: set[tuple[str, int | None]], limit: int = MAX_CALLERS) -> list[Fact]:
    """The *limit* nearest call sites of *sid* to depth 2: depth 1 first, then outside the diff, then by place."""
    sites = {}
    for depth, via, path, line in _call_sites(ctx.hix, sid):
        sites.setdefault((path, line), (depth, ctx.in_diff(path, line), via))
    ranked = sorted(sites.items(), key=lambda s: (s[1][0], s[1][1], s[0][0], s[0][1] or 0))
    return [
        _caller(ctx, sid, path, line, depth, in_diff, via, (path, line) in broken) for (path, line), (depth, in_diff, via) in ranked[:limit]
    ]


def _call_sites(ix: Index, sid: str) -> Iterator[tuple[int, str, str, int | None]]:
    """(depth, the symbol called, path, line) for each call of *sid* and of each of its callers, outside test code
    (tests are ``test`` facts)."""
    callers = []
    for e in _code_callers(ix, sid):
        callers.append(e.source_id)
        yield 1, sid, ix.file_of(e.source_id), (e.metadata or {}).get("call_line")
    for mid in dict.fromkeys(callers):
        for e in _code_callers(ix, mid):
            if e.source_id != sid:
                yield 2, mid, ix.file_of(e.source_id), (e.metadata or {}).get("call_line")


def _code_callers(ix: Index, sid: str) -> list:
    return [e for e in ix.callers(sid) if not is_test_path(ix.file_of(e.source_id)) and not ix.is_test(ix.symbols.get(e.source_id))]


def _caller(ctx: Context, sid: str, path: str, line: int | None, depth: int, in_diff: bool, via: str, broken: bool) -> Fact:
    hop = "1 hop" if depth == 1 else f"2 hops, through {qual_of(via)}"
    where = "in the diff" if in_diff else "outside the diff"
    fact = f"caller, {hop}, {where}" + ("; this call no longer binds (TypeError)" if broken else "")
    text = ctx.head.line(path, line).strip()[:200] if line else ""
    return Fact(f"caller:{path}:{line}", "caller", sid, path, line, text, fact, proof=broken)


def callee_facts(ctx: Context, sid: str, limit: int = MAX_CALLEES) -> list[Fact]:
    """The functions *sid* calls, to depth 2, outside test code, at their definitions: depth 1 first."""
    ix, seen, out = ctx.hix, {sid}, []
    level = [(sid, "")]
    for depth in (1, 2):
        nxt = []
        for src, _via in level:
            for e in ix.outgoing.get(src, []):
                node = ix.symbols.get(e.target_id)
                if e.type != EdgeType.CALLS or node is None or e.target_id in seen or ix.is_test(node):
                    continue  # unresolved or external targets have no definition to show
                seen.add(e.target_id)
                nxt.append((e.target_id, src))
                hop = "1 hop" if depth == 1 else f"2 hops, through {qual_of(src)}"
                text = ctx.head.line(node.file_path, node.start_line).strip()[:200]
                out.append(
                    Fact(
                        f"callee:{node.file_path}:{node.start_line}", "callee", sid, node.file_path, node.start_line, text, f"callee, {hop}"
                    )
                )
        level = nxt
    return out[:limit]


def test_facts(ix: Index, sid: str, limit: int = MAX_TESTS) -> list[Fact]:
    """The tests code-intel's selection finds for *sid*, closest first: the ones that pin its current contract."""
    out = []
    for hit in sorted(ix.selected_tests(sid), key=lambda h: (*h.rank(), h.node_id))[:limit]:
        hops = f"{hit.depth} hop(s)" if hit.depth is not None else hit.reason
        out.append(
            Fact(f"test:{hit.node_id}", "test", sid, hit.node.file_path, hit.node.start_line, "", f"selected test, reaches it: {hops}")
        )
    return out


def merge(facts: list[Fact], more: list[Fact]) -> list[Fact]:
    """*facts* with *more* added; a fact of *more* replaces one with its id (a test that ran says more than its
    selection did)."""
    return list({f.id: f for f in [*facts, *more]}.values())


def _tier(f: Fact) -> int:
    """Prompt order: proofs, direct callers, direct callees, second-hop callers, tests, second-hop callees. Tests come
    after the callers: the selection reaches some through many hops, and a caller that breaks is the likelier miss."""
    near = ", 2 hops" not in f.fact
    order = {("caller", True): 1, ("callee", True): 2, ("caller", False): 3, ("test", True): 4, ("callee", False): 5}
    return 0 if f.proof else order.get((f.kind, near), 4)


def evidence_block(facts: list[Fact], cap: int = BLOCK_CAP) -> str:
    """The facts as a prompt block: ranked, capped at *cap* entries, and the instruction that makes them used."""
    ranked = sorted(facts, key=_tier)  # stable: within a tier, the order the facts were found in (nearest first)
    shown = ranked[:cap]
    head = (
        f"CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (code-intel; {len(shown)} of {len(facts)} entries, "
        f"nearest first; PROOF = code-intel proved it):"
    )
    rule = (
        "For each listed caller, check it still holds under the new behaviour; open the file if needed. Cite an "
        "entry by its [id] when an issue rests on it."
    )
    return "\n".join([head, *as_lines(shown), "", rule]) if facts else "CODE OUTSIDE THE DIFF: code-intel lists none."


def as_lines(facts: list[Fact]) -> list[str]:
    """One line per fact, the id first, for a model prompt: ``[caller:a.py:5] caller, 1 hop, outside the diff: x()``."""
    return [f"[{f.id}] {f.fact}" + (" (PROOF)" if f.proof else "") + (f": {f.text}" if f.text else "") for f in facts]
