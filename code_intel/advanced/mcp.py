"""The advanced tools on the MCP server: opt-in, so the default tool surface stays small.

Every tool definition is sent to the model on every request, so these are served only when asked for, by name or
as the group ``advanced``, in either place:

    CODE_INTEL_TOOLS=core,trace             # environment (the same variable the core surface reads)
    CODE_INTEL_TOOLS=core,advanced          # every advanced tool

    # .code-intel.toml at the repository root
    [mcp]
    tools = ["trace"]                       # or ["advanced"]

``all`` in ``CODE_INTEL_TOOLS`` turns them on too. Names this module does not own are ignored here (the core
surface handles them).
"""

from __future__ import annotations

import logging
import os
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.advanced import ADVANCED_TOOLS
from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET

if TYPE_CHECKING:
    from code_intel.db import GraphStore

logger = logging.getLogger(__name__)

ENV_VAR = "CODE_INTEL_TOOLS"
GROUP = "advanced"
_CONFIG = ".code-intel.toml"


def _names(raw: Iterable[str]) -> set[str]:
    return {n.strip() for n in raw if n and n.strip()}


def config_tools(repo_path: str | Path | None) -> set[str]:
    """Tool names from ``[mcp] tools`` in the repository's ``.code-intel.toml`` (empty when absent or unreadable)."""
    if not repo_path:
        return set()
    path = Path(repo_path) / _CONFIG
    if not path.is_file():
        return set()
    try:
        with path.open("rb") as fh:
            tools = (tomllib.load(fh).get("mcp") or {}).get("tools") or []
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("%s: cannot read [mcp] tools (%s)", path, exc)
        return set()
    if isinstance(tools, str):
        tools = [tools]
    return _names(str(t) for t in tools) if isinstance(tools, list) else set()


def enabled_advanced_tools(repo_path: str | Path | None = None, env: Mapping[str, str] | None = None) -> list[str]:
    """The advanced tools to serve, in registration order."""
    raw = (env if env is not None else os.environ).get(ENV_VAR, "")
    asked = _names(raw.split(",")) | config_tools(repo_path)
    if GROUP in asked or "all" in asked:
        return list(ADVANCED_TOOLS)
    return [t for t in ADVANCED_TOOLS if t in asked]


