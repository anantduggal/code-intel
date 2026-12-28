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
from typing import Any, NamedTuple

from mcp.types import CallToolResult

from code_intel.advanced.overview import suggestions
from code_intel.db import GraphStore, among
from code_intel.mcp.envelope import Status, tool_error
from code_intel.mcp.formatting import MAY_BE_LOADED, files_not_imported_heading
from code_intel.mcp.hints import dead_code_hints
from pipeline import test_paths
from pipeline.dead_code import LEGACY_EXPORT_EVIDENCE, dead_export_evidence
from pipeline.languages.of_file import LANGUAGE
from pipeline.unused_imports import DeadImport

logger = logging.getLogger(__name__)

#: File extension -> language id (the ids `code-intel languages` prints).
LANGUAGE_OF_SUFFIX: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".go": "go", ".rs": "rust", ".java": "java",
    ".c": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".c++": "cpp", ".hh": "cpp", ".hpp": "cpp", ".hxx": "cpp",
}
#: A `.h` header is read as C or as C++, as its repository is, and a component file as TypeScript or JavaScript, as its script is: either
#: filter takes it.
EITHER_OF_SUFFIX: dict[str, frozenset[str]] = {
    ".h": frozenset({"c", "cpp"}), ".vue": frozenset({"typescript", "javascript"}), ".svelte": frozenset({"typescript", "javascript"}),
}
LANGUAGES = frozenset(LANGUAGE_OF_SUFFIX.values())
#: The old monorepo-shaped ``scope`` values, kept working for one release: be -> Python, fe -> TS/JS.
LEGACY_SCOPE: dict[str, frozenset[str] | None] = {
    "be": frozenset({"python"}), "fe": frozenset({"typescript", "javascript"}), "cross": None,
}
KINDS = {"function": "Function", "method": "Method", "class": "Class", "constant": "Constant", "component": "Component",
         "hook": "Hook", "import": "Import"}
INCLUDE_TAGS = frozenset({"confirmed", "possibly_dead", "all"})
#: The ``dead_detail`` of a dead symbol that only dead code refers to: the unreachable tier.
UNREACHABLE_DETAIL = "orphaned_chain"
#: That of a possibly dead one in a file whose code no import names.
FILE_NOT_IMPORTED = "file_not_imported"
DEFAULT_LIMIT = 30
#: Listing budget in characters (~1.5k tokens): enough for 30 symbols with evidence; the rest is summarised.
CHAR_BUDGET = 6000

_TEST_PARTS = frozenset({"tests", "test", "testing", "__tests__", "spec"})


def language_of(path: str) -> str:
    """The ``language`` filter's name for *path*, from its suffix; "" when no language filter covers it."""
    return LANGUAGE_OF_SUFFIX.get(PurePosixPath(path).suffix, "")


def _languages_of(path: str) -> frozenset[str]:
    """The ``language`` filters that take *path*: one by its suffix, or either of C and C++ for a `.h` header."""
    suffix = PurePosixPath(path).suffix
    return EITHER_OF_SUFFIX.get(suffix) or frozenset({language_of(path)} - {""})


def is_test_path(path: str) -> bool:
    """Whether *path* is a test file by its directory or file name, in any of the languages dead code covers."""
    p = PurePosixPath(path)
    if p.suffix in test_paths.BY_LANGUAGE:
        return test_paths.is_test_path(path)
    name = p.name
    return (bool(_TEST_PARTS & set(p.parts[:-1])) or name.startswith("test_") or name == "conftest.py"
            or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".test.js")))


#: What the first line says is the plug-in alone, and that of TypeScript reads JavaScript, too.
_BY_FIRST_LINE = {"python": frozenset({"python"}), "typescript": frozenset({"typescript", "javascript"})}


def _is_in(langs: frozenset[str] | None, path: str | None, metadata: dict[str, Any]) -> bool:
    """Whether a symbol is of one of the languages: by its file's ending, or by what the first line of the file names."""
    return langs is None or bool(langs & (_languages_of(path or "") or _BY_FIRST_LINE.get(metadata.get(LANGUAGE) or "", frozenset())))


