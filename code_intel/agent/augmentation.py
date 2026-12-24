"""Agent augmentation: BM25 lookup + KuzuDB graph enrichment + context formatting.

Provides the core pipeline for the PreToolUse hook: extract query terms from
tool input, search the BM25 index, enrich top matches with graph context
(callers, callees, processes, community), and format as compact markdown.

The hook runs as a new process before many tool calls, and most of them (``git status``, ``grep TODO``) are not
about a symbol. So it first checks the command's words against ``names.json`` (definition names, ~4 ms to load on
Django). Only when some word is a known compound identifier or a rare defined name does it import the BM25 engine
and the graph database. kuzu and pandas alone cost ~200 ms per process.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.freshness.revisions import LinkedState, refuse_links
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.staleness import check_staleness
from code_intel.repo_top import not_of

if TYPE_CHECKING:  # imported lazily: only calls that pass the gate pay for them
    from code_intel.db import KuzuAdapter

logger = logging.getLogger(__name__)

#: Same file as search.build.NAMES_FILE (not imported from there: search.build pulls in the BM25 engine).
_NAMES_FILE = "names.json"

#: A rare name is at least this long and defined at most _RARE_MAX_DEFS times.
_RARE_MIN_LEN = 5
_RARE_MAX_DEFS = 3

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_COMPOUND = re.compile(r"[A-Za-z0-9]_[A-Za-z0-9]|[a-z][A-Z]|\.|[A-Za-z][0-9]")
_CAPITALIZED = re.compile(r"[A-Z][a-z0-9]")
#: Words that read as names but are language constants or receivers in every Python and TypeScript file.
_NOT_SYMBOLS = frozenset({"None", "True", "False", "self", "cls", "this", "null", "undefined"})

# BM25 score threshold -- results below this are filtered out as noise.
_MIN_SCORE = 1.0

# Maximum enriched results to return (keeps context window reasonable).
_MAX_RESULTS = 5

# Generic bash commands that don't produce useful BM25 queries.
_SKIP_BASH_COMMANDS = frozenset(
    {
        "ls",
        "cd",
        "pwd",
        "echo",
        "cat",
        "head",
        "tail",
        "mkdir",
        "rm",
        "cp",
        "mv",
        "chmod",
        "chown",
        "touch",
    }
)


def extract_query(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Extract searchable terms from tool input.

    Args:
        tool_name: The Claude Code tool name (Grep, Glob, Bash).
        tool_input: The tool's input parameters.

    Returns:
        A search query string, or empty string if nothing meaningful.
    """
    if tool_name == "Grep":
        return tool_input.get("pattern", "")

    if tool_name == "Glob":
        pattern = tool_input.get("pattern", "")
        # Split on * and /, keep tokens with len > 2 (exclude file extensions like .py)
        parts = [p for p in pattern.replace("*", " ").replace("/", " ").split() if len(p) > 2 and not p.startswith(".")]
        return " ".join(parts)

    if tool_name == "Bash":
        command = tool_input.get("command", "")
        tokens = command.strip().split()
        if not tokens:
            return ""
        if tokens[0] in _SKIP_BASH_COMMANDS:
            return ""
        return command

    return ""


def load_names(index_dir: Path) -> dict[str, int] | None:
    """Definition name (lower-case) -> count from ``names.json``; None for an index built before it existed."""
    try:
        return json.loads((index_dir / _NAMES_FILE).read_text())["names"]
    except (OSError, ValueError, KeyError):
        return None


def symbol_words(query: str, names: dict[str, int], plain_words: bool = True) -> list[str]:
    """The words of ``query`` that name code and are defined in the index:

    - a compound identifier (``apply_discount``, ``OrderService.place``, ``useDarkMode``, ``utf8``);
    - a capitalized name (``Template``): a class, looked up on purpose;
    - with ``plain_words``, a rare lowercase name (5+ chars, defined at most 3 times). Shell commands pass
      ``plain_words=False``: their plain words are subcommands and flags (``git status``, ``npm run build``).
    """
    out: list[str] = []
    for word in dict.fromkeys(_WORD.findall(query)):
        tail = word.rsplit(".", 1)[-1]
        if tail in _NOT_SYMBOLS:
            continue
        count = names.get(tail.lower(), 0)
        if count == 0:
            continue
        compound = bool(_COMPOUND.search(word.strip("_")))
        capitalized = bool(_CAPITALIZED.match(tail))
        rare = plain_words and len(tail) >= _RARE_MIN_LEN and count <= _RARE_MAX_DEFS
        if compound or capitalized or rare:
            out.append(word)
    return out


