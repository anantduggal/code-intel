"""Node tags at review time: what kind of code each changed symbol (and each symbol one call away) is.

A review skill fires on the kind of code a change touches, never on its names. That means async code, a data model, a
config reader, database or HTTP access, an exception boundary, a public API, a hub. The kinds are read at review
time from the two snapshots the review already holds. The inputs are the node's own fields (``is_async``, decorators,
test flag), its source lines and its graph edges. Only the changed symbols are tagged, plus the neighbours a view asks
about, so this takes milliseconds. Nothing is added to the index, which keeps the graph cache, keyed on the pipeline,
valid.

The vocabulary is closed and versioned (TAGS_VERSION): skill triggers name these tags, so a new tag is a version bump.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from code_intel.constants import NodeKind
from code_intel.review.checklists import KINDS, MODEL_DECORATORS, model_classes
from code_intel.review.checks import is_test_path

TAGS_VERSION = 1
_SYMBOLS = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS})
_KIND_LINE = {k.name: k.line for k in KINDS if k.line is not None}  # the #8 checklists' line patterns, reused
_BODY: dict[str, re.Pattern[str]] = {
    "awaits": re.compile(r"\bawait\b|\basync\s+(?:with|for)\b"),
    "raises": re.compile(r"^\s*raise\b", re.M),
    "exception-boundary": re.compile(r"^\s*except\s*(?::|\(?\s*(?:Exception|BaseException)\b)", re.M),
    # Generic call shapes only: library names live in one data module (libraries.py, ci-frameworks' #10), which this
    # category moves to when it lands.
    "http-client": re.compile(r"\burlopen\s*\(|\bClientSession\s*\("),
    "config-reader": _KIND_LINE["config"],
    "db": _KIND_LINE["database"],
}
# Route, task and consumer decorators: `@app.get(...)`, `@router.post`, `@shared_task`, `@celery.task`, `@app.on_event`.
_HANDLER = re.compile(r"\.(?:get|post|put|patch|delete|route|api_route|websocket|task|on_event)$|^(?:shared_task|task)$")
TAGS = frozenset({"async", "async-caller", "data-model", "handler", "public-api", "hub", "test", *_BODY})


@dataclass
class Tagger:
    """Tags of one snapshot's symbols, computed on first ask and kept for the review run."""

    ix: object  # the review's checks.Index for this snapshot
    hub_min: int
    _models: frozenset[str] | None = None
    _memo: dict[str, frozenset[str]] = field(default_factory=dict)

    def of(self, node_id: str) -> frozenset[str]:
        if node_id not in self._memo:
            n = self.ix.symbols.get(node_id)  # type: ignore[attr-defined]
            self._memo[node_id] = frozenset() if n is None or n.kind not in _SYMBOLS else self._tags(n)
        return self._memo[node_id]

    def _tags(self, n) -> frozenset[str]:
        ix = self.ix
        body = "\n".join(_span(ix.snap.lines(n.file_path), n))  # type: ignore[attr-defined]
        tests: dict[str, Callable[[], bool]] = {
            "async": lambda: bool(n.is_async),
            "async-caller": lambda: any(_async(ix, e.source_id) for e in ix.callers(n.id)),  # type: ignore[attr-defined]
            "data-model": lambda: n.kind == NodeKind.CLASS and self._is_model(n),
            "handler": lambda: any(_HANDLER.search(_decorator_name(d)) for d in n.decorators or []),
            "public-api": lambda: ix.is_public(n),  # type: ignore[attr-defined]
            "hub": lambda: ix.fan_in(n.id) >= self.hub_min,  # type: ignore[attr-defined]
            "test": lambda: bool(n.is_test) or is_test_path(n.file_path),
            **{tag: (lambda rx=rx: bool(rx.search(body))) for tag, rx in _BODY.items()},
        }
        return frozenset(tag for tag, test in tests.items() if test())

    def _is_model(self, n) -> bool:
        """A class with a model base, own or inherited (`n.name` is then in the fixpoint), or a model decorator."""
        decorators = {_decorator_name(d).rsplit(".", 1)[-1] for d in n.decorators or []}
        return n.name in self.models or bool(decorators & MODEL_DECORATORS)

    @property
    def models(self) -> frozenset[str]:
        if self._models is None:  # one fixpoint over the class bases, shared by every class asked about
            self._models = model_classes(self.ix)
        return self._models


@dataclass(frozen=True)
class Tagged:
    """One changed symbol: its ids and tags on each side, and the sides whose changed lines fall in its OWN lines.

    Own lines exclude nested symbols, so a class whose method changed is not "changed" as a class. Only an edit to its
    fields, class attributes, bases or decorators counts. A skill about a data model's fields needs exactly that.
    """

    base_id: str | None
    head_id: str | None
    path: str
    base: frozenset[str]
    head: frozenset[str]
    lines: frozenset[str]  # subset of {"added", "removed"}
    added: frozenset[str] = frozenset()  # tags its own ADDED lines show (awaits, raises, config-reader, ...)
    removed: frozenset[str] = frozenset()  # tags its own REMOVED lines show

    @property
    def tags(self) -> frozenset[str]:
        return self.base | self.head

    @property
    def flipped(self) -> frozenset[str]:
        """Tags present on one side only, when both sides exist: e.g. "async" when a function became async."""
        return self.base ^ self.head if self.base_id and self.head_id else frozenset()


