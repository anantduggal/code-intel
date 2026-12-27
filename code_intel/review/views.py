"""Views: what a review skill reads about the code it fired on, formatted from the facts the review already made.

A view is never a second evidence path. Its lines come from the functions that make the review's facts:
- :mod:`code_intel.review.facts` for callers;
- :mod:`code_intel.review.contract_changes` for contracts.

They carry the same fact ids (``[caller:path:line]``), so grounding and the checker resolve a citation from a view
like any other. A view adds only what its skill needs that the evidence block does not say: whether each caller is
itself async, or how a function's contract moved between base and head. It never repeats code. Each view is capped,
and memoised for the run, so two skills that read one view pay for it once.

Views not in this registry yet (``fields``, ``config``, ``history``, ``siblings``: sprint items 3, 5, 6, 9) render
nothing, and the skill's checks still load.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from code_intel.constants import NodeKind
from code_intel.review.contract_changes import contract_of, written_raises
from code_intel.review.facts import Fact, caller_facts

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.python_sites import Sources

MAX_LINES = 8  # per view and target: a view points the model at places, the evidence block shows their code
_FUNCTIONS = frozenset({NodeKind.FUNCTION, NodeKind.METHOD})


@dataclass
class Views:
    """The views of one review run, memoised by (view, target)."""

    report: object
    _memo: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    _shown: set[str] = field(default_factory=set)

    def fresh(self, view: str, target: str) -> list[str]:
        """:meth:`get`, less the fact ids an earlier block of this run already showed: one fact, cited once."""
        out = [line for line in self.get(view, target) if _fact_id(line) not in self._shown]
        self._shown.update(_fact_id(line) for line in out)
        return out

    def get(self, view: str, target: str) -> list[str]:
        """The lines of *view* for *target* (a node id); none for a view not in this build or a file target."""
        key = (view, target)
        if key not in self._memo:
            make = REGISTRY.get(view)
            ctx = self.report.context  # type: ignore[attr-defined]
            self._memo[key] = make(self.report, ctx, target)[:MAX_LINES] if make and ctx is not None else []
        return self._memo[key]


def _fact_id(line: str) -> str:
    """`[caller:a.py:3] in ...` -> `caller:a.py:3`; a line with no fact id is its own key."""
    return line[1 : line.index("]")] if line.startswith("[") and "]" in line else line


def _callers(report, ctx, target: str) -> list[str]:
    """Each call site of *target* by its fact id, and whether the function it sits in is async."""
    return [_caller_line(ctx, f) for f in caller_facts_of(report, ctx, target)]


def caller_facts_of(report, ctx, target: str) -> list[Fact]:
    """The caller facts of *target*: the report's, or, for a modified class (not a changed symbol), facts.py's."""
    facts = [f for f in report.facts if f.kind == "caller" and f.symbol == target]
    if not facts and target in ctx.hix.symbols:
        facts = caller_facts(ctx, target, set())
    return facts


def _caller_line(ctx, f: Fact) -> str:
    fn = enclosing(ctx.hix, f.path, f.line)
    where = f"in `{fn.name}`, {'an async' if fn.is_async else 'a sync'} function" if fn is not None else "at module level"
    return f"[{f.id}] {where}; {f.fact}"


def enclosing(ix, path: str, line: int | None):
    """The innermost function of *path* whose lines hold *line*."""
    if line is None:
        return None
    spans = [
        n
        for n in ix.by_file.get(path, [])
        if n.kind in _FUNCTIONS and n.start_line and n.start_line <= line <= (n.end_line or n.start_line)
    ]
    return max(spans, key=lambda n: n.start_line, default=None)


def _contract(report, ctx, target: str) -> list[str]:
    """How the function's contract reads at base and at head: async, None returns, generator, raises."""
    base, head = ctx.bix.symbols.get(target), ctx.hix.symbols.get(target)
    if (base or head) is None or (base or head).kind not in _FUNCTIONS:
        return []
    shown = [
        f"{label}: {_describe(n, sources)}"
        for label, n, sources in (("base", base, ctx.python_base), ("head", head, ctx.python_head))
        if n is not None
    ]
    return [f"contract of `{(head or base).name}` ({'; '.join(shown)})"]


def _describe(n: Node, sources: Sources) -> str:
    c = contract_of(sources, n)
    if c is None:
        return "async" if n.is_async else "sync"
    raises = written_raises(sources, n)
    parts = [
        "async" if n.is_async else "sync",
        "a generator" if c.generator else ("returns a value" if c.returns_value else "returns nothing"),
        f"may return None (line {c.none_lines[0]})" if c.returns_value and c.none_lines else "",
        ("raises " + ", ".join(f"{e} (line {line})" for e, line in raises.items())) if raises else "",
    ]
    return ", ".join(p for p in parts if p)


REGISTRY: dict[str, Callable[..., list[str]]] = {"callers": _callers, "contract": _contract}
