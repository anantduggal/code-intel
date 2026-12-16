# code-intel

**A code knowledge graph for coding agents and the people who work with them.** It covers every function, class,
import, call, entry point, test and dead symbol in a repository, resolved and cited to `path:line`. Agents query it
over MCP; people read it as generated docs. It handles Python, TypeScript/JavaScript and Go, runs locally, and
needs no account or API key.

```bash
pip install "git+https://github.com/anantduggal/code-intel"
code-intel build --repo .                  # the graph, in .code-intel/
code-intel docs --repo .                   # docs/code-intel/: module pages, call maps, dead code, owners
python -m code_intel.mcp.server --db .code-intel/graph.db   # MCP over stdio for your agent
```

## What it answers

| Question | Tool |
|---|---|
| Where is the code that does X? | `query`: exact names, literal text, then BM25 (and embeddings, if enabled) |
| Who calls this, and what does it call? | `context` |
| What breaks if I change this? | `impact`, `diff_impact` for a whole diff |
| What did this diff touch? | `detect_changes` |
| Is this dead? | `dead_code`, with the reason |
| What changes together with this file? | `coupling` |
| Anything else in the graph | `cypher` (read-only) |

## How good the answers are

Every number here comes from a script in `eval/`; [Benchmarks](benchmarks.md) lists the commands.

--8<-- "README.md:numbers"

## Where to go next

- [Quickstart](quickstart.md): from install to an agent using it, in two minutes.
- [Concepts](concepts.md): nodes, edges, resolution tiers, freshness.
- [Generated docs](generated-docs.md): `code-intel docs`, and how its accuracy is checked.
- [CLI](reference/cli.md) and [MCP tools](reference/mcp-tools.md) reference.
