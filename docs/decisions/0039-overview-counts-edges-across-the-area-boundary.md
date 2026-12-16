# 0039. overview counts the edges across an area's boundary, with no model

**Status:** Proposed (`code-intel overview`, `code_intel/advanced/overview.py`).

## Context

An agent or a developer new to part of a codebase first asks what it is: how big it is, where other code comes in,
which of its symbols do the work, what it leans on and what leans on it. The core tools answer for one symbol at a
time (`context`, `impact`). Getting an area's shape from them takes a call per symbol, and a folder has hundreds.

The graph already holds the answer. An area (a folder, a file, or a community the build found) is a set of nodes,
and the edges that cross its boundary say how it connects to the rest. What has to be decided is what to count,
how to keep the answer small, and whether a model should write it.

## Decision

- **Extractive, from the graph only.** Every line is a count over edges: no model, no network, no new dependency.
  An optional model-written summary can come later, behind the `synthesis` extra, from this answer.
- **One query each way.** The edges out of the area, then the edges into it, each filtered by the area as a
  condition on the node (a path prefix, a path, or a MEMBER_OF edge to the community). It is never a list of
  ids: on django, `s.id IN $ids` for the 12,808 symbols under `django/` takes 1.3 s a query, a path prefix
  36 ms.
- **What is counted:**
  - entry points: symbols used from outside, ranked by outside files, then uncalled symbols by fan-out;
  - most called: symbols by callers;
  - hubs: symbols by callers × callees;
  - depends on / used by: outside folders by edge count;
  - external: imported packages by importing files;
  - layout;
  - communities.

  The edges are the ones `trace` follows for "how A depends on B" (`TRACE_EDGE_TYPES`), so the two tools agree.
- **Tests are counted apart.** A test calling a symbol does not count toward "most called", and test code that
  uses the area is one `tests` entry under "Used by". Without that, every well-tested area lists the test folder
  first, and test helpers rank as the busiest code.
- **Whole sections within the token budget** (1,500 by default), cut from the end, with the cut ones named.
- **Opt-in** on the MCP server, like the other advanced tools, so the default surface does not grow.

## Alternatives

- **Model-written summaries.** These read well, but each answer costs a model call, can state what the graph does
  not show, and cannot be checked line by line. They are left for later, as an option layered on this answer.
- **PageRank or betweenness for hubs.** These cost a pass over the whole graph per question, or a stored score
  and a schema change. Callers × callees ranks the same busy crossroads in click and django at query time, and
  its count can be shown in the answer.
- **The community resource (`repo://communities`) alone.** Its labels are folder names and its top symbols are by
  degree. It does not cover folders or files, and it says nothing about what crosses the boundary.

## Evidence

- On click's `src/click` (530 symbols), the entry points are the public API: `echo`, `option`, `command`,
  `argument`, `Path`, `group`. "Used by" lists the example apps and, apart, `tests` (725 uses in 29 files). It
  takes 85 ms and about 550 tokens.
- On django:
  - `django/db/models` (1,942 symbols): 53 ms, 698 tokens;
  - all of `django/` (11,929 symbols): 181 ms;
  - the whole repository (50,179 nodes): 380 ms, 560 tokens.

  These are medians of 3 at load ~15, so indicative only.
- 15 spec tests on a fixture shop cover:
  - entry-point ranking, both kinds;
  - tests counted apart, both as users and as callers;
  - an all-tests area;
  - dependencies by folder and by file;
  - the layout;
  - a file found by the end of its path;
  - a community by id and by a repeated name;
  - suggestions for a typo, and for a path ending that several files share;
  - the budget cut;
  - JSON;
  - the CLI and the MCP tool giving the same answer.

## Consequences

- One more opt-in tool, `overview`, and the CLI command `code-intel overview`.
- The answer is only as good as the graph's edges. An unresolved call shows its target as "no caller in the
  graph". Better call resolution improves the answer with no change here.
- `resolve.py` gains `matching_nodes`, which reads NodeInfo for any MATCH clause, so a tool reads nodes one way.
