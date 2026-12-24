"""``span``: which code emits this trace span? Span names (from a failing e2e trace, a slow production trace) mapped
to the symbol that creates them, with its callers and the tests that reach it.

Traces name spans, not functions. This index reads each span-creating call with a literal name and attributes it to
the innermost graph symbol around it (a decorator to the function it decorates):

- OpenTelemetry: ``start_as_current_span`` / ``start_span`` / ``start_active_span`` (Python, decorators too),
  ``startActiveSpan`` / ``startSpan`` (TS/JS), ``tracer.Start(ctx, "x")`` (Go);
- Effect: ``Effect.fn("x")``, ``Effect.withSpan("x")``, ``withSpan`` / ``useSpan`` / ``makeSpan(Scoped)``;
- ``tracer.trace("x")`` / ``tracer.wrap("x")`` (Datadog-style), ``logfire.span("x")`` / ``logfire.instrument("x")``,
  ``start_span(..., name="x")`` / ``start_transaction(name="x")``.

An f-string or template literal (``f"orders.{op}"``, ``\\`orders.${op}\\```) is kept as a pattern (``orders.*``), so
a concrete name from a trace still finds it. The index is built on first use, not at build time: no build cost, and it
follows the working tree (a file whose size or mtime changed is re-read on the next query). Line ranges come from the
last graph build.
"""

from __future__ import annotations

import bisect
import fnmatch
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, NamedTuple

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.resolve import NodeInfo, node_infos
from code_intel.db import GraphStore, among
from code_intel.mcp.formatting import stable_key
from pipeline.languages.of_file import as_text_says, suffix
from search.text_repr import resolve_source_path

_STR = r"""(?P<prefix>[fFrRuUbB]{0,2})(?P<q>"|'|`)(?P<name>(?:\\.|(?!(?P=q)).){1,200}?)(?P=q)"""
#: (label, regex, file extensions or None, substrings one of which the file must contain for the regex to run).
_FORMS: list[tuple[str, str, frozenset[str] | None, tuple[str, ...]]] = [
    ("otel", r"\b(?:start_as_current_span|start_span|start_active_span|startActiveSpan|startSpan)\s*\(\s*"
             r"(?:name\s*=\s*)?" + _STR, None, ("_span", "Span(")),
    ("otel", r"\b(?:start_span|start_transaction)\s*\([^()]*?\bname\s*=\s*" + _STR, None,
     ("start_span", "start_transaction")),
    ("effect", r"\bEffect\s*\.\s*(?:fn|withSpan|useSpan|makeSpan|makeSpanScoped)\s*\(\s*" + _STR, None, ("Effect",)),
    ("effect", r"(?<![\w.])(?:withSpan|useSpan|makeSpanScoped|makeSpan)\s*\(\s*" + _STR, None,
     ("withSpan", "useSpan", "makeSpan")),
    ("tracer", r"\b\w*[tT]racer\w*\s*\.\s*(?:trace|wrap)\s*\(\s*(?:name\s*=\s*)?" + _STR, None,
     ("racer.trace(", "racer.wrap(", "racer .")),
    ("logfire", r"\blogfire\s*\.\s*(?:span|instrument)\s*\(\s*" + _STR, None, ("logfire",)),
    ("otel", r"\.Start\s*\(\s*[\w.]+\s*,\s*" + _STR, frozenset({".go"}), (".Start(",)),
]
_COMPILED = [(label, re.compile(rx), exts, need) for label, rx, exts, need in _FORMS]
#: A file is only scanned when it contains one of these (cheap pre-filter).
_HINTS = ("span", "Span", "tracer", "Tracer", ".Start(", "logfire", "Effect.fn")
_SOURCE_EXTS = frozenset({".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".go",
                          ".java", ".kt", ".rb", ".rs", ".scala", ".cs", ".php", ".swift"})
_MAX_FILE_BYTES = 2_000_000
_ATTRIBUTE_KINDS = ("Function", "Method", "Class", "Interface", "Component", "Hook", "Constant", "Endpoint",
                    "Workflow", "Activity")
