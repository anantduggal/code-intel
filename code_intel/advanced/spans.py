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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.resolve import NodeInfo, node_infos
from code_intel.db import KuzuAdapter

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
_SOURCE_EXTS = frozenset({".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".go", ".java",
                          ".kt", ".rb", ".rs", ".scala", ".cs", ".php", ".swift"})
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


@dataclass
class SpanResult:
    query: str
    matches: list[SpanMatch] = field(default_factory=list)
    how: str = ""  # exact / pattern / glob / case-insensitive / list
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
    starts: list[int] = []  # line start offsets, computed on the first match only
    seen: set[tuple[int, str]] = set()
    out: list[SpanSite] = []
    for label, rx, exts, need in _COMPILED:
        if (exts is not None and ext not in exts) or not any(n in text for n in need):
            continue
        for m in rx.finditer(text):
            pos = m.start("name")
            name, dynamic = _pattern(m.group("prefix") or "", m.group("q"), m.group("name"))
            if not name.strip("* ") or (pos, name) in seen:
                continue
            seen.add((pos, name))
            if not starts:
                starts = [0, *(i + 1 for i, ch in enumerate(text) if ch == "\n")]
            line = bisect.bisect_right(starts, m.start())
            binding = None
            if label == "effect":
                bound = _BINDING.search(text[starts[line - 1]: m.start()])
                binding = bound.group(1) if bound else None
            out.append(SpanSite(name=name, dynamic=dynamic, file_path=file_path, line=line, form=label,
                                binding=binding))
    # The same call matched by two forms (``Effect.withSpan`` and bare ``withSpan``) is one site.
    unique: dict[tuple[str, int, str], SpanSite] = {}
    for s in out:
        unique.setdefault((s.name, s.line, s.file_path), s)
    return sorted(unique.values(), key=lambda s: s.line)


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
        self.files = [f for f in files if os.path.splitext(f)[1].lower() in _SOURCE_EXTS]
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
                sites: list[SpanSite] = []
                if st.st_size <= _MAX_FILE_BYTES:
                    try:
                        sites = extract_spans(disk.read_text(encoding="utf-8", errors="replace"), gp)
                    except OSError:
                        sites = []
                self._state[gp] = (*key, sites)
                read += 1
        return read

    def sites(self) -> list[SpanSite]:
        return [s for _, _, sites in self._state.values() for s in sites]


_INDEXES: dict[tuple[Any, ...], SpanIndex] = {}
_INDEXES_LOCK = threading.Lock()


def span_index(adapter: KuzuAdapter, roots: dict[str, Path]) -> SpanIndex:
    """The process-wide index for this graph and these roots (created on first use)."""
    key = (id(adapter), tuple(sorted((k, str(v)) for k, v in roots.items())))
    with _INDEXES_LOCK:
        idx = _INDEXES.get(key)
        if idx is None:
            files = [r[0] for r in adapter.query("MATCH (n:CodeNode) WHERE n.kind = 'File' RETURN n.file_path")]
            idx = _INDEXES[key] = SpanIndex(sorted(files), roots)
    return idx


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------


def _attribute(adapter: KuzuAdapter, sites: list[SpanSite], texts: dict[str, list[str]]) -> dict[SpanSite, NodeInfo]:
    """The symbol each site belongs to: a decorator's function, else the innermost definition around the line."""
    files = sorted({s.file_path for s in sites})
    if not files:
        return {}
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.file_path IN $files AND n.kind IN $kinds AND n.start_line IS NOT NULL "
        "RETURN n.id",
        {"files": files, "kinds": list(_ATTRIBUTE_KINDS)},
    )
    infos = node_infos(adapter, [r[0] for r in rows])
    by_file: dict[str, list[NodeInfo]] = {}
    for info in infos.values():
        by_file.setdefault(info.file_path, []).append(info)
    file_nodes = node_infos(adapter, [f"{f}:{f.rsplit('/', 1)[-1]}:File" for f in files])
    out: dict[SpanSite, NodeInfo] = {}
    for site in sites:
        nodes = by_file.get(site.file_path, [])
        lines = texts.get(site.file_path) or []
        text_line = lines[site.line - 1].lstrip() if 0 < site.line <= len(lines) else ""
        chosen: NodeInfo | None = None
        if text_line.startswith("@"):  # a decorator names the span of the definition below it
            below = [n for n in nodes if n.kind in _CALLABLE_KINDS and n.start_line is not None
                     and site.line <= n.start_line <= site.line + 20]
            if below:
                chosen = min(below, key=lambda n: (n.start_line, (n.end_line or n.start_line) - n.start_line))
        if chosen is None:
            around = [n for n in nodes if n.start_line is not None and n.start_line <= site.line
                      <= (n.end_line or n.start_line)]
            if around:
                chosen = min(around, key=lambda n: ((n.end_line or n.start_line) - n.start_line, -n.start_line))
        if chosen is None:
            chosen = file_nodes.get(f"{site.file_path}:{site.file_path.rsplit('/', 1)[-1]}:File")
        if chosen is not None:
            out[site] = chosen
    return out


def _impact_summary(adapter: KuzuAdapter, match: SpanMatch) -> None:
    from code_intel.mcp.tools.impact import _batch_bfs, _test_files

    if match.symbol is None or match.symbol.kind == "File":
        return
    tiers = _batch_bfs(adapter, match.symbol.id, 3)
    deps = [s for syms in tiers.values() for s in syms]
    direct = sorted((s for s in deps if s["depth"] == 1), key=lambda s: (-s["path_confidence"], s["file_path"] or ""))
    match.caller_count = len(direct)
    match.dependents = len(deps)
    match.callers = list(node_infos(adapter, [s["id"] for s in direct[:3]]).values())
    match.test_files = _test_files(tiers)[:5]


