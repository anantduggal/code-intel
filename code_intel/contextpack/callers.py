"""One checkable path per caller, with a hard limit on rendered characters."""

from collections.abc import Iterator
from dataclasses import dataclass

from code_intel.advanced.budget import Budget
from code_intel.advanced.resolve import NodeInfo, describe_candidates, not_found_text, qualified_name, resolve
from code_intel.db import KuzuAdapter
from code_intel.graph import Place, places_at
from code_intel.mcp.formatting import format_places
from code_intel.mcp.tools.impact import _is_test_path


@dataclass(frozen=True)
class Call:
    """A direct caller with the evidence for one edge to a numbered parent."""

    caller: str
    name: str
    path: str
    definition: int | None
    line: int | None  # of the first call
    called_at: list[Place]
    parent: int
    confidence: float

    def rank(self) -> tuple[float, bool, str, int, str, int, int]:
        """Prefer stronger evidence and a known call site within each distance."""
        return (-self.confidence, self.line is None, self.path, self.definition or 0, self.caller, self.parent, self.line or 0)

    def row(self, number: int) -> str:
        """Cite the caller definition separately from its call to the parent."""
        return f"#{number} {_reference(self.path, self.name)} def={self.definition or '?'} calls #{self.parent} at {format_places(self.called_at) or '?'} conf={self.confidence:.2f}"


def _reference(path: str, name: str) -> str:
    # A checkout can contain a newline in a filename. Keep it from forging a second numbered row.
    value = f"{path}:{name}"
    return value if value.isprintable() else ascii(value)


def _target(adapter: KuzuAdapter, symbol: str) -> NodeInfo:
    match = resolve(adapter, symbol)
    if not match.best or match.how.startswith("nearest"):
        raise ValueError(not_found_text("target", match))
    if match.ambiguous:
        raise ValueError(f"Ambiguous target. Specify a node id.\n{describe_candidates(match)}")
    if match.best.kind not in ("Function", "Method"):
        raise ValueError("Choose a function or method, for example Cart.total.")
    return match.best


def _calls(adapter: KuzuAdapter, frontier: dict[str, int]) -> Iterator[Call]:
    # The generic impact query mixes dependency types and drops call-site metadata.
    rows = adapter.query(
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
        "WHERE b.id IN $ids AND r.type = 'CALLS' AND a.kind IN ['Function', 'Method'] "
        "RETURN a.id, a.name, a.file_path, a.start_line, a.is_test, b.id, r.confidence, r.metadata",
        {"ids": list(frontier)},
    )
    for caller, name, path, start, test, parent, confidence, metadata in rows:
        if caller == parent or test or _is_test_path(path):
            continue
        called_at = places_at(confidence, metadata)
        yield Call(
            caller,
            qualified_name(caller, path, name),
            path,
            start,
            called_at[0][0] if called_at else None,
            called_at,
            frontier[parent],
            1.0 if confidence is None else confidence,
        )


def direct_callers(adapter: KuzuAdapter, ids: list[str]) -> list[list[Call]]:
    """One ranked list per target, retaining shared callers and collapsing repeated calls within each list."""
    by_target: list[dict[str, Call]] = [{} for _ in ids]
    for call in _calls(adapter, {node: i for i, node in enumerate(ids)}):
        best = by_target[call.parent]
        if call.caller not in best or call.rank() < best[call.caller].rank():
            best[call.caller] = call
    return [sorted(group.values(), key=Call.rank) for group in by_target]


def _incoming(adapter: KuzuAdapter, frontier: dict[str, int], seen: set[str]) -> list[Call]:
    best: dict[str, Call] = {}
    for call in sorted(_calls(adapter, frontier), key=Call.rank):
        if call.caller not in seen:
            best.setdefault(call.caller, call)
    return list(best.values())


def caller_pack(adapter: KuzuAdapter, symbol: str, *, depth: int, budget: int) -> str:
    """Return a prefix of the caller tree in which every parent is present, or reject an unclear seed."""
    target = _target(adapter, symbol)
    out = Budget(budget)
    header = (
        f"#0 {_reference(target.file_path, target.qualified)} def={target.start_line or '?'}\n"
        f"Graph candidates (depth {depth}). Non-test functions and methods only. Verify in source and grep for missing callers."
    )
    if not out.add(header):
        raise ValueError("Target exceeds the budget. Increase --budget.")
    frontier = {target.id: 0}
    seen = {target.id}
    for hop in range(1, depth + 1):
        calls = _incoming(adapter, frontier, seen)
        if not calls:
            break
        frontier = {}
        for i, call in enumerate(calls):
            if not out.add(call.row(len(seen))):
                out.force(f"Truncated at hop {hop}: {len(calls) - i} more at this hop. Deeper paths unchecked. Increase --budget.")
                return out.text()
            frontier[call.caller] = len(seen)
            seen.add(call.caller)
    if len(seen) == 1:
        out.force("No matching caller edges. This does not establish that the symbol is unused.")
    return out.text()
