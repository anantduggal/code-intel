"""Choose the graph relationships a reviewer sees, within the context's character budget."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Node
from code_intel.review.checks import Context, Index, class_id_of, qual_of
from code_intel.review.model import Report

logger = logging.getLogger(__name__)
_ORDER = ("callee", "caller", "override", "test", "test hint")


@dataclass(frozen=True)
class Site:
    """A distinct relation to a changed symbol. A callee has both a definition and a call site."""

    kind: str
    path: str
    line: int | None
    label: str
    call_line: int | None = None

    def citation(self, ctx: Context) -> str:
        """Keep the location even when no source excerpt fits."""
        if self.kind in {"test", "test hint"}:
            return f"  - {self.kind}: {self.label}"
        location = f"{self.path}:{self.line}" if self.line else self.path
        mark = "" if ctx.changed_file(self.path) else " [outside diff]"
        via = f" from line {self.call_line}" if self.call_line else ""
        return f"  - {self.kind}{via}: {location} {self.label}{mark}"


def _calls(ix: Index, sid: str) -> Iterator[Site]:
    for edge in ix.callers(sid):
        source = edge.source_id
        yield Site("caller", ix.file_of(source), edge.metadata.get("call_line"), f"in {qual_of(source)}")
    for edge in ix.may_call.get(sid, ()):
        source = edge.source_id
        yield Site("caller", ix.file_of(source), edge.metadata.get("call_line"), f"in {qual_of(source)}, which may call it")
    for edge in ix.outgoing.get(sid, ()):
        if edge.type != EdgeType.CALLS or edge.target_id == sid:
            continue
        target = ix.nodes.get(edge.target_id)
        if target is not None:
            yield Site("callee", target.file_path, target.start_line, qual_of(target.id), edge.metadata.get("call_line"))


def _overrides(ix: Index, node: Node) -> Iterator[Site]:
    owner = class_id_of(node) if node.kind == NodeKind.METHOD else None
    if not owner:
        return
    # The short lists used for warnings would silently discard large hierarchies here.
    for label, relatives in (("overrides", ix.ancestors), ("overridden by", ix.descendants)):
        for relative in relatives(owner, limit=len(ix.symbols)):
            method = ix.methods_of(relative).get(node.name)
            if method:
                yield Site("override", method.file_path, method.start_line, f"{label} {qual_of(method.id)}")


def _sites(ix: Index, node: Node) -> Iterator[Site]:
    yield from _calls(ix, node.id)
    yield from _overrides(ix, node)
    for hit in ix.selected_tests(node.id):
        # An object or name match alone is not a call path.
        kind = "test hint" if hit.may or hit.depth is None else "test"
        yield Site(kind, hit.node.file_path, hit.node.start_line, f"{hit.node_id} ({hit.reason})")


@dataclass
class SymbolBlock:
    """Heading, optional local details and the rows that actually fit under this heading."""

    node: Node
    index: Index
    heading: str
    details: list[str]
    rows: list[str] = field(default_factory=list)

    def ranked(self) -> Iterator[tuple[tuple[bool, bool, int, int], Site]]:
        """Interleave kinds and symbols within each tier, so one hub cannot take every slot."""
        ranks: Counter[tuple[bool, str]] = Counter()
        for site in dict.fromkeys(_sites(self.index, self.node)):
            local = site.path == self.node.file_path
            key = local, site.kind
            yield (local, site.kind == "test hint", ranks[key], _ORDER.index(site.kind)), site
            ranks[key] += 1


@dataclass
class _Budget:
    remaining: int
    blocks: list[SymbolBlock] = field(default_factory=list)
    callers: Counter[str] = field(default_factory=Counter)
    excerpts: list[tuple[SymbolBlock, int, Site]] = field(default_factory=list)

    def offer(self, ctx: Context, block: SymbolBlock, site: Site, limit: int | None) -> str:
        """Return the exclusion reason, or an empty string for an accepted citation."""
        sid = block.node.id
        if site.kind == "caller" and limit is not None and self.callers[sid] >= limit:
            return "caller_limit"
        if not self.add(block, site.citation(ctx)):
            return "character_budget"
        if site.kind == "caller":
            self.callers[sid] += 1
        self.excerpts.append((block, len(block.rows) - 1, site))
        return ""

    def add(self, block: SymbolBlock, text: str) -> bool:
        """Charge for a heading and separators only once, when its first row fits."""
        cost = len(text) + 1
        if not block.rows:
            cost += len(block.heading) + (2 if self.blocks else 0)
        if cost > self.remaining:
            return False
        self.remaining -= cost
        if not block.rows:
            self.blocks.append(block)
        block.rows.append(text)
        return True

    def excerpt(self, block: SymbolBlock, row: int, site: Site) -> None:
        """Quote only visible sites, after all the locations have had a turn."""
        if self.remaining <= 2 or not site.line or site.kind.startswith("test"):
            return
        code = block.index.snap.line(site.path, site.line).strip()[:120]
        if code and len(code) + 2 <= self.remaining:
            block.rows[row] += ": " + code
            self.remaining -= len(code) + 2


@dataclass
class _Counts:
    available: int = 0
    shown: int = 0
    dropped: Counter[str] = field(default_factory=Counter)

    def record(self, reason: str) -> None:
        """Count a unique relation exactly once."""
        self.available += 1
        if reason:
            self.dropped[reason] += 1
        else:
            self.shown += 1

    def stats(self) -> dict:
        """Keep the serialized counters independent of this accumulator."""
        return {"available": self.available, "shown": self.shown, "dropped": dict(self.dropped)}


def pack_evidence(report: Report, ctx: Context, blocks: list[SymbolBlock], max_chars: int, callers_per_symbol: int | None) -> str:
    """Allocate whole citations before local details and expose counts for this exact rendering in report stats."""
    candidates = [(rank, block, site) for block in blocks for rank, site in block.ranked()]
    total = len(candidates)
    overall, cross = _Counts(), _Counts()
    by_kind = {kind: _Counts() for kind in _ORDER}
    # Reserve a visible truncation note even when the last accepted row would otherwise fill the entire pack.
    reserve = len(f"… {total}/{total} graph facts shown") + 2 if total else 0
    budget = _Budget(max_chars - reserve)
    for rank, block, site in sorted(candidates, key=lambda row: row[0]):
        reason = budget.offer(ctx, block, site, callers_per_symbol)
        if reason:
            logger.debug("Review evidence omitted %s for %s (%s)", site, block.node.id, reason)
        overall.record(reason)
        by_kind[site.kind].record(reason)
        if not rank[0]:
            cross.record(reason)

    budget.remaining += reserve
    text = _render(blocks, budget, overall.shown, total)
    report.stats["evidence"] = {
        **overall.stats(),
        "cross_file": cross.stats(),
        "by_kind": {kind: count.stats() for kind, count in by_kind.items()},
        "symbols_omitted": len(blocks) - len(budget.blocks),
    }
    return text


def _render(blocks: list[SymbolBlock], budget: _Budget, shown: int, total: int) -> str:
    footer = f"… {shown}/{total} graph facts shown" if shown < total else ""
    if footer and len(footer) + 2 <= budget.remaining:
        budget.remaining -= len(footer) + 2
    else:
        footer = ""
    for block, row, site in budget.excerpts:
        budget.excerpt(block, row, site)
    for block in blocks:
        for detail in block.details:
            budget.add(block, detail)
    sections = ["\n".join([block.heading, *block.rows]) for block in budget.blocks]
    if footer:
        sections.append(footer)
    return "\n\n".join(sections)
