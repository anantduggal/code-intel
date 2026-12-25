# Architecture

```mermaid
flowchart LR
  subgraph build["code-intel build"]
    walk["walk tracked files<br/>(include / exclude)"] --> parse["parse<br/>(tree-sitter, one plug-in per language)"]
    parse --> resolve["resolve imports<br/>and calls (tiers)"]
    resolve --> sem["entry points, heritage,<br/>types, API calls"]
    sem --> global["communities, processes,<br/>dead code, coupling"]
  end
  global --> store[("graph.db (SQLite)")]
  global --> idx[("BM25, symbol and<br/>literal indexes")]
  store --> mcp["MCP server<br/>(stdio / HTTP)"]
  idx --> mcp
  store --> docs["code-intel docs<br/>(Markdown + docs.json)"]
  store --> cli["CLI: check, languages, ..."]
  mcp --> agent(["coding agent"])
  docs --> people(["people"])
```

## Packages

| Package | Role |
|---|---|
| `pipeline/` | the build stages: file walking, parsing, import and call resolution, entry points, heritage, types, communities, processes, dead code, coupling, validation, fingerprints for incremental builds |
| `pipeline/languages/` | the language plug-in registry and one plug-in per language ([Languages](reference/languages.md)) |
| `search/` | BM25, the symbol index, the literal (exact text) retriever, optional embeddings, and the engine that fuses them |
| `code_intel/mcp/` | the MCP tools and resources, and the response formatting shared by them |
| `code_intel/explorer/` | the HTTP server (`code-intel serve`): MCP transport, health check and a read-only query bridge |
| `code_intel/synthesis/` | documentation: `code-intel docs` (extractive) and `code-intel synthesize` (LLM, optional extra) |
| `code_intel/intent/` | the optional "why" layer: commits, PRs, code comments, issue trackers, design docs |
| `eval/` | the scorers behind every number in these docs |

Why these pieces:
- SQLite for the stored graph: [decision 0155](decisions/0155-the-graph-is-stored-in-sqlite.md);
- bm25s for lexical search: [decision 0002](decisions/0002-bm25s.md);
- five MCP tools by default: [decision 0005](decisions/0005-five-tool-mcp-surface.md).

[All decisions](decisions/index.md).

The [code map of code-intel](code-map/index.md) shows the same packages as the graph sees them: modules, call
maps, the most-called symbols and dead code, generated from the current source.

## Data flow of a build

1. **Scan.** List the tracked files once and apply include and exclude patterns.
2. **Per language.** Each plug-in parses its files into definitions, imports and raw calls. Import resolution links
   files; call resolution binds each call to a definition at a recorded tier, or leaves it out.
3. **Whole-graph stages.** Entry points, heritage, types, communities (Leiden), processes, dead code (several
   passes from alive roots) and git co-change coupling.
4. **Persist.** Write the graph to SQLite, the search indexes and the manifest. An update reads the graph from there and changes
   the rows that differ.

## Incremental builds

The manifest records each file's hash and the commit built. An incremental build:
1. diffs the tree against the manifest;
2. removes the changed files' nodes and edges;
3. re-parses those files plus the files that import or call what changed (of a language other than Python, TypeScript and
   JavaScript: all of its files, but of Go it follows the calls only in files where they can lead elsewhere now);
4. re-runs the whole-graph stages (communities, processes, dead code) after every change of a source file.

It falls back to a full build when the change is too large, when a file that decides links changed (a `pyproject.toml`
that installs the project in another way), or when the manifest does not match.