_CALLABLE_KINDS = frozenset({"Function", "Method", "Component", "Hook", "Endpoint", "Workflow", "Activity", "Class"})
_DYNAMIC = re.compile(r"\$\{[^}]*\}|\{[^}]*\}")
#: ``const getById = Effect.fn(...)`` / ``getById: Effect.fn(...)``: the name the wrapped function is bound to.
_BINDING = re.compile(r"([A-Za-z_$][\w$]*)\s*(?::\s*[\w$.<>\[\], |]+)?\s*[:=]\s*(?:yield\*\s*)?$")


@dataclass(frozen=True)
class SpanSite:
    name: str  # the literal, or a glob pattern for an f-string / template literal
    dynamic: bool
    file_path: str  # graph path
    line: int
    form: str  # otel / effect / tracer / logfire
    binding: str | None = None  # for Effect.fn: the const / property the traced function is bound to

    def matches(self, query: str) -> bool:
        return fnmatch.fnmatchcase(query, self.name) if self.dynamic else self.name == query


@dataclass
class SpanMatch:
    site: SpanSite
    symbol: NodeInfo | None
    callers: list[NodeInfo] = field(default_factory=list)
    caller_count: int = 0
    dependents: int = 0
    test_files: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "span": self.site.name, "dynamic": self.site.dynamic, "form": self.site.form,
            "file": self.site.file_path, "line": self.site.line, "binding": self.site.binding,
            "symbol": self.symbol.as_dict() if self.symbol else None,
            "callers": [c.as_dict() for c in self.callers], "caller_count": self.caller_count,
            "dependents_3_hops": self.dependents, "test_files": self.test_files,
        }


How = Literal["exact", "pattern", "exact + pattern", "glob", "case-insensitive", "none", "list", ""]
"""How a query matched (see ``_hits``); ``none`` when nothing did, ``list`` for an empty query, ``""`` before lookup."""


@dataclass
class SpanResult:
    query: str
    matches: list[SpanMatch] = field(default_factory=list)
    how: How = ""
    suggestions: list[str] = field(default_factory=list)
    total_names: int = 0
    total_sites: int = 0
    files_scanned: int = 0
    listing: list[tuple[str, int]] = field(default_factory=list)  # (name, sites) when listing
    elapsed_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "query": self.query, "how": self.how, "matches": [m.as_dict() for m in self.matches],
            "suggestions": self.suggestions, "span_names": self.total_names, "span_sites": self.total_sites,
            "files_scanned": self.files_scanned, "listing": [{"name": n, "sites": c} for n, c in self.listing],
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _pattern(prefix: str, quote: str, raw: str) -> tuple[str, bool]:
    if ("f" in prefix.lower() and "{" in raw) or (quote == "`" and "${" in raw):
        return _DYNAMIC.sub("*", raw), True
    return raw, False


def extract_spans(text: str, file_path: str) -> list[SpanSite]:
    """Every literal span name in ``text`` (one file), with its 1-based line."""
    if not any(h in text for h in _HINTS):
        return []
    ext = os.path.splitext(file_path)[1].lower()
    lines = _Lines(text)
    out: list[SpanSite] = []
    for label, rx, exts, need in _COMPILED:
        if (exts is None or ext in exts) and any(n in text for n in need):
            out.extend(_form_sites(label, rx, lines, file_path))
    # One name on one line is one site, from the first form in _FORMS that found it: a call two forms both match
    # (``start_span(name="x")``), or the same name twice on a line.
    unique: dict[tuple[str, int], SpanSite] = {}
    for site in out:
        unique.setdefault((site.name, site.line), site)
    return sorted(unique.values(), key=lambda site: site.line)