def enrich_symbols(adapter: KuzuAdapter, symbol_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Enrich symbol IDs with graph context from KuzuDB.

    For each symbol, queries callers (top-3), callees (top-3), processes,
    community label, and basic node info (name, kind, file_path, start_line).

    Args:
        adapter: An initialized KuzuAdapter connected to the graph DB.
        symbol_ids: List of symbol node IDs to enrich.

    Returns:
        Dict mapping symbol_id to enrichment data.
    """
    enriched: dict[str, dict[str, Any]] = {}

    for sid in symbol_ids:
        # Node metadata
        node = adapter.find_node(sid)
        if node is None:
            continue

        # n.* returns columns in schema order:
        # id(0), name(1), kind(2), file_path(3), start_line(4), ...
        name = node[1]
        kind = node[2]
        file_path = node[3]
        start_line = node[4]

        # Top-3 callers (CALLS edges incoming, ordered by confidence DESC)
        callers = adapter.query(
            "MATCH (other:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
            "WHERE target.id = $symbol_id AND r.type = 'CALLS' "
            "RETURN other.name ORDER BY r.confidence DESC, other.file_path, other.start_line, other.id LIMIT 3",
            {"symbol_id": sid},
        )

        # Top-3 callees (CALLS edges outgoing, ordered by confidence DESC)
        callees = adapter.query(
            "MATCH (source:CodeNode)-[r:CodeRelation]->(other:CodeNode) "
            "WHERE source.id = $symbol_id AND r.type = 'CALLS' "
            "RETURN other.name ORDER BY r.confidence DESC, other.file_path, other.start_line, other.id LIMIT 3",
            {"symbol_id": sid},
        )

        # Processes (STEP_IN_PROCESS edges)
        processes = adapter.query(
            "MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) WHERE sym.id = $symbol_id AND r.type = 'STEP_IN_PROCESS' RETURN proc.name ORDER BY proc.name, proc.id",
            {"symbol_id": sid},
        )

        # Community (MEMBER_OF edge, LIMIT 1)
        community = adapter.query(
            "MATCH (sym:CodeNode)-[r:CodeRelation]->(comm:CodeNode) WHERE sym.id = $symbol_id AND r.type = 'MEMBER_OF' RETURN comm.name ORDER BY comm.id LIMIT 1",
            {"symbol_id": sid},
        )

        enriched[sid] = {
            "name": name,
            "kind": kind,
            "file_path": file_path,
            "start_line": start_line,
            "callers": [row[0] for row in callers],
            "callees": [row[0] for row in callees],
            "processes": [row[0] for row in processes],
            "community": community[0][0] if community else None,
        }

    return enriched


def format_augmented_context(enriched: dict[str, dict[str, Any]]) -> str:
    """Format enriched symbol data as compact markdown context.

    Produces a "Code Intelligence" annotated block with per-symbol sections
    showing kind, callers, callees, processes, and community. Lines with
    empty data are omitted.

    Args:
        enriched: Dict mapping symbol_id to enrichment data (from enrich_symbols).

    Returns:
        Formatted markdown string.
    """
    if not enriched:
        return ""

    lines: list[str] = ["★ Code Intelligence ★", ""]

    for info in enriched.values():
        header = format_symbol_ref(info["name"], info["file_path"], info["start_line"])
        lines.append(f"### {header}")
        lines.append(f"- Kind: {info['kind']}")

        if info["callers"]:
            lines.append(f"- Callers: {', '.join(info['callers'])}")
        if info["callees"]:
            lines.append(f"- Callees: {', '.join(info['callees'])}")
        if info["processes"]:
            lines.append(f"- Processes: {', '.join(info['processes'])}")
        if info["community"]:
            lines.append(f"- Community: {info['community']}")

        lines.append("")

    return "\n".join(lines)


def augment_tool_call(event: dict[str, Any], project_dir: str) -> str | None:
    """Main entry point for the PreToolUse hook augmentation pipeline.

    Extracts query terms from tool input, runs BM25 search, enriches top
    matches with graph context, and returns formatted markdown. Degrades
    gracefully on any error (returns None).

    Args:
        event: The PreToolUse hook event JSON (tool_name, tool_input, cwd).
        project_dir: Path to the project root directory.

    Returns:
        Formatted context string to inject, or None if nothing to inject.
    """
    try:
        return _augment(event, project_dir)
    except Exception:
        # Graceful degradation: never crash the hook
        logger.debug("augment_tool_call failed", exc_info=True)
        return None


def _augment(event: dict[str, Any], project_dir: str) -> str | None:
    """The pipeline, in order; each step that finds nothing to say ends it with None."""
    from code_intel.freshness.revisions import resolve_graph

    db_path = resolve_graph(Path(project_dir) / ".code-intel" / "graph.db")  # the published revision
    bm25_path = db_path.parent / "bm25_index.json"
    if not bm25_path.exists() or not db_path.exists():
        return _setup_prompt_once(project_dir)  # AGENT-004
    query = extract_query(event.get("tool_name", ""), event.get("tool_input", {}))
    gated = _gate(query, load_names(bm25_path.parent), event) if query else None
    if gated is None:
        return None
    hits = _top_hits(bm25_path, *gated)  # AGENT-002
    if not hits:
        return None
    if not_of(Path(project_dir), db_path):  # another repository's, which `build --repo OTHER` wrote here before
        return _setup_prompt_once(project_dir)
    banner = _staleness_banner(project_dir, db_path)  # AGENT-005, before the graph is read
    context = _graph_context(db_path, [doc_id for doc_id, _ in hits])  # AGENT-003
    return banner + context if context else None


def _setup_prompt_once(project_dir: str) -> str | None:
    """The one-time "run code-intel build" prompt when there is no index; None once it has been shown. LinkedState, so the
    hook says nothing, where a link would lead the mark away: a build there would be refused as well."""
    marker = Path(project_dir) / ".code-intel" / ".hook_prompted"
    if marker.exists():
        return None
    refuse_links(marker.parent)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    return "Code intelligence graph not found. Run `code-intel build` to enable."


def _gate(query: str, names: dict[str, int] | None, event: dict[str, Any]) -> tuple[str, set[str]] | None:
    """The query to search and the lower-cased names it asks for; None when no word of it names a defined symbol.

    Only commands that mention a symbol get context, so nothing heavy is imported for the rest. An index built before
    ``names.json`` has no gate: the whole query is searched, with no name preferred.
    """
    if names is None:
        return query, set()
    words = symbol_words(query, names, plain_words=event.get("tool_name") != "Bash")  # shell words are subcommands
    if not words:
        return None
    return " ".join(words), {w.rsplit(".", 1)[-1].lower() for w in words}


def _top_hits(bm25_path: Path, query: str, wanted: set[str]) -> list[tuple[str, float]]:
    """The BM25 hits scoring at least ``_MIN_SCORE``, definitions of a wanted name first, at most ``_MAX_RESULTS``."""
    from search.bm25 import BM25Index

    results = BM25Index.load(bm25_path).search(query, top_k=10)
    hits = [(doc_id, score) for doc_id, score in results if score >= _MIN_SCORE]
    hits.sort(key=lambda hit: not _defines_one_of(hit[0], wanted))
    return hits[:_MAX_RESULTS]


def _defines_one_of(doc_id: str, wanted: set[str]) -> bool:
    """``doc_id`` is a symbol id (``path:Class.method:Kind``) whose name's last part is in ``wanted``."""
    parts = doc_id.rsplit(":", 2)
    return len(parts) == 3 and parts[1].rsplit(".", 1)[-1].lower() in wanted


def _staleness_banner(project_dir: str, db_path: Path) -> str:
    """A warning that the graph is behind HEAD, shown once per project (a marker file remembers it); else ``""``.
    Where a link would lead the marker away none is made, and the warning comes each time."""
    is_stale, commits_behind = check_staleness(project_dir, db_path)
    if not is_stale:
        return ""
    warned_marker = Path(project_dir) / ".code-intel" / ".staleness_warned"
    if warned_marker.exists():
        return ""
    with contextlib.suppress(LinkedState):
        refuse_links(warned_marker.parent)
        warned_marker.touch()
    advice = "" if commits_behind <= 20 else " Consider running `code-intel build` to refresh."
    return f"Warning: Graph is {commits_behind} commits behind HEAD.{advice}\n\n"


def _graph_context(db_path: Path, symbol_ids: list[str]) -> str:
    """The symbols' graph context as markdown, read from the database at ``db_path``; ``""`` when none is found."""
    from code_intel.db import KuzuAdapter

    adapter = KuzuAdapter(db_path)
    adapter.init_db(read_only=True)
    return format_augmented_context(enrich_symbols(adapter, symbol_ids))
