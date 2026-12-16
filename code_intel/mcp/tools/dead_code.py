"""Dead-code tool: what to delete, where, and why.

One data core (``dead_code_data``) serves the MCP tool, the ``code-intel dead`` CLI and the PR comment's "dead code
the diff adds", so the three never disagree.

Why the default output lists symbols: before, the default printed only ``Confirmed: 13 | Possibly dead: 49`` and named
nothing (``include=["all"]`` was needed to see a single symbol), so the tool answered "how much" and never "what".
It now lists the confirmed-dead symbols grouped by file, densest files first, each with its path:line, kind and the
evidence for the verdict, and stops at a symbol limit and a character budget.

Why "possibly dead" is hidden by default: that tier was built mostly from names the call graph could not resolve,
and on click 8.1.8 nearly all of its 51 symbols were alive. Unresolved reads now keep a symbol alive (pipeline
dead_code.py, ``dead_gap``); what is left in the tier (test-only callers, one low-confidence caller, deprecated) is
listed on request (``include=["possibly_dead"]``) until it measures >= 0.60 precision on the deletion oracle.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from pathlib import PurePosixPath
from typing import Any

from mcp.types import CallToolResult

from code_intel.db import KuzuAdapter
from code_intel.mcp.envelope import Status, tool_error
from code_intel.mcp.hints import dead_code_hints

logger = logging.getLogger(__name__)

#: File extension -> language id (the ids `code-intel languages` prints).
LANGUAGE_OF_SUFFIX: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".go": "go", ".rs": "rust", ".java": "java",
}
LANGUAGES = frozenset(LANGUAGE_OF_SUFFIX.values())
#: The old monorepo-shaped ``scope`` values, kept working for one release: be -> Python, fe -> TS/JS.
LEGACY_SCOPE: dict[str, frozenset[str] | None] = {
    "be": frozenset({"python"}), "fe": frozenset({"typescript", "javascript"}), "cross": None,
}
KINDS = {"function": "Function", "method": "Method", "class": "Class", "constant": "Constant"}
INCLUDE_TAGS = frozenset({"confirmed", "possibly_dead", "all"})
DEFAULT_LIMIT = 30
#: Listing budget in characters (~1.5k tokens): enough for 30 symbols with evidence; the rest is summarised.
CHAR_BUDGET = 6000

_TEST_PARTS = frozenset({"tests", "test", "testing", "__tests__", "spec"})


def language_of(path: str) -> str:
    return LANGUAGE_OF_SUFFIX.get(PurePosixPath(path).suffix, "")


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    name = p.name
    return (bool(_TEST_PARTS & set(p.parts[:-1])) or name.startswith("test_") or name == "conftest.py"
            or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".test.js")))


def _query_dead_symbols(
    adapter: KuzuAdapter, path: str | None, scope: str | None = None, kinds: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Every symbol with a dead / suspected / deprecated status, optionally under a path prefix.

    ``scope`` is accepted for old callers and ignored here (language filtering is done by ``dead_code_data``).
    Constants are included: before, the query left them out, so click's only three confirmed-dead symbols (Windows
    console constants) never appeared in the tool.
    """
    kinds = kinds or tuple(KINDS.values())
    where = "WHERE n.kind IN $kinds AND n.metadata CONTAINS '\"dead_status\"'"
    params: dict[str, Any] = {"kinds": list(kinds)}
    if path:
        where += " AND starts_with(n.file_path, $path)"
        params["path"] = path
    start = time.perf_counter()
    rows = adapter.query(
        f"MATCH (n:CodeNode) {where} RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.metadata",
        params,
    )
    logger.info("Dead code query returned %d rows in %.3fs", len(rows), time.perf_counter() - start)
    results: list[dict[str, Any]] = []
    for row in rows:
        metadata = json.loads(row[6]) if row[6] else {}
        status = metadata.get("dead_status", "alive")
        if status in ("dead", "suspected", "deprecated"):
            results.append({
                "id": row[0], "name": row[1], "kind": row[2], "file_path": row[3], "start_line": row[4],
                "end_line": row[5], "dead_status": status, "dead_reason": metadata.get("dead_reason", ""),
                "dead_detail": metadata.get("dead_detail", ""), "dead_evidence": metadata.get("dead_evidence", ""),
            })
    return results


