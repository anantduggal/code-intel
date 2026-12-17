"""Context assembler for feature documentation synthesis.

Gathers structural data (changed files, blast radius, processes), intent data
(commits, PR descriptions, review comments), and code data (entry point source,
core function source, helper metadata) from multiple sources into a single
AssembledContext ready for LLM consumption.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.intent.pr_enricher import _fetch_pr_details
from code_intel.intent.store import IntentStore
from code_intel.mcp.tools.detect_changes import _get_changed_files, _map_files_to_nodes

logger = logging.getLogger(__name__)

# Decorator patterns that identify entry points (routers, workflows, activities).
_ENTRY_POINT_DECORATORS = (
    "router",
    "workflow",
    "activity",
    "app.get",
    "app.post",
    "app.put",
    "app.patch",
    "app.delete",
    "app.route",
    "serve.deployment",
    "serve.ingress",
)

# Maximum symbols to query blast radius for (avoid excessive graph queries).
_MAX_BLAST_RADIUS_SYMBOLS = 20

# Maximum BFS depth for blast radius analysis.
_BLAST_RADIUS_DEPTH = 2

# Maximum lines for a "key function" (not helper).
_KEY_FUNCTION_MAX_LINES = 50

# State file path relative to repo root.
_STATE_FILE = ".code-intel/.synthesis_state.json"


@dataclass
class AssembledContext:
    """All context gathered for a single synthesis scope."""

    scope_description: str
    changed_files: list[str]
    changed_symbols: list[dict[str, Any]]

    # Structural context
    blast_radius: list[dict[str, Any]]
    processes: list[str]
    communities: list[str]

    # Intent context
    commit_messages: list[dict[str, str]]
    pr_description: str
    pr_comments: list[str]
    intent_results: list[dict[str, Any]]

    # Code context
    entry_points: list[dict[str, Any]]
    key_functions: list[dict[str, Any]]
    helper_metadata: list[dict[str, Any]]


def assemble_context(
    adapter: KuzuAdapter,
    intent_store: IntentStore | None,
    repo_path: Path,
    scope: str,
) -> AssembledContext:
    """Gather all context for synthesis from structural, intent, and code sources.

    Args:
        adapter: KuzuAdapter for Cypher graph queries.
        intent_store: Optional IntentStore for semantic intent search.
        repo_path: Path to the git repository root.
        scope: Scope string -- PR number (digits), commit range (contains ".."),
               "recent" for changes since the last synthesis run, or any other git ref.

    Returns:
        AssembledContext with all gathered data.
    """
    resolved = _resolve_scope(repo_path, scope, adapter)
    symbol_ids = [s["id"] for s in resolved.symbols]

    # -- Structural context --
    blast_radius = _gather_blast_radius(adapter, symbol_ids[:_MAX_BLAST_RADIUS_SYMBOLS])
    processes = _query_processes(adapter, symbol_ids)
    communities = _query_communities(adapter, symbol_ids)

    # -- Intent context --
    intent_results: list[dict[str, Any]] = []
    if intent_store is not None and resolved.commits:
        query_text = " ".join(c.get("subject", "") for c in resolved.commits)[:500]
        try:
            intent_results = intent_store.search(query_text, top_k=20, top_n=10)
        except Exception:
            logger.warning("IntentStore search failed; continuing without intent results")

    # -- Code context --
    entry_points, key_functions, helpers = _classify_and_fetch_code(adapter, resolved.symbols)

    return AssembledContext(
        scope_description=resolved.label,
        changed_files=resolved.files,
        changed_symbols=resolved.symbols,
        blast_radius=blast_radius,
        processes=processes,
        communities=communities,
        commit_messages=resolved.commits,
        pr_description=resolved.pr_description,
        pr_comments=resolved.pr_comments,
        intent_results=intent_results,
        entry_points=entry_points,
        key_functions=key_functions,
        helper_metadata=helpers,
    )


# ---------------------------------------------------------------------------
# Scope resolution helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ResolvedScope:
    """What a scope resolves to: the files and symbols it changes, and the intent text behind them.

    ``label`` names the scope in the docs ("PR #12", "commits a..b"); ``pr_description`` is a PR's body.
    """

    label: str
    files: list[str] = field(default_factory=list)
    symbols: list[dict[str, Any]] = field(default_factory=list)
    commits: list[dict[str, str]] = field(default_factory=list)
    pr_description: str = ""
    pr_comments: list[str] = field(default_factory=list)


def _resolve_scope(repo_path: Path, scope: str, adapter: KuzuAdapter) -> _ResolvedScope:
    """Resolve a scope string: a PR number (digits), a commit range (contains ".."), "recent", or any other git ref."""
    if scope.isdigit():
        return _resolve_pr_scope(repo_path, int(scope), adapter)
    if ".." in scope:
        return _resolve_range_scope(repo_path, scope, adapter, f"commits {scope}")
    if scope == "recent":
        return _resolve_recent_scope(repo_path, adapter)
    return _resolve_range_scope(repo_path, scope, adapter, f"ref {scope}")


def _resolve_pr_scope(repo_path: Path, pr_number: int, adapter: KuzuAdapter) -> _ResolvedScope:
    """Resolve a PR: its files and their symbols, its body, its comments and reviews, and its commits.

    A PR ``gh`` can't show resolves to its label alone.
    """
    label = f"PR #{pr_number}"
    pr_data = _fetch_pr_details(repo_path, pr_number)
    if pr_data is None:
        return _ResolvedScope(label)
    file_paths = _pr_file_paths(pr_data.get("files", []))
    pr_desc = str(pr_data.get("body", "") or "")
    pr_comments = _bodies_with_text(pr_data.get("comments", [])) + _bodies_with_text(pr_data.get("reviews", []))
    commits = _git_log_commits(repo_path, f"--grep=#{pr_number}", max_commits=20) or _title_as_commit(pr_data, pr_desc)
    return _ResolvedScope(
        label,
        files=file_paths,
        symbols=_python_symbols(adapter, file_paths),
        commits=commits,
        pr_description=pr_desc,
        pr_comments=pr_comments,
    )


def _pr_file_paths(files: object) -> list[str]:
    """The paths in ``gh pr view --json files`` output: each entry's ``path``, else its ``filename``."""
    if not isinstance(files, list):
        return []
    paths = (entry.get("path", "") or entry.get("filename", "") for entry in files if isinstance(entry, dict))
    return [str(path) for path in paths if path]