def tag_change(ctx) -> list[Tagged]:
    """Every symbol the change touched, with its tags at base and head, from the review's ``checks.Context``."""
    base, head = Tagger(ctx.bix, ctx.hub_min), Tagger(ctx.hix, ctx.hub_min)
    # base id -> head id: modified keep their id, removed have none, moved and renamed map to their new id
    pairs = {**{s: s for s in ctx.modified_ids}, **dict.fromkeys(ctx.removed_ids), **ctx.moved, **ctx.renamed}
    added = ctx.added_ids - set(ctx.moved.values()) - set(ctx.renamed.values())
    rows = sorted(pairs.items()) + [(None, h) for h in sorted(added)]
    return [_tagged(ctx, b, h, base, head) for b, h in rows] + _module_scopes(ctx)


def _module_scopes(ctx) -> list[Tagged]:
    """Each changed Python file's module scope (its lines inside no function and no class) as one more target, by its
    path. A key read or an await at import time belongs to no symbol, so a trigger on a change's own lines would
    never see it. The scope has no symbol tags, so only line triggers (added_any, removed_any) fire on it."""
    out = []
    for path in sorted({*ctx.added_by_file, *ctx.removed_by_file}):
        added = _outside(ctx.hix, path, ctx.added_by_file.get(path, set()))
        removed = _outside(ctx.bix, path, ctx.removed_by_file.get(path, set()))
        lines = frozenset(side for side, own in (("removed", removed), ("added", added)) if own)
        if (ctx.head.is_python(path) or ctx.base.is_python(path)) and lines:
            empty = frozenset()
            out.append(Tagged(path, path, path, empty, empty, lines, _shown(ctx.head, path, added), _shown(ctx.base, path, removed)))
    return out


def _outside(ix, path: str, changed: set[int]) -> list[int]:
    """The *changed* lines of *path* that no function, method or class spans."""
    spans = {
        n
        for c in ix.by_file.get(path, [])
        if c.kind in _SYMBOLS and c.start_line
        for n in range(c.start_line, (c.end_line or c.start_line) + 1)
    }
    return sorted(set(changed) - spans)


def _tagged(ctx, base_id: str | None, head_id: str | None, base: Tagger, head: Tagger) -> Tagged:
    removed = _own_changed(ctx.bix, base_id, ctx.removed_by_file)
    added = _own_changed(ctx.hix, head_id, ctx.added_by_file)
    lines = frozenset(side for side, own in (("removed", removed), ("added", added)) if own)
    node = ctx.hix.symbols[head_id] if head_id else ctx.bix.symbols[base_id]
    return Tagged(
        base_id,
        head_id,
        node.file_path,
        base.of(base_id) if base_id else frozenset(),
        head.of(head_id) if head_id else frozenset(),
        lines,
        _shown(ctx.head, node.file_path if head_id else "", added),
        _shown(ctx.base, ctx.bix.symbols[base_id].file_path if base_id else "", removed),
    )


def _shown(snap, path: str, lines: list[int]) -> frozenset[str]:
    """The line tags (_BODY) that *lines* of *path* show: what the change itself wrote or deleted, not what was there."""
    text = "\n".join(snap.line(path, n) or "" for n in lines)
    return frozenset(tag for tag, rx in _BODY.items() if rx.search(text)) if text.strip() else frozenset()


def _own_changed(ix, sid: str | None, by_file: dict[str, set[int]]) -> list[int]:
    """The changed lines inside *sid*'s own lines (not inside a nested symbol), sorted; none for no symbol."""
    n = ix.symbols.get(sid) if sid else None
    if n is None or not n.start_line:
        return []
    changed = by_file.get(n.file_path, set())
    inner = [c for c in ix.by_file.get(n.file_path, []) if c.id != sid and c.kind in _SYMBOLS and _within(c, n)]
    own = set(range(n.start_line, (n.end_line or n.start_line) + 1))
    own -= {line for c in inner for line in range(c.start_line, (c.end_line or c.start_line) + 1)}
    return sorted(own & changed)


def _within(inner, outer) -> bool:
    return bool(inner.start_line) and outer.start_line <= inner.start_line <= (outer.end_line or outer.start_line)


def _span(lines: list[str], n) -> list[str]:
    return lines[(n.start_line or 1) - 1 : n.end_line or len(lines)]


def _async(ix, node_id: str) -> bool:
    caller = ix.symbols.get(node_id)
    return bool(caller is not None and caller.is_async)


def _decorator_name(d: str) -> str:
    """`@router.post("/x", ...)` -> `router.post`."""
    return d.lstrip("@").split("(", 1)[0].strip()
