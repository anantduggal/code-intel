# 0005. Five MCP tools by default, the rest opt-in

**Status:** Accepted (`e236efa`, `c9f3949`). Since [0155](0155-the-graph-is-stored-in-sqlite.md) `cypher` is `sql`.

## Context

Every tool definition an MCP server registers is sent to the model on every request, whether or not it is used. In
an agent A/B run of headless coding agents on public repos, no code-intel tool was ever called. Yet the tool
definitions added about 10k input tokens per run (+28%). On the base server, they were 38% of the tokens the agent
read on its first turn. The tools cost tokens and were never used.

## Decision

- Serve five tools by default, each named for the question an agent asks:
  - `search`: where is X defined or handled?
  - `callers`: who calls X?
  - `impact`: what breaks if I change X?
  - `context`: tell me about X;
  - `cypher`: any other question about the graph.
- Every other tool is opt-in: `CODE_INTEL_TOOLS=core,dead_code,coupling`, or `all`.
- Descriptions open with the question and say only what is needed to call the tool.
- Schemas are compacted after registration: no titles, and an optional list is `X`, not `anyOf [X, null]`.
- Symbols are accepted by name (`Cart.add_item`), not only by id. A tie lists the candidates.
- `code-intel setup` registers the server and writes short rules on when to use which tool, because definitions
  alone did not get the tools used.

## Alternatives

- **Serve every tool:** the measured cost, with no measured use.
- **Rely on the client's tool search or deferred loading:** helps where a client supports it, but not every client
  does. A small default keeps the cost low everywhere.
- **One "ask" tool with a mode argument:** one definition, but the model then has to learn modes instead of
  picking a question it recognises, and every answer shape is overloaded.

## Evidence

- `e236efa`, measured on click by `eval/mcp/surface.py`: 12 tools, 16,772 bytes (about 4.2k tokens), down to 5
  tools and 4,319 bytes (about 1.1k tokens). The server instructions went from 1,183 to 258 bytes.
- `c9f3949`: schema compaction and shorter descriptions took the default surface from 3,566 to 1,670 bytes, 10.0x
  smaller than the base. With `CODE_INTEL_TOOLS=all`: 16,444 down to 11,743 bytes.
- `code_intel/tests/test_tool_registry.py` keeps the registry, the surface lists and the README in agreement. A
  budget test holds the default surface under 1,700 bytes.

## Consequences

- A tool that is not in the core five must justify its tokens, so new tools are opt-in by default.
- Using the tools is measured separately from what they cost (agent A/B runs with and without `setup`'s rules).
- The opt-in `query` keeps the earlier search signature, so existing clients keep working.