def _bodies_with_text(items: object) -> list[str]:
    """The bodies of ``gh pr view`` comments or reviews that hold more than whitespace."""
    if not isinstance(items, list):
        return []
    bodies = (str(item.get("body", "")) for item in items if isinstance(item, dict))
    return [body for body in bodies if body.strip()]


def _title_as_commit(pr_data: dict[str, object], pr_desc: str) -> list[dict[str, str]]:
    """A stand-in commit made of the PR's title and body, for a PR whose number no commit message mentions.

    One commit, or none when the PR has no title.
    """
    title = str(pr_data.get("title", ""))
    return [{"sha": "", "subject": title, "body": pr_desc[:500]}] if title else []


def _python_symbols(adapter: KuzuAdapter, files: list[str]) -> list[dict[str, Any]]:
    """The graph's symbols in the Python files among ``files``."""
    py_files = [f for f in files if f.endswith(".py")]
    return _map_files_to_nodes(adapter, py_files) if py_files else []


def _resolve_range_scope(repo_path: Path, ref: str, adapter: KuzuAdapter, label: str) -> _ResolvedScope:
    """Resolve a commit range (or a ref) to the files it changes, their symbols, and its commits."""
    changed_files = _get_changed_files(str(repo_path), ref)
    symbols = _python_symbols(adapter, changed_files)
    commits = _git_log_commits(repo_path, ref, max_commits=100)
    return _ResolvedScope(label, files=changed_files, symbols=symbols, commits=commits)


