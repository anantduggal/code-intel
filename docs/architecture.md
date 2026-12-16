# Architecture

```mermaid
flowchart LR
  subgraph build["code-intel build"]
    walk["walk tracked files<br/>(include / exclude)"] --> parse["parse<br/>(tree-sitter, one plug-in per language)"]
    parse --> resolve["resolve imports<br/>and calls (tiers)"]
    resolve --> sem["entry points, heritage,<br/>types, flags, API calls"]
    sem --> global["communities, processes,<br/>dead code, coupling"]
  end
  global --> store[("KuzuDB graph<br/>+ graph.pickle")]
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
| `pipeline/languages/` | the language plug-in registry and the Python, TypeScript/JavaScript and Go plug-ins |
| `search/` | BM25, the symbol index, the literal (exact text) retriever, optional embeddings, and the engine that fuses them |
| `code_intel/mcp/` | the MCP tools and resources, and the response formatting shared by them |
| `code_intel/explorer/` | the HTTP server (`code-intel serve`): MCP transport, health check and a read-only query bridge |
| `code_intel/synthesis/` | documentation: `code-intel docs` (extractive) and `code-intel synthesize` (LLM, optional extra) |
| `code_intel/intent/` | the optional "why" layer: commits, PRs, code comments, issue trackers, design docs |
| `eval/` | the scorers behind every number in these docs |

The [code map of code-intel](code-map/index.md) shows the same packages as the graph sees them: modules, call
maps, the most-called symbols and dead code, generated from the current source.

## Data flow of a build

1. **Scan.** List the tracked files once and apply include and exclude patterns.
2. **Per language.** Each plug-in parses its files into definitions, imports and raw calls. Import resolution links
   files; call resolution binds each call to a definition at a recorded tier, or leaves it out.
3. **Whole-graph stages.** Entry points, heritage, types, communities (Leiden), processes, dead code (several
   passes from alive roots) and git co-change coupling.
4. **Persist.** Bulk-load KuzuDB, pickle the in-memory graph for incremental builds and `code-intel docs`, write the
   search indexes and the manifest.

## Incremental builds

The manifest records each file's hash and the commit built. An incremental build:
1. diffs the tree against the manifest;
2. removes the changed files' nodes and edges;
3. re-parses those files plus the files that import or call what changed;
4. re-runs the whole-graph stages only when the change is large enough to move them.

It falls back to a full build when the change is too large or the manifest does not match.