class BadArgument(ValueError):
    """An argument value the tool cannot use; the message says which values it takes."""


def _languages(language: str | list[str] | None, scope: str | None) -> frozenset[str] | None:
    wanted: set[str] = set()
    if language:
        for lang in [language] if isinstance(language, str) else language:
            if lang not in LANGUAGES:
                raise BadArgument(f"language {lang!r} is not one of: {', '.join(sorted(LANGUAGES))}")
            wanted.add(lang)
    if scope is not None:
        if scope not in LEGACY_SCOPE:
            raise BadArgument(f"scope {scope!r} is not one of: be, fe, cross (deprecated: use language=)")
        legacy = LEGACY_SCOPE[scope]
        if legacy is not None:
            wanted |= legacy
    return frozenset(wanted) or None


def dead_code_data(
    adapter: KuzuAdapter,
    path: str | None = None,
    *,
    language: str | list[str] | None = None,
    kind: str | list[str] | None = None,
    include_tests: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    """The dead-code answer as data: confirmed and possibly-dead symbols after the path / language / kind filters.

    Raises BadArgument for a language, kind or legacy scope value the tool does not know.
    """
    langs = _languages(language, scope)
    kinds: tuple[str, ...] | None = None
    if kind:
        names = [kind] if isinstance(kind, str) else list(kind)
        bad = [k for k in names if k.lower() not in KINDS]
        if bad:
            raise BadArgument(f"kind {bad[0]!r} is not one of: {', '.join(KINDS)}")
        kinds = tuple(KINDS[k.lower()] for k in names)
    syms = _query_dead_symbols(adapter, path, kinds=kinds)
    if langs is not None:
        syms = [s for s in syms if language_of(s["file_path"] or "") in langs]
    hidden_tests = 0
    if not include_tests:
        kept = [s for s in syms if not is_test_path(s["file_path"] or "")]
        hidden_tests = sum(1 for s in syms if s["dead_status"] == "dead") - sum(1 for s in kept if s["dead_status"] == "dead")
        syms = kept
    order = lambda s: (s["file_path"] or "", s["start_line"] or 0, s["name"] or "")  # noqa: E731
    confirmed = sorted((s for s in syms if s["dead_status"] == "dead"), key=order)
    possibly = sorted(({**s, "status": s["dead_status"]} for s in syms if s["dead_status"] != "dead"), key=order)
    return {
        "path": path or "", "languages": sorted(langs) if langs else [], "confirmed": confirmed, "possibly": possibly,
        "counts": {"confirmed": len(confirmed), "possibly": len(possibly), "hidden_test_symbols": hidden_tests,
                   "files": len({s["file_path"] for s in confirmed})},
    }


def _by_file(symbols: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Files with the most dead symbols first (that is where deleting pays most), then by path."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in symbols:
        groups[s["file_path"]].append(s)
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))


def _why(sym: dict[str, Any]) -> str:
    return sym.get("dead_evidence") or sym.get("dead_reason") or ""


def _listing(title: str, symbols: list[dict[str, Any]], limit: int, budget: int) -> tuple[list[str], int]:
    """Markdown for one tier, grouped by file, cut at ``limit`` symbols or ``budget`` characters. Returns lines, shown."""
    lines = [f"## {title} ({len(symbols)})", ""]
    shown, used = 0, 0
    for file_path, syms in _by_file(symbols):
        if shown >= limit or used >= budget:
            break
        head = f"### {file_path} ({len(syms)})"
        lines.append(head)
        used += len(head)
        for s in syms:
            if shown >= limit or used >= budget:
                break
            tag = s.get("dead_detail") or s.get("status") if s.get("status") and s["status"] != "dead" else ""
            status = f" [{tag}]" if tag else ""
            row = f"- L{s['start_line']} `{s['name']}` ({s['kind']}){status}: {_why(s)}"
            lines.append(row)
            used += len(row)
            shown += 1
        lines.append("")
    rest = len(symbols) - shown
    if rest > 0:
        files_left = len({s["file_path"] for s in symbols}) - len({s["file_path"] for s in _shown(symbols, shown)})
        lines.append(f"... {rest} more in {max(files_left, 1)} files: narrow with path= or raise limit=.")
        lines.append("")
    return lines, shown