def _resolve_recent_scope(repo_path: Path, adapter: KuzuAdapter) -> _ResolvedScope:
    """Resolve 'recent' scope: the commits after the last run the state file records, else the last 7 days'."""
    last_run = _read_state_file(repo_path)
    ref_arg = "--since=7.days.ago" if last_run is None else f"--after={last_run}"
    try:
        result = subprocess.run(
            ["git", "log", ref_arg, "--format=%H"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        shas = [s for s in result.stdout.strip().splitlines() if s]
    except (subprocess.SubprocessError, OSError):
        shas = []

    if not shas:
        return _ResolvedScope("recent changes")
    # git log lists newest first: the range runs from just before the oldest commit to the newest.
    return _resolve_range_scope(repo_path, f"{shas[-1]}^..{shas[0]}", adapter, "recent changes")


def _read_state_file(repo_path: Path) -> str | None:
    """Read last-run timestamp from state file.

    Returns:
        ISO timestamp string, or None if no state file exists.
    """
    state_path = repo_path / _STATE_FILE
    if not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text())
        return data.get("last_run")
    except (json.JSONDecodeError, OSError):
        return None


def _write_state_file(repo_path: Path, timestamp: str) -> None:
    """Write last-run timestamp to state file."""
    state_path = repo_path / _STATE_FILE
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"last_run": timestamp}))


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def _git_log_commits(
    repo_path: Path,
    ref: str,
    max_commits: int = 100,
) -> list[dict[str, str]]:
    """Parse git log for commit messages.

    Args:
        repo_path: Path to git repository.
        ref: Git ref, range, or log filter argument.
        max_commits: Maximum commits to retrieve.

    Returns:
        List of dicts with sha, subject, body.
    """
    cmd = [
        "git",
        "log",
        "--format=%H|||%s|||%b",
        f"-n{max_commits}",
    ]

    # The only option allowed through is the PR lookup's own --grep=; anything else option-like is refused, because
    # git log, like git diff, takes --output=<file>
    if ref.startswith("-") and not ref.startswith("--grep="):
        return []
    cmd.append(ref)

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return []

    if result.returncode != 0:
        return []

    commits: list[dict[str, str]] = []
    for line in result.stdout.strip().splitlines():
        parts = line.split("|||", 2)
        if len(parts) >= 2:
            commits.append(
                {
                    "sha": parts[0].strip(),
                    "subject": parts[1].strip(),
                    "body": parts[2].strip() if len(parts) > 2 else "",
                }
            )

    return commits


# ---------------------------------------------------------------------------
# Structural context helpers
# ---------------------------------------------------------------------------


def _gather_blast_radius(
    adapter: KuzuAdapter,
    symbol_ids: list[str],
) -> list[dict[str, Any]]:
    """Gather blast radius for changed symbols via BFS over reverse CALLS edges.

    Simplified version of the impact.py BFS -- returns raw dicts instead of
    formatted markdown. Limits to depth 2 for performance.
    """
    all_affected: list[dict[str, Any]] = []
    global_visited: set[str] = set(symbol_ids)

    for root_id in symbol_ids:
        visited: set[str] = {root_id}
        current_level: set[str] = {root_id}

        for depth in range(1, _BLAST_RADIUS_DEPTH + 1):
            next_level: set[str] = set()
            for target_id in current_level:
                callers = _query_callers_raw(adapter, target_id)
                for caller in callers:
                    caller_id = caller["id"]
                    if caller_id in visited or caller_id in global_visited:
                        continue
                    visited.add(caller_id)
                    global_visited.add(caller_id)
                    all_affected.append(
                        {
                            **caller,
                            "depth": depth,
                            "root_symbol": root_id,
                        }
                    )
                    next_level.add(caller_id)

            current_level = next_level
            if not current_level:
                break

    return all_affected


def _query_callers_raw(adapter: KuzuAdapter, target_id: str) -> list[dict[str, Any]]:
    """Query direct callers (reverse CALLS edges) of a symbol -- raw dicts."""
    rows = adapter.query(
        "MATCH (caller:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
        "WHERE target.id = $target_id AND r.type = 'CALLS' "
        "RETURN caller.id, caller.name, caller.kind, caller.file_path, caller.start_line, r.confidence",
        {"target_id": target_id},
    )
    return [
        {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "start_line": r[4],
            "confidence": r[5],
        }
        for r in rows
    ]


