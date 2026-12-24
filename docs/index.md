# code-intel

**A code knowledge graph for coding agents and the people who work with them.** It covers every function, class,
import, call, entry point, test and dead symbol in a repository, resolved and cited to `path:line`. Agents query it
over MCP; people read it as generated docs. It handles Python in depth, plus TypeScript/JavaScript, Go, Java and more, runs locally, and
needs no account or API key.

```bash
pip install "git+https://github.com/anantduggal/code-intel"
code-intel build --repo .                  # the graph, in .code-intel/
code-intel docs --repo .                   # docs/code-intel/: module pages, call maps, dead code, owners
python -P -m code_intel.mcp.server --db .code-intel/graph.db   # MCP over stdio for your agent
```

## What it answers

| Question | Tool |
|---|---|
| Where is the code that does X? | `search`: exact names, literal text, then BM25 (and semantic, with [local embeddings](local-embeddings.md)) |
| How does this work? | `explain`, with a topic in your own words: the functions it runs through, in order, with their code |
| Who calls this? | `callers`, each with its line of code |
| Tell me about this symbol, or these | `context`: the code as the file is now, callers, callees |
| What breaks if I change this? | `impact`: ranked callers by file, plus the tests to run |
| Anything else in the graph | `sql` (read-only) |

Those five are served by default. Opt-in (`CODE_INTEL_TOOLS`): `diff_impact` for a whole diff, `detect_changes`,
`dead_code` with the reason, `coupling` and more ([MCP tools](reference/mcp-tools.md)).

## How good the answers are

Every number here comes from a script in `eval/`; [Benchmarks](benchmarks.md) lists the commands.

--8<-- "README.md:numbers"

## Where to go next

- [Quickstart](quickstart.md): from install to an agent using it, in two minutes.
- [Concepts](concepts.md): nodes, edges, resolution tiers, freshness.
- [Generated docs](generated-docs.md): `code-intel docs`, and how its accuracy is checked.
- [Terminal commands](terminal.md) and [pull requests](pull-requests.md): the same answers for people, and a report on every pull request.
- [Design decisions](decisions/index.md): why the graph, the search and the tools are built the way they are.
- [CLI](reference/cli.md) and [MCP tools](reference/mcp-tools.md) reference.
