"""Advanced graph tools: questions the core tools do not answer in one call.

Each tool is a core function (plain data in, plain data out), a formatter with a token budget, an MCP tool and a
CLI command. They are opt-in on the MCP server (see ``code_intel.advanced.mcp``) so the default tool surface stays
small; the CLI commands are always available.

- ``trace``: the call paths from one symbol to another, shortest first.
- ``span``: which code emits a trace span name, with its callers and the tests that reach it.
- ``why``: why a symbol is the way it is: the commits, PRs, issues and stated reasons behind its current lines.
- ``tests_for``: which tests exercise a symbol, a file or a diff, ranked, with the command to run them.
- ``overview``: the shape of a folder, a file or a community: entry points, hubs, dependencies both ways.
- ``changes``: what changed in and around a symbol, a file or a folder since a date or a ref.
- ``plan``: a proposed fix order with definitions, callers, tests and file history.
"""

from __future__ import annotations

#: Every advanced tool, in the order the server registers them.
ADVANCED_TOOLS: tuple[str, ...] = ("trace", "span", "why", "tests_for", "overview", "changes", "plan")
