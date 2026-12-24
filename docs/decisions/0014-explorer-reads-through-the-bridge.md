# 0014. The explorer reads the graph through the read-only bridge, lays it out in the browser, and ships built

**Status:** Accepted (`d482d41`, `b2e0146`, `1ba469c`, `6931986`). Since
[0155](0155-the-graph-is-stored-in-sqlite.md) the page sends no queries. The layout and the stars are replaced by
[0167](0167-the-explorer-is-one-drawing-that-answers-three-questions.md).

## Context

The web explorer (`code-intel explore`, or `/explorer/` under `code-intel serve`) needs the community sizes and the
links between them, a community's members and edges, a node's connections, and the blast radius and dead-code
tiers. Before this record, `code-intel explore` served the page as static files without the `/api/mcp` bridge the
page fetches from, so it opened with no data. Three questions shape the page: where its data comes from, where the
3D layout is computed, and how it ships to someone who installed code-intel with pip or uv.

## Decision

- **Data only through the read-only bridge.** Every request is a `tools/call` to `POST /api/mcp`. Almost all of
  them are `cypher` queries, through the same validator as the agent's `cypher` tool. The bridge caps a query at
  1000 rows, so the page pages with `SKIP`. String literals splice a quote in as `+ "'" +`, because the validator
  rejects `\'` and Kuzu has no `''` escape.
- **A bridge branch only when cypher cannot give the tool's answer.** Search uses the server's engine (`query`).
  The blast radius gets one read-only branch, `impact`, which runs `impact._batch_bfs` and `_batch_callees`: the
  traversal the default `impact` tool answers from. The dead-code overlay is cypher carrying the `dead_code` tool's
  own filter.
- **The layout runs in the browser** with d3-force-3d, seeded from each id, so a view looks the same every time.
- **Stars are communities with 3 or more members.** Smaller ones stay reachable through search and the detail
  panel.
- **The built page is committed** in `code_intel/explorer/static/` and ships in the wheel. Node is needed only to
  change the page.

## Alternatives

- **Purpose-built JSON endpoints:** shorter requests, but more server code to keep in step with the schema, and a
  second read path to secure next to the validated cypher one.
- **Coordinates computed at build time:** adds build time, stores data that goes stale after every incremental
  update, and fixes one layout for every view.
- **A server-side layout endpoint:** CPU on the server per request, and a new endpoint.
- **The blast radius re-implemented in cypher in the browser:** no new branch, but it would drift from the
  `impact` tool's tiers. The overlay would then disagree with what an agent was told.
- **Build the frontend at install time, or require Node:** most pip and uv users have no Node, and a wheel build
  would then depend on npm.
- **Draw every community:** on django 5.1, 9,287 of the 9,541 communities have 1 or 2 members. As stars they would
  outnumber the 254 that carry structure 37 to 1.

## Evidence

All numbers were measured on the branch that merged as `d482d41` .. `21c89f5`. The graphs are django 5.1 (tag
`5.1`, 50,125 nodes) and click 8.1.7 (tag `8.1.7`, 1,363 nodes), each built with `code-intel build --repo .`.

- **Latency.** The page's own data layer (`src/hooks/useGraphData.ts`, bundled for node) is replayed against the
  real `create_serve_app` in-process:
  `cd code_intel/explorer/frontend && npm run replay -- <graph.db> --impact <symbol id> --search <a,b,c>`.
  - django (two runs, the spread is machine load), with `--impact django/urls/base.py:reverse:Function --search
    HttpResponse,reverse,QuerySet.filter`: galaxy 477-840 ms, a community's first page 683-1242 ms, each further
    page 204-277 ms, node detail 52-58 ms, search 22-44 ms, blast radius 111-200 ms.
  - click (one run), with `--impact src/click/utils.py:echo:Function --search Context,echo,get_current_context`:
    galaxy 38 ms, blast radius of `echo` 6 ms.
- **Community sizes.** Run through the `cypher` tool or the bridge on the django graph:
  `MATCH (n:CodeNode)-[r:CodeRelation]->(c:CodeNode) WHERE r.type = 'MEMBER_OF' WITH c, count(n) AS m RETURN
  count(c) AS communities, sum(CASE WHEN m < 3 THEN 1 ELSE 0 END) AS under_3` returns 9,541 and 9,287.
- **Exact equality,** in `code_intel/tests/test_explorer_ui.py`. `test_impact_branch_matches_the_impact_tool`: the
  `impact` branch returns the tool's BFS. `test_dead_code_overlay_selects_what_the_dead_code_tool_reports`: the
  overlay selects `_query_dead_symbols`' set. On django that is 225 confirmed and 5,457 possibly dead, by the same
  replay. Every query shape the page sends passes the bridge's validator on a fixture, including an id that
  contains a quote.
- **Bundle.** `cd code_intel/explorer/frontend && npm ci && npm run build` reproduces `static/` exactly. Vite reports
  the JS as 1,436 kB, 411 kB gzip. `find code_intel/explorer/static -type f -exec cat {} + | wc -c` gives
  1,782,040 bytes (1.78 MB) in 15 files.
- **Untouched surface:** `git diff --stat d482d41~1 21c89f5 -- code_intel/mcp code_intel/pipeline code_intel/search
  code_intel/db` is empty.

## Consequences

- The explorer's limits are the bridge's limits: the 1000-row cap means paging, and a gap in the validator is the
  `cypher` tool's to fix.
- An overlay that has to match a tool gets a bridge branch that calls that tool's own code, never a copy of it.
  The next overlays (a diff's blast radius from `diff_impact`, a path A→B from `trace`) follow this pattern.
- Each frontend change rewrites `static/`. Reviewers read `frontend/src`, and one change at a time should edit
  the built page, because parallel edits of `static/` conflict.
- The galaxy re-runs two aggregate queries on every load (about 0.5-0.8 s on django). A per-build cached summary
  is the next step if that becomes the bottleneck.