def _query_dead_symbols(
    adapter: GraphStore, path: str | None, scope: str | None = None, kinds: tuple[str, ...] | None = None,
    langs: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Every symbol with a dead / suspected / deprecated status, optionally under a path prefix.

    ``scope`` is accepted for old callers and ignored here (language filtering is done by ``dead_code_data``).
    Constants are included: before, the query left them out, so click's only three confirmed-dead symbols (Windows
    console constants) never appeared in the tool.
    """
    kinds = kinds or tuple(KINDS.values())
    where = f"WHERE kind {among('kinds')} AND instr(metadata, '\"dead_status\"') > 0"
    params: dict[str, Any] = {"kinds": list(kinds)}
    if path:
        where += " AND starts_with(file_path, :path)"
        params["path"] = path
    start = time.perf_counter()
    rows = adapter.query(
        f"SELECT id, name, kind, file_path, start_line, end_line, metadata FROM CodeNode {where}",
        params,
    )
    logger.info("Dead code query returned %d rows in %.3fs", len(rows), time.perf_counter() - start)
    results: list[dict[str, Any]] = []
    for row in rows:
        metadata = json.loads(row[6]) if row[6] else {}
        status = metadata.get("dead_status", "alive")
        if status in ("dead", "suspected", "deprecated") and _is_in(langs, row[3], metadata):
            evidence = metadata.get("dead_evidence", "")
            legacy_part = f"; {LEGACY_EXPORT_EVIDENCE}; "
            if isinstance(evidence, str) and legacy_part in evidence:
                reason = dead_export_evidence(metadata.get("exported"))
                evidence = evidence.replace(legacy_part, f"; {reason}; ", 1)
            results.append({
                "id": row[0], "name": row[1], "kind": row[2], "file_path": row[3], "start_line": row[4],
                "end_line": row[5], "dead_status": status, "dead_reason": metadata.get("dead_reason", ""),
                "dead_detail": metadata.get("dead_detail", ""), "dead_evidence": evidence,
            })
    return results


def _query_dead_imports(adapter: GraphStore, path: str | None, langs: frozenset[str] | None = None) -> list[dict[str, Any]]:
    """Imports nothing reads, as symbol-shaped rows (kind ``Import``). They are stored on their File node
    (``dead_imports``, pipeline/unused_imports.py); an import is not a graph node."""
    where = "WHERE kind = 'File' AND instr(metadata, '\"dead_imports\"') > 0"
    params: dict[str, Any] = {}
    if path:
        where += " AND starts_with(file_path, :path)"
        params["path"] = path
    rows = adapter.query(f"SELECT file_path, metadata FROM CodeNode {where}", params)
    results: list[dict[str, Any]] = []
    for file_path, raw in rows:
        metadata = json.loads(raw) if raw else {}
        if not _is_in(langs, file_path, metadata):
            continue
        for d in (DeadImport(*row) for row in metadata.get("dead_imports") or []):
            results.append({
                "id": f"{file_path}:{d.bound}@{d.line}:Import", "name": d.symbol, "kind": "Import",
                "file_path": file_path, "start_line": d.line, "end_line": d.line, "dead_status": "dead",
                "dead_reason": "unused import", "dead_detail": "", "dead_evidence": d.evidence,
            })
    return results


class NothingThere(LookupError):
    """No file of the graph lies under the path that was asked for."""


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
    adapter: GraphStore,
    path: str | None = None,
    *,
    language: str | list[str] | None = None,
    kind: str | list[str] | None = None,
    include_tests: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    """The dead-code answer as data: confirmed and possibly-dead symbols after the path / language / kind filters.

    Raises BadArgument for a language, kind or legacy scope value the tool does not know, and NothingThere for a path that the
    graph does not hold: "0 confirmed" would say that all is well there.
    """
    langs = _languages(language, scope)
    kinds = _kinds(kind)
    syms = _dead_symbols(adapter, path, kinds, langs)
    if path and not syms and not adapter.query("SELECT 1 FROM CodeNode WHERE starts_with(file_path, :path) LIMIT 1", {"path": path}):
        near = [name for name in suggestions(adapter, path) if not name.startswith("community ")]
        raise NothingThere(f"no file of the graph lies under {path!r}" + (f"; did you mean {', '.join(near)}?" if near else ""))
    syms, hidden_tests = (syms, 0) if include_tests else _without_tests(syms)
    confirmed, unreachable, possibly = _tiers(syms)
    return {
        "path": path or "", "languages": sorted(langs) if langs else [], "confirmed": confirmed,
        "unreachable": unreachable, "possibly": possibly, "files_not_imported": _files_not_imported(possibly),
        "counts": {"confirmed": len(confirmed), "unreachable": len(unreachable), "possibly": len(possibly),
                   "hidden_test_symbols": hidden_tests, "files": len({s["file_path"] for s in confirmed})},
    }


def _dead_symbols(
    adapter: GraphStore, path: str | None, kinds: tuple[str, ...] | None, langs: frozenset[str] | None
) -> list[dict[str, Any]]:
    """Dead and possibly-dead symbols and unused imports under *path*, of *kinds* in *langs* (None: any)."""
    syms = _query_dead_symbols(adapter, path, kinds=kinds, langs=langs)
    if kinds is None or "Import" in kinds:
        syms += _query_dead_imports(adapter, path, langs)
    return syms


def _kinds(kind: str | list[str] | None) -> tuple[str, ...] | None:
    """The node kinds a ``kind`` argument names (None: every kind); BadArgument for a name not in KINDS."""
    if not kind:
        return None
    names = [kind] if isinstance(kind, str) else list(kind)
    bad = [k for k in names if k.lower() not in KINDS]
    if bad:
        raise BadArgument(f"kind {bad[0]!r} is not one of: {', '.join(KINDS)}")
    return tuple(KINDS[k.lower()] for k in names)


def _without_tests(syms: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """The symbols outside test paths, and how many confirmed-dead ones that hid."""
    kept = [s for s in syms if not is_test_path(s["file_path"] or "")]
    hidden = sum(1 for s in syms if s["dead_status"] == "dead") - sum(1 for s in kept if s["dead_status"] == "dead")
    return kept, hidden


Tiers = tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]


def _tiers(syms: list[dict[str, Any]]) -> Tiers:
    """(confirmed: dead and nothing refers to it; unreachable: dead, and only dead code refers to it; possibly dead
    with its ``status``), each in listing order (docs/decisions/0072-dead-code-tiers.md)."""
    dead = [s for s in syms if s["dead_status"] == "dead"]
    confirmed = sorted((s for s in dead if s.get("dead_detail") != UNREACHABLE_DETAIL), key=_listing_order)
    unreachable = sorted((s for s in dead if s.get("dead_detail") == UNREACHABLE_DETAIL), key=_listing_order)
    possibly = sorted(({**s, "status": s["dead_status"]} for s in syms if s["dead_status"] != "dead"), key=_listing_order)
    return confirmed, unreachable, possibly


def _files_not_imported(possibly: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The TypeScript and JavaScript files whose code no import names, tests aside, each with its exports of which no use is seen."""
    exports: dict[str, list[str]] = defaultdict(list)
    for symbol in possibly:
        if symbol.get("dead_detail") == FILE_NOT_IMPORTED and symbol["kind"] != "Method":  # its class stands there
            exports[symbol["file_path"]].append(symbol["name"])
    return [{"file_path": path, "exports": names} for path, names in sorted(exports.items())]