def _form_sites(label: str, rx: re.Pattern[str], lines: _Lines, file_path: str) -> Iterator[SpanSite]:
    """The sites one span form finds, skipping a name with nothing literal in it (only ``*`` and spaces)."""
    for m in rx.finditer(lines.text):
        name, dynamic = _pattern(m.group("prefix") or "", m.group("q"), m.group("name"))
        if not name.strip("* "):
            continue
        line = lines.line_of(m.start())
        binding = _binding(lines.text[lines.starts[line - 1] : m.start()]) if label == "effect" else None
        yield SpanSite(name=name, dynamic=dynamic, file_path=file_path, line=line, form=label, binding=binding)


def _binding(before_call: str) -> str | None:
    """For ``Effect.fn``: the const or property the traced function is bound to, from the line's text before the
    call."""
    bound = _BINDING.search(before_call)
    return bound.group(1) if bound else None


class _Lines:
    """A file's text with its line starts, computed on first use: most files the hints let through have no span."""

    def __init__(self, text: str) -> None:
        self.text = text

    @cached_property
    def starts(self) -> list[int]:
        return [0, *(i + 1 for i, ch in enumerate(self.text) if ch == "\n")]

    def line_of(self, offset: int) -> int:
        """The 1-based line of a character offset."""
        return bisect.bisect_right(self.starts, offset)


# ---------------------------------------------------------------------------
# Index (built on first use, refreshed per file by size + mtime)
# ---------------------------------------------------------------------------


def _disk_path(graph_path: str, roots: dict[str, Path]) -> Path | None:
    for prefix in sorted(roots, key=len, reverse=True):
        if graph_path.startswith(prefix):
            return roots[prefix] / graph_path[len(prefix):]
    return None


class SpanIndex:
    """Span sites of every source file in the graph, read from disk under ``roots`` (graph prefix -> directory)."""

    def __init__(self, files: list[str], roots: dict[str, Path]) -> None:
        self.roots = roots
        self.files = [f for f in files if os.path.splitext(f)[1].lower() in _SOURCE_EXTS or not suffix(f)]
        self._state: dict[str, tuple[int, int, list[SpanSite]]] = {}
        self._lock = threading.Lock()

    def refresh(self) -> int:
        """Re-read files that changed since the last call; returns how many were read."""
        read = 0
        with self._lock:
            for gp in self.files:
                disk = _disk_path(gp, self.roots)
                if disk is None:
                    continue
                try:
                    st = disk.stat()
                except OSError:
                    self._state.pop(gp, None)
                    continue
                key = (st.st_mtime_ns, st.st_size)
                old = self._state.get(gp)
                if old is not None and old[:2] == key:
                    continue
                inside = resolve_source_path(gp, self.roots)
                if inside is None:  # not kept: the file itself can come back with the size and time of the link's target
                    self._state.pop(gp, None)
                    continue
                text = _read_text(inside) if st.st_size <= _MAX_FILE_BYTES else ""
                sites = extract_spans(text, gp) if suffix(as_text_says(gp, text)) else []  # a Makefile has none
                self._state[gp] = (*key, sites)
                read += 1
        return read

    def sites(self) -> list[SpanSite]:
        return [s for _, _, sites in self._state.values() for s in sites]


_INDEXES: dict[tuple[Any, ...], SpanIndex] = {}
_INDEXES_LOCK = threading.Lock()


def span_index(adapter: GraphStore, roots: dict[str, Path]) -> SpanIndex:
    """The process-wide index for this graph and these roots (created on first use)."""
    key = (id(adapter), tuple(sorted((k, str(v)) for k, v in roots.items())))
    with _INDEXES_LOCK:
        idx = _INDEXES.get(key)
        if idx is None:
            files = [r[0] for r in adapter.query("SELECT file_path FROM CodeNode WHERE kind = 'File'")]
            idx = _INDEXES[key] = SpanIndex(sorted(files), roots)
    return idx


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------


class _Def(NamedTuple):
    """A definition with a start line, and the line range it covers."""

    node: NodeInfo
    start: int
    end: int  # the start line, when the graph has no end line (or 0)


