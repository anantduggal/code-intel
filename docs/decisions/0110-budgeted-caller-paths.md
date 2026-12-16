# 0110. Keep a verifiable path to each caller within a context budget

**Status:** Proposed

## Context

An agent investigating a change often knows the function at risk and needs to find
its callers. A list gives the agent names to trust or rediscover. A call line gives
it something specific to check. On a large graph the full impact report also
spends context on tests, other dependencies and callees.

## Decision

Expose `code-intel pack SYMBOL` as a read-only CLI command. Follow incoming
`CALLS` edges breadth first. Each non-test function or method gets one numbered
row with a definition line and a call to an earlier row. Among shortest paths
prefer higher incoming edge confidence, then known call sites and stable source
order. Resolve names with the existing advanced tools resolver. Reject ambiguous
and nearest-only matches.

Use the existing character budget. Reserve room for a warning, stop before
splitting a row and count omitted callers at the current depth. Always tell
the reader to verify source and search for gaps.

## Alternatives

- `impact` answers a wider question. It includes tests and other relationships,
  and its tier rows omit the line that connects two symbols.
- `trace` needs both endpoints. Here the agent only knows one.
- Names alone take less space but require another search to recover the path.
- Adding a default MCP tool would increase discovery cost for unrelated tasks.

## Evidence

The public Click 8.1.8 task `click-impact2-term-len` has 13 callers in the
compiler oracle. Both the map and the depth-two impact report contain all 13.
The map takes 1,227 characters including the newline. The default impact JSON
takes 5,970 and a list of qualified names with file paths takes 587. This is
one development example. It does not measure agent token usage or task speed.

From the code-intel source checkout with Click 8.1.8 in `click-src`, run

```sh
mkdir -p graphs/click
code-intel build --repo click-src --db graphs/click/graph.db
python -m eval.contextpack.benchmark --graphs graphs \
  --tasks eval/agent_ab/tasks/click-impact2-term-len.yaml
```

## Consequences

The command adds no index state or build step. It queries one incoming frontier
per hop. A wide frontier can be expensive even if the output is small. Ranking
keeps one witness per caller, so a second call site or another path can be absent.
Graph coverage remains a limit. The existing commit warning cannot detect every
working tree change. See the [usage guide](../contextpack.md).