def _listing_order(sym: dict[str, Any]) -> tuple[str, int, str]:
    return sym["file_path"] or "", sym["start_line"] or 0, sym["name"] or ""


def _by_file(symbols: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Files with the most dead symbols first (that is where deleting pays most), then by path."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in symbols:
        groups[s["file_path"]].append(s)
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))


def _why(sym: dict[str, Any]) -> str:
    return sym.get("dead_evidence") or sym.get("dead_reason") or ""


class _Listed(NamedTuple):
    lines: list[str]
    shown: int  # symbols listed
    used: int  # characters spent on headings and rows


def _listing(title: str, symbols: list[dict[str, Any]], limit: int, budget: int) -> _Listed:
    """Markdown for one tier, grouped by file, cut at ``limit`` symbols or ``budget`` characters."""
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
            row = _row(s)
            lines.append(row)
            used += len(row)
            shown += 1
        lines.append("")
    if len(symbols) > shown:
        lines += [_rest(symbols, shown), ""]
    return _Listed(lines, shown, used)


def _row(sym: dict[str, Any]) -> str:
    tag = sym.get("dead_detail") or sym.get("status") if sym.get("status") and sym["status"] != "dead" else ""
    status = f" [{tag}]" if tag else ""
    return f"- L{sym['start_line']} `{sym['name']}` ({sym['kind']}){status}: {_why(sym)}"


def _rest(symbols: list[dict[str, Any]], shown: int) -> str:
    files_left = len({s["file_path"] for s in symbols}) - len({s["file_path"] for s in _shown(symbols, shown)})
    return f"... {len(symbols) - shown} more in {max(files_left, 1)} files: narrow with path= or raise limit=."