def register_advanced_tools(
    mcp: object,
    adapter: GraphStore,
    repo_path: str | None = None,
    staleness_header: str = "",
    enabled: Iterable[str] | None = None,
    db_path: str | Path | None = None,
) -> list[str]:
    """Register the enabled advanced tools on ``mcp``; returns their names. Nothing is loaded until a tool runs."""
    names = list(enabled) if enabled is not None else enabled_advanced_tools(repo_path)
    registered: list[str] = []
    roots_cache: dict[str, dict[str, Path]] = {}

    def _roots() -> dict[str, Path]:
        # Source roots recorded at build time (graph path prefix -> directory), read once per server.
        if "roots" not in roots_cache:
            from code_intel.freshness.revisions import graph_dir
            from search.build import load_source_roots

            index_dir = graph_dir(db_path) if db_path else (Path(repo_path) / ".code-intel" if repo_path else None)
            roots_cache["roots"] = load_source_roots(index_dir, repo_path) if index_dir else {}
        return roots_cache["roots"]

    if "trace" in names:
        from code_intel.advanced.trace import (
            DEFAULT_MAX_HOPS,
            DEFAULT_MAX_PATHS,
            format_trace,
        )
        from code_intel.advanced.trace import trace as run_trace

        async def trace(
            source: str,
            target: str,
            max_hops: int = DEFAULT_MAX_HOPS,
            max_paths: int = DEFAULT_MAX_PATHS,
            edges: list[str] | None = None,
            token_budget: int = DEFAULT_TOKEN_BUDGET,
        ) -> str:
            """How does A reach B? The call paths from one symbol to another, shortest first.

            Each hop gives the symbol, its file:line, and the line of the call that leads to it. With no path, says
            whether B reaches A instead.

            Args:
                source: Where the path starts: a name ("checkout"), "Class.method", "path/file.py:name", a file
                    path or a node id.
                target: Where it ends, in the same forms.
                max_hops: Longest path searched (default 6).
                max_paths: Most paths listed (default 5); paths up to 2 hops longer than the shortest are included.
                edges: Edge types to follow (default ["CALLS"]); add "IMPORTS", "EXTENDS", "USES_TYPE", ... to see
                    how A depends on B.
                token_budget: Answer size cap in tokens (default 1500); whole paths are cut, never half.

            Related: impact (everything that depends on B) | context (one symbol's callers and callees)
            """
            result = run_trace(adapter, source, target, max_hops=max_hops, max_paths=max_paths, edge_types=edges)
            return staleness_header + format_trace(result, token_budget=token_budget)

        mcp.add_tool(trace, name="trace")  # type: ignore[attr-defined]
        registered.append("trace")

    if "span" in names:
        from code_intel.advanced.spans import find_span, format_span

        async def span(name: str = "", max_sites: int = 5, token_budget: int = DEFAULT_TOKEN_BUDGET) -> str:
            """Which code emits this trace span? Maps a span name from a failing e2e trace or a slow production trace
            to the function that creates it, with its callers and the tests that reach it.

            Reads OpenTelemetry (start_as_current_span, startActiveSpan, tracer.Start), Effect (Effect.fn("x"),
            withSpan), tracer.trace / tracer.wrap and logfire spans, decorators included. f-strings and template
            literals match as patterns.

            Args:
                name: The span name as the trace shows it ("checkout.place_order"); a glob ("orders.*"); or empty to
                    list every span name in the repo.
                max_sites: Most sites listed (default 5).
                token_budget: Answer size cap in tokens (default 1500).

            Related: impact (full blast radius of the symbol) | trace (how an entry point reaches it)
            """
            result = find_span(adapter, name, _roots(), max_sites=max_sites)
            return staleness_header + format_span(result, token_budget=token_budget)

        mcp.add_tool(span, name="span")  # type: ignore[attr-defined]
        registered.append("span")

    if "why" in names:
        from code_intel.advanced.why import DEFAULT_MAX_COMMITS, format_why
        from code_intel.advanced.why import why as run_why

        async def why(
            symbol: str,
            max_commits: int = DEFAULT_MAX_COMMITS,
            history: bool = True,
            token_budget: int = DEFAULT_TOKEN_BUDGET,
        ) -> str:
            """Why is this code the way it is? The history behind a symbol's current lines, every line cited.

            Gives the commit that introduced it, the commits that changed it with their PR and issue numbers and the
            reasons their messages state, the why-comments in the code (NOTE / HACK / TODO / "because ..."), and the
            docs that mention it. Uses git log -L and blame. In a partial clone, git may fetch missing file contents.

            Args:
                symbol: A name ("checkout"), "Class.method", "path/file.py:name", a file path or a node id.
                max_commits: Most commits listed (default 8); mechanical ones (formatters, typing passes) are folded.
                history: False skips the full history walk and answers from blame alone (faster on huge histories).
                token_budget: Answer size cap in tokens (default 1500).

            Related: context (what it does, who calls it) | impact (what breaks if it changes)
            """
            result = run_why(adapter, symbol, _roots(), max_commits=max_commits, history=history)
            return staleness_header + format_why(result, token_budget=token_budget, max_commits=max_commits)

        mcp.add_tool(why, name="why")  # type: ignore[attr-defined]
        registered.append("why")

    if "tests_for" in names:
        from code_intel.advanced.tests_for import format_tests_for
        from code_intel.advanced.tests_for import tests_for as run_tests_for

        async def tests_for(
            target: str = "",
            diff: str | None = None,
            max_tests: int = 25,
            token_budget: int = DEFAULT_TOKEN_BUDGET,
        ) -> str:
            """Which tests exercise this code? Ranked tests for a symbol, a file or a diff, with the command to run them.

            Ranked by hop distance from the code: tests that reach it in the graph first (pytest fixtures included),
            then tests that hold an object of a class whose method reaches it (marked "may"), then tests named after
            it. Python, Go, Rust and JS/TS; the pytest / go test / cargo test / npm script command comes for the closest
            25 and for all of them.

            Args:
                target: A symbol ("parse_args", "Cart.total", "path/file.py:name"), a file path or a node id.
                diff: Instead (or as well): the code a diff touches, read as `review` reads a range -- "HEAD" for
                    uncommitted changes, "main" (main against the working tree), "A..B", or "main...HEAD" (a PR).
                max_tests: Most tests listed (default 25); the commands cover all of them.
                token_budget: Answer size cap in tokens (default 1500).

            Related: impact (everything that depends on it) | trace (how a test reaches it) | why (its history)
            """
            result = run_tests_for(adapter, target or None, diff=diff, repo=repo_path, roots=_roots())
            return staleness_header + format_tests_for(result, token_budget=token_budget, max_tests=max_tests)

        mcp.add_tool(tests_for, name="tests_for")  # type: ignore[attr-defined]
        registered.append("tests_for")

    if "overview" in names:
        from code_intel.advanced.overview import DEFAULT_LIMIT, format_overview
        from code_intel.advanced.overview import overview as run_overview

        async def overview(target: str = "", limit: int = DEFAULT_LIMIT, token_budget: int = DEFAULT_TOKEN_BUDGET) -> str:
            """What is this part of the codebase? The shape of a folder, a file or a community, from the graph.

            Gives its size, its entry points (what code outside it uses; what nothing calls), its most-called
            symbols and hubs, the folders it depends on and that depend on it (tests counted apart), the packages it
            imports, its layout and its communities. Every line is counted from the graph: no model, no network.

            Args:
                target: A folder ("src/shop"), a file ("shop/cart.py", or the end of its path), a community id or
                    name (see repo://communities), or "" for the whole repository.
                limit: Most items per section (default 6).
                token_budget: Answer size cap in tokens (default 1500); whole sections are cut, the last first.

            Related: context (one symbol in depth) | trace (how one symbol reaches another) | tests_for (its tests)
            """
            result = run_overview(adapter, target, limit=limit)
            return staleness_header + format_overview(result, token_budget=token_budget)

        mcp.add_tool(overview, name="overview")  # type: ignore[attr-defined]
        registered.append("overview")

    if "changes" in names:
        from code_intel.advanced.changes import DEFAULT_MAX_COMMITS, DEFAULT_SINCE, format_changes
        from code_intel.advanced.changes import changes as run_changes

        async def changes(
            target: str = "",
            since: str = DEFAULT_SINCE,
            max_commits: int = DEFAULT_MAX_COMMITS,
            token_budget: int = DEFAULT_TOKEN_BUDGET,
        ) -> str:
            """What changed in and around this code lately? The commits and changed symbols since a date or a ref.

            For a symbol, the commits that changed its current lines and the callers and callees that changed too
            (a regression next door is the usual suspect); for a file or folder, its commits and the symbols they
            changed, ranked by lines. PR and issue numbers come from the commit messages. In a partial clone,
            git may fetch missing file contents.

            Args:
                target: A symbol ("checkout", "Cart.total", "path/file.py:name"), a file, a folder, or "" for the
                    whole repository.
                since: Where the window starts: a ref ("v2.1.0", "main~20", a sha) or a date ("30 days ago",
                    "2026-11-01"; the last commit before it). Default "30 days ago".
                max_commits: Most commits listed (default 8); mechanical ones (formatters, typing passes) are folded.
                token_budget: Answer size cap in tokens (default 1500).

            Related: why (a symbol's whole history) | tests_for (the tests to run for a diff) | impact (what depends on it)
            """
            if not repo_path:
                return staleness_header + "changes: needs the repository root (the server's --repo)"
            result = run_changes(adapter, target, since, repo=repo_path, max_commits=max_commits)
            return staleness_header + format_changes(result, token_budget=token_budget, max_commits=max_commits)

        mcp.add_tool(changes, name="changes")  # type: ignore[attr-defined]
        registered.append("changes")

    if "plan" in names:
        from code_intel.contextpack.plan import format_plan, make_plan
        from code_intel.freshness.revisions import graph_dir
        from code_intel.mcp.envelope import Status, tool_error

        repo = Path(repo_path or ".")
        index = graph_dir(db_path or repo / ".code-intel" / "graph.db")

        async def plan(issue: str, limit: int = 5):
            """How could I fix this issue? Candidate functions, caller impact, tests and local fixes. Limit 1 to 10."""
            try:
                answer = make_plan(adapter, index, repo, issue, limit)
            except FileNotFoundError as exc:
                return tool_error(Status.NO_INDEX, str(exc))
            except (OSError, ValueError) as exc:
                return tool_error(Status.BAD_INPUT, str(exc))
            if not answer.targets:
                return tool_error(Status.NOT_FOUND, format_plan(answer))
            return staleness_header + format_plan(answer)

        mcp.add_tool(plan, name="plan")  # type: ignore[attr-defined]
        registered.append("plan")

    if registered:
        logger.info("Advanced tools served: %s", ", ".join(registered))
    return registered
