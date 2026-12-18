"""A finding's blast radius: how far the changed symbol it sits in reaches. These are facts for a ranking by true
risk, with no weights and no model. The ranking lives with the issues (:mod:`code_intel.review.issues`); this module
only measures.

For a place (path, line, side), the changed symbol that encloses it (the innermost one) gives:

- ``callers``: distinct non-test symbols that call it, directly or through one more call (depth ``DEPTH``), at most
  ``MAX_CALLERS``; ``depth_cut`` says the cap stopped the walk. ``caller_files`` and ``outside_diff`` count their files.
  A test is not a caller here: the tests that reach the symbol are counted in ``tests``.
- ``entry_points``: the symbol itself and its callers that outside code comes in through by design: exported
  (``__all__``), a declared entry point, the handler of a route or any other framework registration (a task, a signal,
  a plugin, a registry, an injected dependency). ``entry_names`` gives the first few. "Public API of a library" is not
  counted: in a package every public name has it, so it would not tell one finding from another.
- ``data_paths``: names the symbol's own changed lines write (an attribute, a key, a field) that other non-test code
  reads, found by name (:mod:`code_intel.review.data_sites`). Names too common to list are left out.

A place in no changed symbol gets an empty :class:`Blast`, never a guess. A base line (``side="LEFT"``) is looked up in
the base graph: a deleted function's callers are the ones it had.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Any

from code_intel.models import Node
from code_intel.review import data_sites
from code_intel.review.checks import Context, Index, is_test_path, qual_of, span
from code_intel.review.model import Report

DEPTH = 2
MAX_CALLERS = 200  # plenty for a ranking; bounds the walk on a large tree
NAMES = 5  # entry and data names kept per finding
#: the dead-code roots (``alive_reason``) that mark a deliberate way in, as opposed to a name merely being public
ENTRY_REASONS = (
    "alive_exported",
    "alive_entry",
    "alive_framework",
    "alive_celery",
    "alive_signal",
    "alive_registered",
    "alive_plugin",
    "alive_fastapi_depends",
)


@dataclass(frozen=True)
class Blast:
    symbol: str = ""
    callers: int = 0
    caller_files: int = 0
    outside_diff: int = 0
    entry_points: int = 0
    entry_names: tuple[str, ...] = ()
    tests: int = 0
    data_paths: int = 0
    data_names: tuple[str, ...] = ()
    depth_cut: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "entry_names": list(self.entry_names), "data_names": list(self.data_names)}


def blast(report: Report, path: str, line: object, side: str = "", sites: data_sites.Sites | None = None) -> Blast:
    """The blast radius of the place (*path*, *line*, *side*). *sites*: the change's data sites, when the caller has
    them (:func:`blast_all` finds them once for a whole list)."""
    ctx: Context | None = report.context
    at = _as_line(line)
    if ctx is None or at is None:
        return Blast()
    found = _enclosing(ctx, path, at, side)
    if found is None:
        return Blast()
    node, ix = found
    callers, cut = _callers(ix, node.id)
    files = {ix.file_of(c) for c in callers}
    entries = [c for c in [node.id, *callers] if _entry(ix, c)]
    written = _written(sites if sites is not None else data_sites.find(ctx), node, side)
    return Blast(
        symbol=node.id,
        callers=len(callers),
        caller_files=len(files),
        outside_diff=sum(1 for c in callers if not ctx.changed_file(ix.file_of(c))),
        entry_points=len(entries),
        entry_names=tuple(_name(ix, c) for c in entries[:NAMES]),
        tests=len(ix.selected_tests(node.id)),
        data_paths=len(written),
        data_names=tuple(written[:NAMES]),
        depth_cut=cut,
    )


def blast_all(report: Report, issues: list[dict[str, Any]]) -> list[Blast]:
    """Each issue's blast radius, in order, sharing one search of the change's data sites. Records ``blast_s``."""
    start = time.monotonic()
    sites = data_sites.find(report.context) if report.context is not None else None
    out = [blast(report, str(i.get("path") or ""), i.get("line"), str(i.get("side") or ""), sites) for i in issues]
    report.stats["blast_s"] = round(report.stats.get("blast_s", 0.0) + time.monotonic() - start, 3)
    return out


def _as_line(line: object) -> int | None:
    """A stored finding's line as a number: an int, or digits in a string (some stored outputs write "12"); else none."""
    if isinstance(line, bool):
        return None
    if isinstance(line, int):
        return line
    return int(line) if isinstance(line, str) and line.strip().isdigit() else None


def _enclosing(ctx: Context, path: str, line: int, side: str) -> tuple[Node, Index] | None:
    """The innermost changed symbol of *path* whose span holds *line*, and the graph it is in."""
    ix, ids = (ctx.bix, ctx.removed_ids | ctx.modified_ids) if side == "LEFT" else (ctx.hix, ctx.modified_ids | ctx.added_ids)
    holding = [n for sid in ids if (n := ix.symbols.get(sid)) is not None and n.file_path == path and _holds(n, line)]
    if not holding:
        return None
    return min(holding, key=lambda n: span(n)[1] - span(n)[0]), ix


def _holds(n: Node, line: int) -> bool:
    first, last = span(n)
    return first <= line <= last


def _callers(ix: Index, sid: str) -> tuple[list[str], bool]:
    """Non-test callers of *sid* within ``DEPTH`` calls, nearest first; True when ``MAX_CALLERS`` stopped the walk."""
    seen, frontier, out = {sid}, [sid], []
    for _ in range(DEPTH):
        step = []
        for target in frontier:
            for caller in (e.source_id for e in ix.callers(target)):
                if caller in seen or ix.is_test(ix.nodes.get(caller)) or is_test_path(ix.file_of(caller)):
                    continue
                if len(out) >= MAX_CALLERS:
                    return out, True
                seen.add(caller)
                out.append(caller)
                step.append(caller)
        frontier = step
    return out, False


def _entry(ix: Index, sid: str) -> bool:
    """Outside code comes in here by design: a route's handler, or a symbol whose dead-code root is a way in."""
    n = ix.nodes.get(sid)
    return sid in ix.routes or (n is not None and str((n.metadata or {}).get("alive_reason") or "").startswith(ENTRY_REASONS))


def _written(sites: data_sites.Sites, node: Node, side: str) -> list[str]:
    """Names *node*'s own changed lines write that other non-test code reads, as the change spells them."""
    want = "base" if side == "LEFT" else "head"
    first, last = span(node)
    out = []
    for name, uses in sites.listed.items():
        touch = sites.touched[name]
        mine = [a for a in touch.at if a[0] == want and a[1] == node.file_path and first <= a[2] <= last and a[3] != "read"]
        if mine and any(u.role == "read" and not is_test_path(u.path) for u in uses):
            out.append(touch.shown())
    return out


def _name(ix: Index, sid: str) -> str:
    """``package.module.qualname``: the name a reader looks the symbol up by."""
    module = ix.file_of(sid).removesuffix(".py").removesuffix("/__init__").replace("/", ".")
    return f"{module}.{qual_of(sid)}"
