# code-intel

**A code knowledge graph for coding agents and the people who work with them.** It links functions, classes,
imports, calls, entry points, tests and dead symbols of a repository, each cited to `path:line`; a call that it cannot place is
left out, not guessed. Agents query it over MCP; people read it as generated docs. It reads TypeScript, JavaScript, Python, Go and Rust,
and Java, C, C++ and Kotlin as well (`code-intel languages` lists how deep each goes). It runs locally and needs no account or API key.

You need git and [uv](https://docs.astral.sh/uv/getting-started/installation/). In your repository:

```bash
uv tool install --python 3.13 "git+https://github.com/anantduggal/code-intel"
export PATH="$(uv tool dir --bin):$PATH"
code-intel build
code-intel docs
code-intel setup
```

- The `export` line lets this terminal find `code-intel`; `uv tool update-shell` does the same for every new one.
- `build` writes the graph into `.code-intel/`.
- `docs` writes module pages, call maps, dead code and owners into `docs/code-intel/`.
- `setup` registers the MCP server for Claude Code, Codex and Cursor.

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