def find_span(
    adapter: KuzuAdapter,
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
        counts: dict[str, int] = {}
        for s in sites:
            counts[s.name] = counts.get(s.name, 0) + 1
        result.how = "list"
        result.listing = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        result.elapsed_ms = (time.perf_counter() - start) * 1000
        return result

    hits = [s for s in sites if not s.dynamic and s.name == q]
    result.how = "exact"
    if "*" in q or "?" in q:
        hits, result.how = [s for s in sites if fnmatch.fnmatchcase(s.name, q)], "glob"
    patterns = [s for s in sites if s.dynamic and s.matches(q)]
    if patterns:
        hits += patterns
        result.how = "exact + pattern" if hits[: -len(patterns)] else "pattern"
    if not hits:
        low = q.lower()
        hits = [s for s in sites if not s.dynamic and s.name.lower() == low]
        result.how = "case-insensitive"
    if not hits:
        low = q.lower()
        near = sorted({s.name for s in sites if low in s.name.lower() or s.name.lower() in low},
                      key=lambda n: (abs(len(n) - len(q)), n))
        result.suggestions = near[:5]
        result.how = "none"
        result.elapsed_ms = (time.perf_counter() - start) * 1000
        return result

    hits.sort(key=lambda s: (s.dynamic, s.file_path, s.line))
    texts: dict[str, list[str]] = {}
    for s in hits:
        if s.file_path not in texts:
            disk = _disk_path(s.file_path, roots)
            try:
                texts[s.file_path] = disk.read_text(encoding="utf-8", errors="replace").splitlines() if disk else []
            except OSError:
                texts[s.file_path] = []
    owners = _attribute(adapter, hits, texts)
    for s in hits[: max(1, max_sites)]:
        match = SpanMatch(site=s, symbol=owners.get(s))
        if with_impact:
            _impact_summary(adapter, match)
        result.matches.append(match)
    result.total_sites = len(hits)
    result.elapsed_ms = (time.perf_counter() - start) * 1000
    return result


# ---------------------------------------------------------------------------
# Format
# ---------------------------------------------------------------------------


def format_span(result: SpanResult, *, token_budget: int = DEFAULT_TOKEN_BUDGET) -> str:
    budget = Budget(token_budget)
    if result.how == "list":
        budget.add(f"# span names: {result.total_names} names at {result.total_sites} sites "
                   f"({result.files_scanned} files scanned, {result.elapsed_ms:.0f} ms)")
        if not result.listing:
            budget.add("No span-creating calls with a literal name (OpenTelemetry, Effect, tracer.trace, logfire).")
            return budget.text()
        shown = 0
        for name, count in result.listing:
            if not budget.add(f"- `{name}`" + (f" ({count} sites)" if count > 1 else "")):
                break
            shown += 1
        if shown < len(result.listing):
            budget.force(f"…{len(result.listing) - shown} more names (pass a name or a glob like `orders.*`).")
        return budget.text()

    budget.add(f'# span: "{result.query}"')
    if not result.matches:
        text = (f"No span named `{result.query}` among {result.total_names} span names "
                f"({result.files_scanned} files scanned).")
        if result.suggestions:
            text += " Close: " + ", ".join(f"`{s}`" for s in result.suggestions) + "."
        budget.add(text)
        return budget.text()
    n = result.total_sites
    how = {"exact": "", "pattern": " (matched a dynamic name pattern)", "exact + pattern": " (incl. dynamic patterns)",
           "glob": " (glob)", "case-insensitive": " (case-insensitive)"}.get(result.how, "")
    budget.add(f"{n} site{'s' if n != 1 else ''} emit{'' if n != 1 else 's'} it{how}; {result.elapsed_ms:.0f} ms.")
    shown = 0
    for i, m in enumerate(result.matches, 1):
        s = m.site
        sym = m.symbol
        head = (f"\n{i}. {sym.qualified} [{sym.kind}] {sym.location}" if sym else f"\n{i}. (no symbol) {s.file_path}")
        name_note = f' as "{s.name}"' if s.name != result.query else ""
        bound = f", bound to `{s.binding}`" if s.binding else ""
        lines = [head, f"   span at {s.file_path}:{s.line} ({s.form}{', dynamic name' if s.dynamic else ''}{bound})"
                       f"{name_note}"]
        if sym and sym.kind != "File":
            if m.caller_count:
                top = ", ".join(f"{c.qualified} [{c.location}]" for c in m.callers)
                more = f" +{m.caller_count - len(m.callers)} more" if m.caller_count > len(m.callers) else ""
                lines.append(f"   callers {m.caller_count}: {top}{more}; {m.dependents} dependents within 3 hops")
            else:
                lines.append("   no callers in the graph (an entry point, or reached by dispatch the graph misses)")
            lines.append("   tests that reach it: " + (", ".join(m.test_files) if m.test_files else "none found"))
            lines.append(f"   id: `{sym.id}`")
        if not budget.add("\n".join(lines)):
            break
        shown += 1
    if shown < n:
        budget.force(f"\n…{n - shown} more site(s) (raise max_sites or token_budget).")
    if result.matches and result.matches[0].symbol:
        budget.add("\nNext: `impact` on an id above for the full blast radius; `trace` from an entry point to it.")
    return budget.text()