def _query_processes(adapter: KuzuAdapter, symbol_ids: list[str]) -> list[str]:
    """Query process names associated with the given symbols."""
    if not symbol_ids:
        return []
    try:
        rows = adapter.query(
            "MATCH (n:CodeNode)-[r:CodeRelation]->(p:CodeNode) WHERE n.id IN $ids AND r.type = 'STEP_IN_PROCESS' RETURN DISTINCT p.name",
            {"ids": symbol_ids},
        )
        return [r[0] for r in rows]
    except Exception:
        logger.warning("Process query failed; continuing without process data")
        return []


def _query_communities(adapter: KuzuAdapter, symbol_ids: list[str]) -> list[str]:
    """Query community names associated with the given symbols."""
    if not symbol_ids:
        return []
    try:
        rows = adapter.query(
            "MATCH (n:CodeNode)-[r:CodeRelation]->(c:CodeNode) WHERE n.id IN $ids AND r.type = 'MEMBER_OF' RETURN DISTINCT c.name",
            {"ids": symbol_ids},
        )
        return [r[0] for r in rows]
    except Exception:
        logger.warning("Community query failed; continuing without community data")
        return []


# ---------------------------------------------------------------------------
# Code context helpers
# ---------------------------------------------------------------------------


def _classify_and_fetch_code(
    adapter: KuzuAdapter,
    symbols: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify symbols and fetch code context.

    Classifies symbols into entry points, key functions, and helpers based on
    decorators and line count. Fetches full source for entry points and key
    functions, metadata only for helpers.

    Returns:
        (entry_points, key_functions, helpers)
    """
    if not symbols:
        return [], [], []

    symbol_ids = [s["id"] for s in symbols]

    # Fetch full details including source, decorators, etc.
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.id IN $ids "
        "RETURN n.id, n.name, n.kind, n.file_path, n.source, n.parameters, "
        "n.docstring, n.decorators, n.start_line, n.end_line "
        "ORDER BY n.file_path, n.start_line",
        {"ids": symbol_ids},
    )

    entry_points: list[dict[str, Any]] = []
    key_functions: list[dict[str, Any]] = []
    helpers: list[dict[str, Any]] = []

    for r in rows:
        symbol = {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "source": r[4],
            "parameters": r[5],
            "docstring": r[6],
            "decorators": r[7],
            "start_line": r[8],
            "end_line": r[9],
        }

        # Parse decorators to check for entry point patterns
        decorators_str = symbol["decorators"] or ""
        is_entry_point = _is_entry_point(decorators_str)

        start_line = symbol["start_line"] or 0
        end_line = symbol["end_line"] or 0
        line_count = end_line - start_line if end_line > start_line else 0

        if is_entry_point:
            entry_points.append(symbol)
        elif line_count <= _KEY_FUNCTION_MAX_LINES:
            key_functions.append(symbol)
        else:
            # Helper -- metadata only, no source body
            helpers.append(
                {
                    "id": symbol["id"],
                    "name": symbol["name"],
                    "kind": symbol["kind"],
                    "file_path": symbol["file_path"],
                    "parameters": symbol["parameters"],
                    "docstring": symbol["docstring"],
                }
            )

    return entry_points, key_functions, helpers


def _is_entry_point(decorators_str: str) -> bool:
    """Check if a symbol's decorators indicate it is an entry point."""
    lower = decorators_str.lower()
    return any(pattern in lower for pattern in _ENTRY_POINT_DECORATORS)


# ---------------------------------------------------------------------------
# Context splitting for oversized scopes
# ---------------------------------------------------------------------------

# Directory groups with fewer symbols than this are merged into a misc bucket.
_MISC_MIN_SYMBOLS = 5
_MISC = "(misc)"


def _dir_prefix(file_path: str, depth: int = 2) -> str:
    """Extract the first ``depth`` directory components from a file path.

    Returns ``(root)`` for files with no directory components.
    """
    parts = Path(file_path).parts
    dir_parts = parts[:-1] if len(parts) > 1 else []
    return "/".join(dir_parts[:depth]) or "(root)"


_MAX_CHUNK_SYMBOLS = 500


def split_context_by_directory(ctx: AssembledContext, depth: int = 2) -> list[AssembledContext]:
    """Split an oversized context into directory-based chunks.

    Groups changed symbols by directory prefix at the given depth. Small groups
    (fewer than ``_MISC_MIN_SYMBOLS``) are merged into a ``(misc)`` bucket.
    Oversized chunks (> ``_MAX_CHUNK_SYMBOLS``) are recursively split at a
    deeper directory level.

    Graph-level aggregates (blast_radius, processes, communities) and intent
    data are shared across all chunks so each chunk understands cross-directory
    impacts.

    Args:
        ctx: The oversized AssembledContext to split.
        depth: Directory depth for grouping (default 2, increases on recursion).

    Returns:
        List of AssembledContext chunks, one per directory group.
    """
    groups = _symbol_groups(ctx.changed_symbols, depth)
    files = _file_groups(ctx.changed_files, groups, depth)
    chunks: list[AssembledContext] = []
    for prefix in sorted(groups):
        symbols = groups[prefix]
        chunk = _directory_chunk(ctx, prefix, symbols, files.get(prefix, []))
        if len(symbols) > _MAX_CHUNK_SYMBOLS and depth < 5:
            logger.info("Chunk [%s] has %d symbols, splitting deeper (depth %d)", prefix, len(symbols), depth + 1)
            chunks.extend(split_context_by_directory(chunk, depth=depth + 1))
        else:
            chunks.append(chunk)
    return chunks


def _symbol_groups(symbols: list[dict[str, Any]], depth: int) -> dict[str, list[dict[str, Any]]]:
    """Group symbols by their file's directory prefix; groups under ``_MISC_MIN_SYMBOLS`` pool into ``_MISC``."""
    by_prefix: dict[str, list[dict[str, Any]]] = {}
    for sym in symbols:
        by_prefix.setdefault(_dir_prefix(sym.get("file_path", ""), depth=depth), []).append(sym)
    groups: dict[str, list[dict[str, Any]]] = {}
    misc: list[dict[str, Any]] = []
    for prefix, syms in by_prefix.items():
        if len(syms) < _MISC_MIN_SYMBOLS:
            misc.extend(syms)
        else:
            groups[prefix] = syms
    if misc:
        groups[_MISC] = misc
    return groups


def _file_groups(files: list[str], groups: dict[str, list[dict[str, Any]]], depth: int) -> dict[str, list[str]]:
    """Each changed file under its directory's group, or under ``_MISC`` when that directory has no group.

    A file filed under ``_MISC`` when no symbol was pooled there lands in no chunk.
    """
    by_group: dict[str, list[str]] = {}
    for path in files:
        prefix = _dir_prefix(path, depth=depth)
        by_group.setdefault(prefix if prefix in groups else _MISC, []).append(path)
    return by_group


def _directory_chunk(ctx: AssembledContext, prefix: str, symbols: list[dict[str, Any]], files: list[str]) -> AssembledContext:
    """One directory's chunk: its own files, symbols and their code.

    The graph aggregates and the intent data stay whole in every chunk, so each chunk still sees impact that crosses
    directories.
    """
    ids = {s["id"] for s in symbols}
    return AssembledContext(
        scope_description=f"{ctx.scope_description} [{prefix}]",
        changed_files=files,
        changed_symbols=symbols,
        blast_radius=ctx.blast_radius,
        processes=ctx.processes,
        communities=ctx.communities,
        commit_messages=ctx.commit_messages,
        pr_description=ctx.pr_description,
        pr_comments=ctx.pr_comments,
        intent_results=ctx.intent_results,
        entry_points=[e for e in ctx.entry_points if e.get("id") in ids],
        key_functions=[k for k in ctx.key_functions if k.get("id") in ids],
        helper_metadata=[h for h in ctx.helper_metadata if h.get("id") in ids],
    )