def _attribute(adapter: GraphStore, sites: list[SpanSite], texts: dict[str, list[str]]) -> dict[SpanSite, NodeInfo]:
    """The symbol each site belongs to: for a span in a decorator, the callable it decorates; else the innermost
    definition around the line; else its file. A site with none of these is left out."""
    files = sorted({s.file_path for s in sites})
    if not files:
        return {}
    defs = _definitions_by_file(adapter, files)
    file_nodes = node_infos(adapter, [_file_id(f) for f in files])
    out: dict[SpanSite, NodeInfo] = {}
    for site in sites:
        in_file = defs.get(site.file_path, [])
        chosen = _decorated(site, in_file, texts.get(site.file_path) or [])
        if chosen is None:
            chosen = _innermost(site, in_file)
        if chosen is None:
            chosen = file_nodes.get(_file_id(site.file_path))
        if chosen is not None:
            out[site] = chosen
    return out


def _definitions_by_file(adapter: GraphStore, files: list[str]) -> dict[str, list[_Def]]:
    """The definitions of the kinds a span can belong to, in these files."""
    rows = adapter.query(
        f"SELECT id FROM CodeNode WHERE file_path {among('files')} AND kind {among('kinds')} AND start_line IS NOT NULL",
        {"files": files, "kinds": list(_ATTRIBUTE_KINDS)},
    )
    by_file: dict[str, list[_Def]] = {}
    for info in node_infos(adapter, [r[0] for r in rows]).values():
        if info.start_line is not None:  # the query already drops these: this tells the type checker
            by_file.setdefault(info.file_path, []).append(_Def(info, info.start_line, info.end_line or info.start_line))
    return by_file


def _decorated(site: SpanSite, defs: list[_Def], lines: list[str]) -> NodeInfo | None:
    """For a span named in a decorator (its line starts with ``@``): the callable it decorates, the first to start on
    that line or up to 20 lines below (the shortest on a tie)."""
    text_line = lines[site.line - 1].lstrip() if 0 < site.line <= len(lines) else ""
    if not text_line.startswith("@"):
        return None
    below = [d for d in defs if d.node.kind in _CALLABLE_KINDS and site.line <= d.start <= site.line + 20]
    return min(below, key=lambda d: (d.start, d.end - d.start)).node if below else None


def _innermost(site: SpanSite, defs: list[_Def]) -> NodeInfo | None:
    """The shortest definition whose lines hold the site's (the later-starting one on a tie)."""
    around = [d for d in defs if d.start <= site.line <= d.end]
    return min(around, key=lambda d: (d.end - d.start, -d.start)).node if around else None


def _file_id(file_path: str) -> str:
    return f"{file_path}:{file_path.rsplit('/', 1)[-1]}:File"


def _impact_summary(adapter: GraphStore, match: SpanMatch) -> None:
    from code_intel.mcp.tools.impact import _batch_bfs, _test_files

    if match.symbol is None or match.symbol.kind == "File":
        return
    tiers = _batch_bfs(adapter, match.symbol.id, 3)
    deps = [s for syms in tiers.values() for s in syms]
    direct = sorted((s for s in deps if s["depth"] == 1), key=stable_key)  # a total order: ties don't follow storage
    match.caller_count = len(direct)
    match.dependents = len(deps)
    first = [s["id"] for s in direct[:3]]
    infos = node_infos(adapter, first)  # keyed by id, in the database's order
    match.callers = [infos[i] for i in first if i in infos]
    match.test_files = _test_files(tiers)[:5]


def find_span(
    adapter: GraphStore,
    name: str,
    roots: dict[str, Path],
    *,
    max_sites: int = 5,
    with_impact: bool = True,
) -> SpanResult:
    """Sites that emit span ``name`` (exact, then patterns; ``*`` globs; empty lists every span name)."""
    start = time.perf_counter()
    idx = span_index(adapter, roots)
    idx.refresh()
    sites = idx.sites()
    q = name.strip()
    result = SpanResult(query=q, total_sites=len(sites), total_names=len({s.name for s in sites}),
                        files_scanned=len(idx.files))
    if not q or q == "*":
        result.how, result.listing = "list", _listing(sites)
    else:
        hits, result.how = _hits(sites, q)
        if hits:
            _add_matches(result, adapter, hits, roots, max_sites=max_sites, with_impact=with_impact)
        else:
            result.how, result.suggestions = "none", _near_names(sites, q)
    result.elapsed_ms = (time.perf_counter() - start) * 1000
    return result


