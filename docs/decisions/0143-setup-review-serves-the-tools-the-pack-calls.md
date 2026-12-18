# 0143. `setup --review` serves every tool the review pack calls

**Status:** Proposed (`code_intel/agent/setup.py`, `code_intel/agent/setup_cli.py`, `code_intel/review/install.py`).

## Context

`code-intel setup --review` installs the review skills and reviewer agents, and `code-intel setup` registers the MCP
server they call. The registration had an empty environment, so the server served its default core set: `search`,
`callers`, `impact`, `context` and `cypher`. The pack calls eleven of the server's tools. Six of them are outside the
core set: `why`, `coupling`, `tests_for`, `detect_changes`, `diff_impact` and `query`. An agent skips a tool that is
not there without saying so, so a user who ran `setup --review` got a review loop without the history, co-change and
diff-impact queries it is written around. Exporting `CODE_INTEL_TOOLS` before running setup did not help: the agent,
not setup, starts the server.

The review's agent runs in our evaluation serve every tool (`CODE_INTEL_TOOLS=all`). The review users got was not
the review that was measured.

## Decision

`code-intel setup` takes `--tools`. Its value is written into every registration it makes (Claude Code, Codex and
Cursor) as `CODE_INTEL_TOOLS`, and the rules block names the tools that value serves. `--review` sets `--tools all`
unless `--tools` is given. Without either, the registration is as before: an empty environment, the server's default.

## Alternatives

- **Serve only the tools the pack calls** (`core,advanced,coupling,detect_changes,diff_impact`). Fewer tool
  descriptions in the model's context, but that set has not been measured. It is a candidate for a paired measurement
  against `all`, after which the default can change.
- **Leave the registration empty and document the variable.** Whether a variable in the user's shell reaches the
  server depends on the agent, and nothing tells the user that the review lost tools.
- **Cut the pack down to the core tools.** The review loop decides its hypotheses with `why`, `coupling` and
  `tests_for`. Without them it guesses where the graph could answer.

## Evidence

Static, from this commit's tree. The tool names in the pack's files (backticked server tool names, and
`mcp__codeintel__<tool>`) are compared with `code_intel.mcp.surface.enabled_tools`, as
`test_setup_review_serves_every_tool_the_pack_calls` does. Core serves 5 tools and misses 6 of the pack's 11. `all`
serves 27 and misses none. No review quality number is claimed here. The change makes the shipped setup match the one
the review was measured with.

## Consequences

- A `setup --review` registration lists 27 tools instead of 5, so the model reads more tool descriptions.
- A later plain `code-intel setup` registers the default again, so a user who updates without `--review` or `--tools`
  loses the extra tools. The changed registration is printed as updated.
- The Codex registration can now carry an environment (`env = { CODE_INTEL_TOOLS = "..." }`).