def _shown(symbols: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _, syms in _by_file(symbols):
        for s in syms:
            if len(out) >= n:
                return out
            out.append(s)
    return out


def format_dead_code(
    adapter: KuzuAdapter,
    path: str | None,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: str | None = None,
    *,
    language: str | list[str] | None = None,
    kind: str | list[str] | None = None,
    limit: int = DEFAULT_LIMIT,
    include_tests: bool = False,
) -> str | CallToolResult:
    """Confirmed-dead symbols (always listed), plus the possibly-dead tier when ``include`` asks for it.

    ``include`` tags: ``confirmed`` (the default), ``possibly_dead``, ``all``. An unknown tag, language, kind or
    legacy scope value is a ``bad_input`` error, not silently ignored.
    """
    tags = set(include or [])
    unknown = sorted(tags - INCLUDE_TAGS)
    if unknown:
        return tool_error(Status.BAD_INPUT, f"Unknown include tag {unknown[0]!r}; use: {', '.join(sorted(INCLUDE_TAGS))}.",
                          argument="include", value=unknown[0])
    if limit < 1:
        return tool_error(Status.BAD_INPUT, "limit must be >= 1.", argument="limit", value=limit)
    try:
        data = dead_code_data(adapter, path, language=language, kind=kind, include_tests=include_tests, scope=scope)
    except BadArgument as exc:
        return tool_error(Status.BAD_INPUT, str(exc) + ".", reason=str(exc))

    show_possibly = "all" in tags or "possibly_dead" in tags
    confirmed, possibly, counts = data["confirmed"], data["possibly"], data["counts"]
    parts: list[str] = [staleness_header] if staleness_header else []
    filters = [f"path `{path}`"] if path else []
    if data["languages"]:
        filters.append("language " + ", ".join(data["languages"]))
    if kind:
        filters.append("kind " + (kind if isinstance(kind, str) else ", ".join(kind)))
    scope_txt = f" ({'; '.join(filters)})" if filters else ""
    parts.append(f"# Dead code{scope_txt}: {counts['confirmed']} confirmed in {counts['files']} files\n")
    if scope is not None:
        parts.append(f"_scope={scope!r} is deprecated: use language= (be = python, fe = typescript/javascript)._\n")

    if confirmed:
        lines, _ = _listing("Confirmed dead", confirmed, limit, CHAR_BUDGET)
        parts.extend(lines)
    else:
        parts.append("No confirmed dead code.\n")

    if show_possibly:
        if possibly:
            lines, _ = _listing("Possibly dead", possibly, limit, CHAR_BUDGET)
            parts.extend(lines)
        else:
            parts.append("## Possibly dead (0)\n")
    elif possibly:
        parts.append(f"_{len(possibly)} possibly dead (test-only callers, one low-confidence caller, deprecated) not "
                     "listed: include=[\"possibly_dead\"] lists them._\n")
    if counts["hidden_test_symbols"]:
        parts.append(f"_{counts['hidden_test_symbols']} dead symbols in test files not listed: include_tests=true._\n")
    if include_hints:
        parts.append(dead_code_hints(len(confirmed), len(possibly)))
    return "\n".join(parts)


def forbid_unknown_arguments(mcp: Any, tool_name: str) -> None:
    """Make a registered FastMCP tool reject arguments it does not declare (isError, not silent).

    FastMCP builds each tool's argument model with pydantic's default ``extra="ignore"``, so a misspelt argument
    (``paths=``, ``lang=``) was dropped and the call answered as if it had not been passed. Rebuilding the model with
    ``extra="forbid"`` makes the call fail with a validation error that names the argument, and the input schema
    advertises ``additionalProperties: false`` so clients can see it.
    """
    from pydantic import ConfigDict

    tool = mcp._tool_manager.get_tool(tool_name)  # noqa: SLF001 - FastMCP has no public hook for this
    if tool is None:
        return
    base = tool.fn_metadata.arg_model
    strict = type(base.__name__, (base,), {
        "model_config": ConfigDict(**{**base.model_config, "extra": "forbid"}),
        "__module__": base.__module__,
    })
    tool.fn_metadata.arg_model = strict
    tool.parameters = {**tool.parameters, "additionalProperties": False}
