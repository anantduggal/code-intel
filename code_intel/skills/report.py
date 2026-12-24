"""The text report of `sites`: a header, one section per class with hits, and the verdict line the skills gate on.

A module of its own so the join (`code_intel.skills.sites`) holds no layout: the report reads only a `Sites` value.
"""

from __future__ import annotations

from collections import defaultdict

from code_intel.skills.sites import KINDS, MODULE, GraphOnly, Hit, Mounts, Sites, short_name

_PROSE_LIMIT = 8  # prose and unindexed hits rarely decide anything: a sample, and the count
_DEFS_SHOWN = 8


def render(s: Sites, include_tests: bool = False, limit: int = 40) -> str:
    """The text report: a header, one section per class with hits, and the verdict line the skills gate on."""
    groups = s.by_class(include_tests)
    out = _header(s, groups, include_tests)
    for cls, kind in KINDS.items():
        if cls == "calls-other":
            out += _calls_other(groups[cls], s.mounts, is_symbol=bool(s.target.id))
        else:
            out += _section(kind.heading, groups[cls], min(limit, _PROSE_LIMIT) if kind.sample else limit)
    out += _graph_only([g for g in s.graph_only if include_tests or not g.is_test], limit)
    out += ["", *_verdict(s, include_tests)]
    return "\n".join(out) + "\n"


def _header(s: Sites, groups: dict[str, list[Hit]], include_tests: bool) -> list[str]:
    tests_hidden = 0 if include_tests else sum(1 for h in s.hits if h.is_test)
    shown = sum(len(v) for v in groups.values())
    return [
        f"sites of {s.target.describe()}; names searched: " + ", ".join(s.names),
        f"{shown} text hits classified"
        + (f" (+{tests_hidden} in tests: --tests lists them)" if tests_hidden else "")
        + "; nothing is dropped.",
        *(f"note: {note}" for note in s.notes),
    ]


def _section(heading: str, hits: list[Hit], limit: int) -> list[str]:
    if not hits:
        return []
    out = [f"\n{heading} ({len(hits)})"]
    for h in hits[:limit]:
        where = f"in {h.enclosing}" if h.enclosing else "at module level"
        at = f"{h.path}:{h.line}{' (uncertain)' if h.uncertain else ''}"
        out.append(f"  {at}  {where}{' [test]' if h.is_test else ''}  {h.code[:100]}" + (f"  [{h.note}]" if h.note else ""))
    if len(hits) > limit:
        out.append(f"  … {len(hits) - limit} more (--limit)")
    return out


def _calls_other(hits: list[Hit], mounts: Mounts, *, is_symbol: bool) -> list[str]:
    """Calls the graph resolves to other symbols, one line per callee, most-called first."""
    if not hits:
        return []
    per_callee: dict[str, list[Hit]] = defaultdict(list)
    for h in hits:
        per_callee[h.resolved_to].append(h)
    heading = (
        f"{KINDS['calls-other'].heading} ({len(hits)}): not the target, per the graph"
        if is_symbol
        else f"CALLS THE GRAPH RESOLVES, by callee ({len(hits)})"
    )
    out = ["\n" + heading]
    for callee, hs in sorted(per_callee.items(), key=lambda kv: -len(kv[1])):
        defs = sorted({h.enclosing or MODULE for h in hs})
        more = f", +{len(defs) - _DEFS_SHOWN} more" if len(defs) > _DEFS_SHOWN else ""
        out.append(
            f"  -> {short_name(callee)} ({mounts.to_text(callee.split(':')[0])}): {len(hs)} lines in {', '.join(defs[:_DEFS_SHOWN])}{more}"
        )
    return out


def _graph_only(edges: list[GraphOnly], limit: int) -> list[str]:
    if not edges:
        return []
    out = [
        f"\nGRAPH-ONLY ({len(edges)}): edges into the target from a def with no code use of these names (an alias, a dynamic call): read each"
    ]
    out += [f"  {g.path}:{g.line or '?'}  in {short_name(g.caller)}  ({g.via})" for g in edges[:limit]]
    return out


def _verdict(s: Sites, include_tests: bool) -> list[str]:
    """The last lines: the confirmed callers and the number of lines still open (the skills' gate reads ``Open: 0``)."""
    n_open = s.open_items(include_tests)
    if not s.target.id:
        return [f"Name mode (no graph symbol): {n_open} code line(s) to decide by reading; every hit is listed above."]
    callers = [caller + (" (uncertain)" if uncertain else "") for caller, uncertain in s.doubtful_callers(include_tests).items()]
    complete = (
        "The caller list is complete for these names." if n_open == 0 else "Until they are decided, the caller list is a lower bound."
    )
    return [
        f"Direct callers, graph-confirmed ({len(callers)}): " + (", ".join(callers) if callers else "none"),
        f"Open: {n_open} line(s) to decide by reading (unresolved calls, other references, name strings, graph-only). {complete}",
    ]
