"""The text report of `sites`: a header, one section per class with hits, and the verdict line the skills gate on.

A module of its own so the join (`code_intel.skills.sites`) holds no layout: the report reads only a `Sites` value.
"""

from __future__ import annotations

from collections import defaultdict

from code_intel.skills.sites import KINDS, MODULE, GraphOnly, Hit, Mounts, Sites, short_name

LIMIT = 40  # lines shown per section, where nobody asks for more
_PROSE_LIMIT = 8  # prose and unindexed hits rarely decide anything: a sample, and the count
_DEFS_SHOWN = 8


def render(s: Sites, include_tests: bool = False, limit: int = LIMIT) -> str:
    """The text report: a header, one section per class with hits, and the verdict line the skills gate on."""
    groups = s.by_class(include_tests)
    out = _header(s, groups, include_tests)
    longest = left_out = 0
    for cls, kind in KINDS.items():
        if cls == "calls-other" and s.target.id:
            out += _calls_other(groups[cls], s.mounts)
            continue
        most = min(limit, _PROSE_LIMIT) if kind.sample and limit <= LIMIT else limit
        out += _calls_by_callee(groups[cls], s.mounts, most) if cls == "calls-other" else _section(kind.heading, groups[cls], most)
        if len(groups[cls]) > most:
            left_out += len(groups[cls]) - most
            longest = max(longest, len(groups[cls]), LIMIT + 1 if kind.sample else 0)  # up to LIMIT a sample stays one
    out += _graph_only([g for g in s.graph_only if include_tests or not g.is_test], limit)
    out += ["", *(_verdict(s, include_tests) if s.target.id else _verdict_of_a_word(s, include_tests, left_out, longest))]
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
    return [f"\n{heading} ({len(hits)})", *map(_line, hits[:limit]), *_more(len(hits) - limit)]


def _line(h: Hit) -> str:
    where = f"in {h.enclosing}" if h.enclosing else "at module level"
    at = f"{h.path}:{h.line}{' (uncertain)' if h.uncertain else ''}"
    return f"  {at}  {where}{' [test]' if h.is_test else ''}  {h.code[:100]}" + (f"  [{h.note}]" if h.note else "")


def _more(left_out: int) -> list[str]:
    return [f"  … {left_out} more (--limit)"] if left_out > 0 else []


def _by_callee(hits: list[Hit]) -> list[tuple[str, list[Hit]]]:
    """Most-called first."""
    per_callee: dict[str, list[Hit]] = defaultdict(list)
    for h in hits:
        per_callee[h.resolved_to].append(h)
    return sorted(per_callee.items(), key=lambda kv: -len(kv[1]))


def _calls_by_callee(hits: list[Hit], mounts: Mounts, limit: int) -> list[str]:
    """Of a word: each line that calls or decorates with a symbol of that name, under the symbol, for each line that has the word is wanted."""
    if not hits:
        return []
    out, room = [f"\nCALLS THE GRAPH RESOLVES, by callee ({len(hits)})"], limit
    for callee, hs in _by_callee(hits):
        out.append(f"  -> {short_name(callee)} ({mounts.to_text(callee.split(':')[0])}): {len(hs)} {'line' if len(hs) == 1 else 'lines'}")
        out += [f"  {_line(h)}" for h in hs[:room]]
        room = max(room - len(hs), 0)
    return [*out, *_more(len(hits) - limit)]


def _calls_other(hits: list[Hit], mounts: Mounts) -> list[str]:
    """Calls the graph resolves to other symbols, one line per callee."""
    if not hits:
        return []
    out = [f"\n{KINDS['calls-other'].heading} ({len(hits)}): not the target, per the graph"]
    for callee, hs in _by_callee(hits):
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
        f"\nGRAPH-ONLY ({len(edges)}): edges into the target from a def with no code use of these names (an alias, a dynamic call, a value "
        "given by its position): read each"
    ]
    out += [f"  {g.path}:{g.line or '?'}  in {short_name(g.caller)}  ({g.via})" for g in edges[:limit]]
    return out


def _verdict_of_a_word(s: Sites, include_tests: bool, left_out: int, longest: int) -> list[str]:
    """The last line where a word was asked for: how much there is to read, and what is not printed above."""
    in_tests = 0 if include_tests else sum(h.is_test for h in s.hits)
    not_listed = [f"{left_out} hit(s) are not listed above: --limit {longest} lists them"] if left_out else []
    not_listed += [f"{in_tests} in tests: --tests lists them"] if in_tests else []
    said = "; ".join(not_listed) or "every hit is listed above"
    return [f"Name mode (no graph symbol): {s.open_items(include_tests)} code line(s) to decide by reading; {said}."]


def _verdict(s: Sites, include_tests: bool) -> list[str]:
    """The last lines: the confirmed callers and the number of lines still open (the skills' gate reads ``Open: 0``)."""
    n_open = s.open_items(include_tests)
    callers = [caller + (" (uncertain)" if uncertain else "") for caller, uncertain in s.doubtful_callers(include_tests).items()]
    complete = (
        "The caller list is complete for these names." if n_open == 0 else "Until they are decided, the caller list is a lower bound."
    )
    return [
        f"Direct callers, graph-confirmed ({len(callers)}): " + (", ".join(callers) if callers else "none"),
        f"Open: {n_open} line(s) to decide by reading (unresolved calls, other references, name strings, graph-only). {complete}",
    ]