def _shown(symbols: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _, syms in _by_file(symbols):
        for s in syms:
            if len(out) >= n:
                return out
            out.append(s)
    return out


def format_dead_code(
    adapter: GraphStore,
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
    """Confirmed-dead and unreachable symbols (always listed), plus the possibly-dead tier when ``include`` asks
    for it.

    ``include`` tags: ``confirmed`` (the default), ``possibly_dead``, ``all``. An unknown tag, language, kind or
    legacy scope value is a ``bad_input`` error, not silently ignored.
    """
    error = _argument_error(include, limit)
    if error is not None:
        return error
    try:
        data = dead_code_data(adapter, path, language=language, kind=kind, include_tests=include_tests, scope=scope)
    except BadArgument as exc:
        return tool_error(Status.BAD_INPUT, str(exc) + ".", reason=str(exc))
    except NothingThere as exc:
        return tool_error(Status.NOT_FOUND, str(exc), path=path)
    parts: list[str] = [staleness_header] if staleness_header else []
    parts.append(_title(data, path, kind))
    if scope is not None:
        parts.append(f"_scope={scope!r} is deprecated: use language= (be = python, fe = typescript/javascript)._\n")
    show_possibly = bool({"all", "possibly_dead"} & set(include or []))
    parts += _tier_lines(data, limit, show_possibly)
    if include_hints:
        parts.append(dead_code_hints(len(data["confirmed"]), len(data["possibly"]), len(data["unreachable"])))
    return "\n".join(parts)


def _argument_error(include: list[str] | None, limit: int) -> CallToolResult | None:
    unknown = sorted(set(include or []) - INCLUDE_TAGS)
    if unknown:
        return tool_error(Status.BAD_INPUT, f"Unknown include tag {unknown[0]!r}; use: {', '.join(sorted(INCLUDE_TAGS))}.",
                          argument="include", value=unknown[0])
    if limit < 1:
        return tool_error(Status.BAD_INPUT, "limit must be >= 1.", argument="limit", value=limit)
    return None


def _title(data: dict[str, Any], path: str | None, kind: str | list[str] | None) -> str:
    filters = [f"path `{path}`"] if path else []
    if data["languages"]:
        filters.append("language " + ", ".join(data["languages"]))
    if kind:
        filters.append("kind " + (kind if isinstance(kind, str) else ", ".join(kind)))
    scope_txt = f" ({'; '.join(filters)})" if filters else ""
    counts = data["counts"]
    unreachable = f"; {counts['unreachable']} unreachable" if counts["unreachable"] else ""
    return f"# Dead code{scope_txt}: {counts['confirmed']} confirmed in {counts['files']} files{unreachable}\n"


def _tier_lines(data: dict[str, Any], limit: int, show_possibly: bool) -> list[str]:
    possibly = data["possibly"]
    out = _dead_tier_lines(data["confirmed"], data["unreachable"], limit)
    if files := data["files_not_imported"]:
        out += [f"## {files_not_imported_heading(len(files))}", f"_{MAY_BE_LOADED}_", ""]
        out += [f"- {file['file_path']}: {', '.join(file['exports'])}" for file in files[:limit]]
        out += [f"... {len(files) - limit} more: narrow with path= or raise limit=."] if len(files) > limit else []
        out.append("")
    if show_possibly:
        out += _listing("Possibly dead", possibly, limit, CHAR_BUDGET).lines if possibly else ["## Possibly dead (0)\n"]
    elif possibly:
        out.append(f"_{len(possibly)} possibly dead (test-only callers, one low-confidence caller, deprecated) not "
                   "listed: include=[\"possibly_dead\"] lists them._\n")
    if data["counts"]["hidden_test_symbols"]:
        out.append(f"_{data['counts']['hidden_test_symbols']} dead symbols in test files not listed: include_tests=true._\n")
    return out


def _dead_tier_lines(confirmed: list[dict[str, Any]], unreachable: list[dict[str, Any]], limit: int) -> list[str]:
    """Confirmed dead, then Unreachable. The two tiers split what used to be one list, so they share its ``limit``
    and character budget: the unreachable tier gets what the confirmed one leaves."""
    first = _listing("Confirmed dead", confirmed, limit, CHAR_BUDGET) if confirmed else _Listed(["No confirmed dead code.\n"], 0, 0)
    if not unreachable:
        return first.lines
    rest = _listing("Unreachable", unreachable, limit - first.shown, CHAR_BUDGET - first.used).lines
    return [*first.lines, rest[0], "_Only dead code refers to these: delete them together with it._", *rest[1:]]


def forbid_unknown_arguments(mcp: Any, tool_name: str) -> None:
    """Make a registered FastMCP tool reject arguments it does not declare (isError, not silent).

    FastMCP builds each tool's argument model with pydantic's default ``extra="ignore"``, so a misspelt argument
    (``paths=``, ``lang=``) was dropped and the call answered as if it had not been passed. Rebuilding the model with
    ``extra="forbid"`` makes the call fail with a validation error that names the argument, and the input schema
    advertises ``additionalProperties: false`` so clients can see it.
    """
    from pydantic import ConfigDict

    tool = mcp._tool_manager.get_tool(tool_name)  # FastMCP has no public hook for this
    if tool is None:
        return
    base = tool.fn_metadata.arg_model
    strict = type(base.__name__, (base,), {
        "model_config": ConfigDict(**{**base.model_config, "extra": "forbid"}),
        "__module__": base.__module__,
    })
    tool.fn_metadata.arg_model = strict
    tool.parameters = {**tool.parameters, "additionalProperties": False}