def _listing(sites: list[SpanSite]) -> list[tuple[str, int]]:
    """Every span name with its number of sites, most sites first, then by name."""
    return sorted(Counter(s.name for s in sites).items(), key=lambda kv: (-kv[1], kv[0]))


def _hits(sites: list[SpanSite], q: str) -> tuple[list[SpanSite], How]:
    """The sites a query names, and how they matched (``SpanResult.how``).

    A query with ``*`` or ``?`` is a glob over the names (dynamic ones included), anything else an exact literal name.
    Then the dynamic sites whose pattern fits the query, and that the first step did not find, are added: ``how``
    becomes "pattern", or "exact + pattern" when the first step found any (for a glob too). With no hit, the literal
    names equal to the query but for case.
    """
    hits, how = _named(sites, q)
    found = set(hits)  # a glob can already have found a dynamic site (the glob ``orders.*`` finds ``orders.*``)
    patterns = [s for s in sites if s.dynamic and s.matches(q) and s not in found]
    if patterns:
        how = "exact + pattern" if hits else "pattern"
        hits += patterns
    if not hits:
        hits, how = _named_but_for_case(sites, q), "case-insensitive"
    return hits, how


def _named(sites: list[SpanSite], q: str) -> tuple[list[SpanSite], How]:
    if "*" in q or "?" in q:
        return [s for s in sites if fnmatch.fnmatchcase(s.name, q)], "glob"
    return [s for s in sites if not s.dynamic and s.name == q], "exact"


def _named_but_for_case(sites: list[SpanSite], q: str) -> list[SpanSite]:
    low = q.lower()
    return [s for s in sites if not s.dynamic and s.name.lower() == low]


def _near_names(sites: list[SpanSite], q: str) -> list[str]:
    """Up to five span names that contain the query or that it contains (ignoring case), the closest in length first."""
    low = q.lower()
    near = {s.name for s in sites if low in s.name.lower() or s.name.lower() in low}
    return sorted(near, key=lambda n: (abs(len(n) - len(q)), n))[:5]


def _add_matches(
    result: SpanResult, adapter: GraphStore, hits: list[SpanSite], roots: dict[str, Path], *, max_sites: int,
    with_impact: bool,
) -> None:
    """Sort ``hits`` (literal names first, then by file and line) and add the first ``max_sites`` of them (at least
    one) to ``result``, each with the symbol it belongs to and, with ``with_impact``, that symbol's callers and tests.
    ``result.total_sites`` becomes the number of hits."""
    hits.sort(key=lambda s: (s.dynamic, s.file_path, s.line))
    owners = _attribute(adapter, hits, _source_lines({s.file_path for s in hits}, roots))
    for site in hits[: max(1, max_sites)]:
        match = SpanMatch(site=site, symbol=owners.get(site))
        if with_impact:
            _impact_summary(adapter, match)
        result.matches.append(match)
    result.total_sites = len(hits)


def _source_lines(file_paths: set[str], roots: dict[str, Path]) -> dict[str, list[str]]:
    """Each file's lines as they are on disk now ([] for a file that can't be read)."""
    return {file_path: _read_text(resolve_source_path(file_path, roots)).splitlines() for file_path in file_paths}


def _read_text(disk: Path | None) -> str:
    """A source file's text ("" if it can't be read); undecodable bytes are replaced."""
    try:
        return disk.read_text(encoding="utf-8", errors="replace") if disk else ""
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Format
# ---------------------------------------------------------------------------


