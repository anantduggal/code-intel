# Design decisions

One short record per design decision that shapes code-intel: the problem, what was chosen, what lost and why, and
the measurement behind it. A record changes only by a new record that supersedes it, so the reasoning stays
readable later.

| # | Decision | Status |
|---|---|---|
| [0001](0001-kuzu-and-the-graphstore-seam.md) | Kuzu as the embedded graph store, behind a GraphStore seam | Accepted (Kuzu); Proposed (seam) |
| [0002](0002-bm25s.md) | Lexical search on bm25s, with the scores of the earlier index | Accepted |
| [0003](0003-resolution-tiers-and-confidence.md) | Every call edge carries its resolution tier and a confidence; no guessing by name | Accepted |
| [0004](0004-layer-1-and-layer-2.md) | Layer 1 (per-file facts) and Layer 2 (whole-graph analysis) | Accepted (Layer 1); in progress (Layer 2 pending marker) |
| [0005](0005-five-tool-mcp-surface.md) | Five MCP tools by default, the rest opt-in | Accepted |
| [0006](0006-calls-traced-below-l3.md) | `calls_traced: false` for languages whose calls are not traced yet | Accepted |
| [0007](0007-dead-code-bars-and-the-deletion-oracle.md) | Dead code graded by a deletion oracle against pre-registered bars | Accepted (bars); in progress (oracles) |
| [0008](0008-deterministic-outputs.md) | One input, one output: deterministic tool answers and generated docs | Accepted |
| [0012](0012-dead-code-roots-before-dead-code.md) | A language joins dead code when its roots are modelled, not when its calls are traced | Accepted |

Each record has five parts:
- **Context**: the problem and the evidence that it mattered.
- **Decision**.
- **Alternatives**, and why they lost.
- **Evidence**: the numbers, with the commit and the command that produced them.
- **Consequences**: what follows, including the costs.

Numbers quoted from a commit were measured when that commit landed. [Benchmarks](../benchmarks.md) has the current
ones.