_HOW_NOTES: dict[How, str] = {
    "exact": "",
    "pattern": " (matched a dynamic name pattern)",
    "exact + pattern": " (incl. dynamic patterns)",
    "glob": " (glob)",
    "case-insensitive": " (case-insensitive)",
}


def format_span(result: SpanResult, *, token_budget: int = DEFAULT_TOKEN_BUDGET) -> str:
    """The reply for a ``find_span`` result, fitted to ``token_budget`` (a closing note on what was cut may go a little
    over): the span names (an empty query), why nothing matched, or each matching site with its symbol, callers and
    tests."""
    budget = Budget(token_budget)
    if result.how == "list":
        _format_listing(result, budget)
        return budget.text()
    budget.add(f'# span: "{result.query}"')
    if result.matches:
        _format_matches(result, budget)
    else:
        _format_no_match(result, budget)
    return budget.text()


def _format_listing(result: SpanResult, budget: Budget) -> None:
    budget.add(f"# span names: {result.total_names} names at {result.total_sites} sites "
               f"({result.files_scanned} files scanned, {result.elapsed_ms:.0f} ms)")
    if not result.listing:
        budget.add("No span-creating calls with a literal name (OpenTelemetry, Effect, tracer.trace, logfire).")
        return
    shown = 0
    for name, count in result.listing:
        if not budget.add(f"- `{name}`" + (f" ({count} sites)" if count > 1 else "")):
            break
        shown += 1
    if shown < len(result.listing):
        budget.force(f"…{len(result.listing) - shown} more names (pass a name or a glob like `orders.*`).")


def _format_no_match(result: SpanResult, budget: Budget) -> None:
    text = (f"No span named `{result.query}` among {result.total_names} span names "
            f"({result.files_scanned} files scanned).")
    if result.suggestions:
        text += " Close: " + ", ".join(f"`{s}`" for s in result.suggestions) + "."
    budget.add(text)


def _format_matches(result: SpanResult, budget: Budget) -> None:
    n = result.total_sites
    how = _HOW_NOTES.get(result.how, "")
    budget.add(f"{n} site{'s' if n != 1 else ''} emit{'' if n != 1 else 's'} it{how}; {result.elapsed_ms:.0f} ms.")
    shown = 0
    for i, match in enumerate(result.matches, 1):
        if not budget.add("\n".join(_match_lines(i, match, result.query))):
            break
        shown += 1
    if shown < n:
        budget.force(f"\n…{n - shown} more site(s) (raise max_sites or token_budget).")
    if result.matches[0].symbol:
        budget.add("\nNext: `impact` on an id above for the full blast radius; `trace` from an entry point to it.")


def _match_lines(i: int, match: SpanMatch, query: str) -> list[str]:
    """One matching site: where the span is, its symbol, and (for a definition) its callers, tests and id."""
    site, sym = match.site, match.symbol
    head = f"\n{i}. {sym.qualified} [{sym.kind}] {sym.location}" if sym else f"\n{i}. (no symbol) {site.file_path}"
    name_note = f' as "{site.name}"' if site.name != query else ""
    bound = f", bound to `{site.binding}`" if site.binding else ""
    dyn = ", dynamic name" if site.dynamic else ""
    lines = [head, f"   span at {site.file_path}:{site.line} ({site.form}{dyn}{bound}){name_note}"]
    if sym and sym.kind != "File":
        lines += _impact_lines(match)
        lines.append(f"   id: `{sym.id}`")
    return lines


def _impact_lines(match: SpanMatch) -> list[str]:
    if match.caller_count:
        top = ", ".join(f"{c.qualified} [{c.location}]" for c in match.callers)
        more = f" +{match.caller_count - len(match.callers)} more" if match.caller_count > len(match.callers) else ""
        callers = f"   callers {match.caller_count}: {top}{more}; {match.dependents} dependents within 3 hops"
    else:
        callers = "   no callers in the graph (an entry point, or reached by dispatch the graph misses)"
    return [callers, "   tests that reach it: " + (", ".join(match.test_files) if match.test_files else "none found")]
