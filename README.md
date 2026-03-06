# code-intel

Index any Python codebase into a queryable knowledge graph that knows **what** the code does *and* **why** it exists.

```
"If I change UserDAO, what breaks?"           → structural graph (CALLS, IMPORTS, EXTENDS)
"What's the full flow for POST /api/v1/invoice?" → process detection + entry points
"Why was the widget pipeline rewritten?"       → intent layer (commits → PRs → Linear → Notion)
"Is this function dead code?"                  → multi-pass reachability analysis
"Which files always change together?"          → git co-change coupling
```

Most static analysis tools stop at **what** — they can tell you a function exists, what it calls, and who calls it. But they can't tell you **why** it was built, what product requirement it serves, or which design doc describes its architecture.

code-intel bridges this gap with an **intent capture layer** that automatically links code to its human context:

1. **Git commits** are parsed and mapped to the structural symbols they changed
2. **Pull requests** (via GitHub CLI) contribute descriptions and review comments
3. **Linear issues** are linked to PRs through a 3-tier resolution strategy (explicit attachment → PR body/branch scan → semantic search)
4. **Notion design docs** are discovered by searching for Linear issue titles, connecting architecture decisions back to implementation

All of this is embedded and stored in Pinecone, creating a bidirectional provenance chain: from any code symbol, you can trace back through the commit, PR, issue, and design doc that motivated it — and from any design doc, you can find every piece of code that implements it.

The graph rebuilds automatically via a GitHub Actions workflow triggered on every PR merge, keeping the knowledge graph perpetually fresh.

## Architecture

```
Repository
    |
    v
 ┌─────────────── Structural Pipeline ───────────────┐
 │  file_walker -> parser -> import_resolver           │
 │  -> call_tracer -> entry_points -> heritage         │
 │  -> types -> community -> process_detector          │
 │  -> dead_code -> coupling                           │
 └────────────────────────┬────────────────────────────┘
                          |
                          v
 ┌─────────────── Intent Pipeline ────────────────────┐
 │  commit_extractor -> pr_enricher -> comment_extract │
 │  -> linear_enricher -> notion_enricher -> backfill  │
 └────────────────────────┬────────────────────────────┘
                          |
                          v
              ┌──────── Storage ────────┐
              │  KuzuDB    BM25         │
              │  (graph)  (search)      │
              │       Pinecone          │
              │  (intent + features)    │
              └────────────┬────────────┘
                           |
            ┌──────────────┼──────────────┐
            v              v              v
       MCP Server    Graph Explorer   Feature Synthesis
      (14+ tools)   (React/sigma.js) (Claude API -> docs)

              ┌──── Self-Healing ────┐
              │  GitHub Actions      │
              │  (rebuild on merge)  │
              └──────────────────────┘
```

## Highlights

### Dead Code Detection

Most dead code tools check "is this function called?" and stop. That misses mutual recursion clusters, test-only reachability, and framework-injected calls. code-intel runs **6 passes** to catch what simpler tools miss:

**Pass 1 — Alive classification (8 pluggable classifiers).** Before looking for dead code, identify what's *definitely alive*:

| Classifier | What it catches |
|-----------|----------------|
| Framework decorators | `@app.get`, `@router.post`, `@workflow.defn`, `@click.command`, `@serve.deployment` |
| Protocol/ABC implementations | Classes implementing `Protocol` or `ABC` are alive even without direct callers |
| Dunder methods | `__init__`, `__eq__`, `__hash__`, etc. — called implicitly by Python |
| `__init__.py` exports | Re-exported symbols are public API |
| Test functions | `test_*` functions and `@pytest.fixture` |
| Pydantic models | Models and their methods (called by Pydantic internals, not your code) |
| FastAPI `Depends()` | Functions injected via `Depends(get_current_user)` have no explicit callers |
| Signal handlers | `@receiver`, `@on_event` — called by framework event dispatch |

**Pass 2 — Fixed-point propagation.** Mark all zero-caller symbols as dead. Then loop: if *every* caller of a symbol is already dead, that symbol is dead too. Repeat until stable. Catches transitive chains (A→B→C, nothing calls A → all three dead).

**Pass 3 — SCC detection.** Build a directed graph of remaining ambiguous symbols and find strongly connected components with igraph. If a cluster of functions only call each other (mutual recursion) and nothing outside calls in, the entire cluster is dead — even though each function technically "has a caller."

```
# These three functions all "have callers" but are collectively dead:
def process_a():    # called by process_c
    process_b()
def process_b():    # called by process_a
    process_c()
def process_c():    # called by process_b
    process_a()
# SCC detection catches this. Simple "has callers?" checks don't.
```

**Pass 4 — Suspected detection.** Not dead, but suspicious:
- Only reachable through test files (dead in production, alive in tests)
- Single caller with ≤0.5 confidence (likely a tier-4 fuzzy match false positive)

**Pass 5 — Deprecated detection.** `@deprecated` decorators, `DeprecationWarning` in source, and `AGENTS.md` files marking entire directories as legacy.

**Pass 6 — Hierarchical rollup.** If every symbol in a file is dead → dead file. If every file in a directory is dead → dead directory.

Every symbol gets metadata explaining the verdict:
```
dead_status: "dead" | "suspected" | "deprecated" | "alive"
dead_reason: "zero callers, no alive classification"
           | "dead cycle: SCC with no external callers"
           | "transitively dead: all callers dead"
           | "only reachable through test files"
           | "deprecated_directory: legacy/ (This module is deprecated...)"
dead_confidence: 1.0 | 0.7
```

The classifiers are pluggable — pass your own to `detect_dead_code()` or extend `FRAMEWORK_ALIVE_PATTERNS` in `constants.py` to support custom framework decorators.

### Blast Radius Analysis

Before changing a function, see exactly what breaks:
```
> impact("UserDAO.save")

Direct callers (3):
  → user_service.create_user (confidence: 1.0)
  → user_service.update_user (confidence: 1.0)
  → migration_runner.backfill (confidence: 0.8)

Transitive impact (7 more symbols across 4 files)
Affected endpoints: POST /api/v1/users, PUT /api/v1/users/:id
Affected processes: user_signup, user_onboarding
```

### Process Detection

Automatically discovers end-to-end execution flows by tracing from entry points (API routes, workflow triggers) through the call graph. Instead of reading 15 files to understand "what happens when someone hits POST /users", you get the full ordered sequence of functions in one query.

### Community Detection

Uses the Leiden algorithm on the call graph to discover natural clusters of tightly-coupled code. These communities often correspond to features or domains that aren't visible from the directory structure alone. The graph explorer visualizes these as color-coded clusters.

### Git Co-Change Coupling

Analyzes git history to find files that *always change together* — a signal of hidden coupling that the import graph doesn't capture. Useful for identifying candidates for refactoring or for understanding implicit dependencies.

### Shared MCP Server via ngrok

Share the knowledge graph with your whole team without everyone building locally:

```bash
# Terminal 1: start the MCP server
code-intel serve --port 8765

# Terminal 2: expose it publicly
ngrok http 8765
```

Then anyone on your team can point their Claude Code MCP config at the ngrok URL:
```json
{
  "mcpServers": {
    "code-intel": {
      "type": "url",
      "url": "https://your-id.ngrok-free.app/mcp"
    }
  }
}
```

Now everyone queries the same graph — no local setup required.

## Quick Start

### Prerequisites

- Python 3.9+ (3.11+ recommended)
- Node.js 18+ (only if rebuilding the frontend)
- Git

### Installation

```bash
git clone https://github.com/anantduggal/code-intel.git
cd code-intel
pip install -e .
```

### Build a graph

```bash
# Index the current repo (or any Python repo)
code-intel build --repo /path/to/your/repo --verbose

# Output goes to .code-intel/graph.db by default
```

### Start the MCP server

```bash
# HTTP transport (for Claude Code / ngrok)
code-intel serve --port 8765
```

Or add to your Claude Code MCP config for stdio transport:
```json
{
  "mcpServers": {
    "code-intel": {
      "command": "python",
      "args": ["-m", "code_intel.mcp.server"],
      "env": { "CODE_INTEL_DB": ".code-intel/graph.db" }
    }
  }
}
```

### Explore the graph

```bash
# Launch the interactive web explorer
code-intel explore --port 8765

# Opens http://localhost:8765 with a WebGL graph visualization
```

### Generate feature documentation

```bash
# Requires ANTHROPIC_API_KEY
export ANTHROPIC_API_KEY=sk-ant-...

# Synthesize docs for a PR or commit range
code-intel synthesize --db .code-intel/graph.db "abc1234..def5678"

# Or synthesize all changes since last run
code-intel synthesize --db .code-intel/graph.db --recent
```

## CLI Reference

| Command | Description |
|---------|-------------|
| `code-intel build` | Build the knowledge graph from a repository |
| `code-intel serve` | Start the MCP server over HTTP |
| `code-intel explore` | Launch the interactive graph explorer |
| `code-intel synthesize` | Generate feature documentation from changes |
| `code-intel backfill-features` | Rebuild Pinecone + JSON index from existing markdown |

### `code-intel build`

```
Options:
  --repo PATH            Repository root (default: .)
  --db PATH              KuzuDB output path (default: .code-intel/graph.db)
  --verbose              Show progress for each pipeline stage
  --enrich               Run Notion + Linear enrichment after build
  --full-enrichment      Force complete re-enrichment (ignore incremental state)
```

### `code-intel serve`

```
Options:
  --port INT             Port to listen on (default: 8765)
  --db PATH              Path to KuzuDB database
  --verbose              Show full request/response logging
```

### `code-intel explore`

```
Options:
  --port INT             Port for frontend server (default: 8765)
  --db PATH              Path to KuzuDB database
```

### `code-intel synthesize`

```
Options:
  --db PATH              Path to KuzuDB database
  --model TEXT           Claude model for synthesis (default: claude-sonnet-4-6)
  --recent               Synthesize all changes since last run
  SCOPE                  PR number, commit range, or "recent"
```

## Pipeline Stages

The `build` command runs 14 sequential stages. Each enriches the in-memory graph before flushing to KuzuDB:

| # | Stage | Output | Description |
|---|-------|--------|-------------|
| 1 | `file_walker` | File, Folder nodes | Traverses the filesystem |
| 2 | `parser` | Function, Class, Method, Constant nodes | tree-sitter AST parsing |
| 3 | `import_resolver` | IMPORTS edges | Resolves Python imports to target files |
| 4 | `call_tracer` | CALLS edges | 4-tier call resolution with confidence scoring |
| 5 | `entry_points` | Endpoint, Workflow, Activity nodes | Detects FastAPI, Flask, Temporal, Ray Serve |
| 6 | `heritage` | EXTENDS, IMPLEMENTS edges | Class inheritance and protocol tracking |
| 7 | `type_analyzer` | USES_TYPE edges | Type annotation dependency extraction |
| 8 | `community` | Community nodes, MEMBER_OF edges | Leiden algorithm clustering on call graph |
| 9 | `process_detector` | Process nodes, STEP_IN_PROCESS edges | Execution flow detection |
| 10 | `dead_code` | `dead_status` metadata | Multi-pass reachability with SCC detection |
| 11 | `coupling` | COUPLED_WITH edges | Git co-change analysis |
| 12 | `bulk_load` | KuzuDB | Flush graph to embedded database |
| 13 | `bm25_index` | JSON index | BM25 keyword search index |
| 14 | `embeddings` | Vector index | Semantic embeddings (optional) |

### Call Resolution Tiers

The call tracer uses 4 tiers of decreasing confidence:

| Tier | Confidence | Method |
|------|-----------|--------|
| 1 | 1.0 | Direct import + local call (same file) |
| 2 | 1.0 | Module-level call via import |
| 3 | 0.8 | Qualified module call |
| 4 | 0.5 | Global fuzzy match (filtered by builtin blocklist) |

## Intent Pipeline — The "Why" Layer

The structural pipeline tells you **what** the code does. The intent pipeline tells you **why** it exists. When you run `code-intel build --enrich`, the system captures developer intent from four sources and links them into a searchable provenance chain.

### Sources

| # | Source | Extractor | What it captures |
|---|--------|-----------|------------------|
| 1 | Git commits | `commit_extractor` | Commit messages mapped to changed symbols via KuzuDB |
| 2 | Pull requests | `pr_enricher` | PR descriptions + substantive review comments (via `gh` CLI) |
| 3 | Code comments | `comment_extractor` | Inline TODO/FIXME/HACK/NOTE comments mapped to enclosing symbols |
| 4 | Linear issues | `linear_enricher` | Issue titles, descriptions, and comments linked to PRs |
| 5 | Notion docs | `notion_enricher` | Design documents discovered by searching Linear issue titles |

### Linear Issue Linking (3-Tier Strategy)

Connecting PRs to their motivating Linear issue uses progressively fuzzier matching:

| Tier | Confidence | Method |
|------|-----------|--------|
| 1a | High | Linear attachment lookup (PR URL → issue) |
| 1b | High | PR body/comment scan for `linear.app` URLs or `ENG-123` patterns |
| 1c | High | Branch name prefix extraction (`ENG-123-feature-name`) |
| 2 | Medium | Semantic search of Linear issues using PR title |
| 3 | None | No match found |

### Notion Doc Linking

After Linear issues are resolved, Notion documents are discovered by:
1. **Tier 1 (High):** Search Notion using the Linear issue title
2. **Tier 2 (Medium):** Search Notion using the PR title
3. **Tier 3:** No match

### Provenance Chain

Once all sources are linked, a cross-reference backfill re-upserts commit and PR records with their `linear_issue_id` and `notion_page_id`, enabling bidirectional traversal:

```
Code Symbol
  └── changed in Commit abc123
        └── part of PR #42
              └── implements Linear ENG-123
                    └── designed in Notion doc "Auth Architecture"
```

Querying from *any* direction works: "which code implements ENG-123?" or "what design doc covers `auth_handler`?"

### Incremental Enrichment

The system tracks state in `.code-intel/.enrichment_state.json` so subsequent runs only process new PRs and commits. Use `--full-enrichment` to force a complete rebuild.

```bash
# Structural graph only (no intent)
code-intel build --repo .

# Structural + intent capture from all sources
code-intel build --repo . --enrich

# Force full re-enrichment (ignore incremental state)
code-intel build --repo . --enrich --full-enrichment
```

## Self-Healing via GitHub Actions

A workflow at `.github/workflows/rebuild-graph.yml` triggers on every PR merge to `main`, automatically rebuilding the knowledge graph and running intent enrichment. This keeps the graph perpetually in sync with the codebase — no manual rebuilds needed.

The workflow:
1. Checks out the repo
2. Installs code-intel
3. Runs `code-intel build --repo . --enrich --verbose`
4. Synthesizes feature docs for the merged changes (`code-intel synthesize --recent`)
5. Commits updated graph artifacts back to the repo

Required repository secrets: `ANTHROPIC_API_KEY`, and optionally `PINECONE_API_KEY`, `LINEAR_API_KEY`, `NOTION_TOKEN` for full enrichment.

## Knowledge Graph Schema

### Node Types

| Kind | Description | Example ID |
|------|-------------|------------|
| `File` | Python source file | `src/api/handlers.py:handlers:File` |
| `Folder` | Directory | `src/api:api:Folder` |
| `Function` | Top-level function | `src/api/handlers.py:handle_request:Function` |
| `Class` | Class definition | `src/models/user.py:UserModel:Class` |
| `Method` | Class method | `src/models/user.py:UserModel.validate:Method` |
| `Constant` | Module-level constant | `src/config.py:MAX_RETRIES:Constant` |
| `ExternalModule` | Third-party import | `ext:requests:ExternalModule` |
| `Endpoint` | HTTP route | `endpoint:POST:/api/v1/users` |
| `Workflow` | Temporal workflow | `workflow:data_processing` |
| `Activity` | Temporal activity | `activity:send_email` |
| `Community` | Detected cluster | `community:3:Community` |
| `Process` | Execution flow | `process:user_signup:Process` |

### Edge Types

| Type | Description |
|------|-------------|
| `CONTAINS` | Directory contains file |
| `DEFINES` | File defines symbol |
| `IMPORTS` | File imports from file |
| `CALLS` | Function calls function (with confidence) |
| `EXTENDS` | Class inherits from class |
| `IMPLEMENTS` | Class implements protocol |
| `USES_TYPE` | Function uses type in annotations |
| `MEMBER_OF` | Symbol belongs to community |
| `STEP_IN_PROCESS` | Function is step in execution flow |
| `COUPLED_WITH` | Files change together in git history |
| `ROUTES_TO` | Endpoint routes to handler function |

## MCP Server

The MCP server exposes 14 tools and 5 resources for Claude Code integration:

### Tools

| Tool | Description |
|------|-------------|
| `query` | BM25 keyword search by name or concept |
| `context` | 360-degree view of a symbol (callers, callees, types, community) |
| `impact` | Blast radius analysis ("what breaks if I change X?") |
| `detect_changes` | Map a git diff to affected graph nodes |
| `dead_code` | Find unreachable functions with reachability analysis |
| `coupling` | Find files that always change together |
| `cypher` | Run read-only Cypher queries directly |
| `query_intent` | Search the "why" layer — find commits, PRs, Linear issues, and Notion docs by meaning |
| `link_doc` | Manually link a design document to code symbols |
| `query_feature` | Semantic search over synthesized feature documentation |
| `list_features` | Browse the feature documentation catalog |
| `feature_context` | Read full feature documentation |
| `synthesize` | Generate feature docs from a commit range (uses intent context) |

### Resources

| URI | Description |
|-----|-------------|
| `repo://schema` | Node and edge types with properties |
| `repo://communities` | Community list with metadata |
| `repo://processes` | Detected execution flows |
| `repo://staleness` | Index freshness status |
| `repo://context` | Repository overview |

## Graph Explorer

The web explorer is a React + TypeScript frontend using sigma.js for WebGL graph rendering. It handles 10K+ nodes smoothly with ForceAtlas2 layout.

Features:
- Community overview with meta-graph visualization
- Drill-down into individual communities
- Node detail panel (callers, callees, source code)
- Filter by community, node kind, file prefix, edge type
- BM25 search bar
- Double-click to expand node neighbors

## Dependencies

| Package | Purpose | Required? |
|---------|---------|-----------|
| `kuzu` | Embedded graph database (stores the knowledge graph) | Yes |
| `tree-sitter` | Incremental AST parsing for Python source | Yes |
| `tree-sitter-python` | Python language grammar for tree-sitter | Yes |
| `pandas` | DataFrame-based bulk loading into KuzuDB | Yes |
| `rank-bm25` | BM25 keyword search indexing | Yes |
| `python-igraph` | Graph algorithms (SCC detection in dead code) | Yes |
| `leidenalg` | Leiden community detection algorithm | Yes |
| `click` | CLI framework | Yes |
| `fastapi` | REST API for explorer + HTTP MCP transport | Yes |
| `uvicorn` | ASGI server for FastAPI | Yes |
| `mcp[fastmcp]` | Model Context Protocol server for Claude Code | Yes |
| `anthropic` | Claude API client for feature synthesis | Yes |
| `backoff` | Retry with exponential backoff for API calls | Yes |
| `pinecone` | Vector database for intent + feature search | Optional* |
| `notion-client` | Notion API for document enrichment | Optional* |
| `httpx` | HTTP client for Linear GraphQL API | Optional* |
| `google-genai` | GCP Gemini embeddings | Optional** |
| `fastembed` | Local CPU embeddings (no API key needed) | Optional** |

\* Included in core install but features are gated by API key env vars. Without keys, the system gracefully degrades to BM25-only search.

\*\* Install with `pip install -e ".[embeddings]"` or `pip install -e ".[local-embeddings]"`.

## Configuration

All configuration is via environment variables. See `.env.example` for the full list.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | For `synthesize` | — | Claude API key |
| `PINECONE_API_KEY` | No | — | Enables intent + feature vector search |
| `LINEAR_API_KEY` | No | — | Enables Linear issue enrichment |
| `NOTION_TOKEN` | No | — | Enables Notion document enrichment |
| `GCP_CREDENTIALS_JSON` | No | — | GCP service account JSON for embeddings |
| `CODE_INTEL_MODEL` | No | `claude-sonnet-4-6` | LLM model for synthesis |
| `CODE_INTEL_TOKEN_BUDGET` | No | `100000` | Max context tokens for synthesis |
| `CODE_INTEL_PINECONE_INDEX` | No | `code-intel` | Pinecone index name |

## Project Structure

```
code_intel/                  # Main package
  cli.py                     # CLI entry point (build, serve, explore, synthesize)
  config.py                  # Centralized configuration with env var overrides
  constants.py               # Node/edge types, framework patterns
  db.py                      # KuzuDB persistence layer
  graph.py                   # In-memory knowledge graph accumulator
  models.py                  # Node and Edge dataclasses
  agent/                     # Agent augmentation hooks
  explorer/                  # FastAPI backend + React frontend
    app.py                   # REST API (detail panel, filters, process view)
    frontend/                # React + TypeScript + sigma.js
    static/                  # Pre-built frontend assets
  intent/                    # "Why" layer — developer intent capture
    store.py                 # Pinecone-backed intent store (embed + rerank)
    commit_extractor.py      # Git commit → symbol mapping
    pr_enricher.py           # GitHub PR descriptions + review comments
    comment_extractor.py     # Inline TODO/FIXME/HACK/NOTE extraction
    linear_enricher.py       # 3-tier Linear issue linking
    notion_enricher.py       # Design document discovery via Notion search
  mcp/                       # MCP server
    server.py                # Server entry point
    tools/                   # 14 semantic tools
    resources.py             # 5 resource endpoints
  synthesis/                 # Feature documentation generation
    assembler.py             # Context assembly from graph
    synthesizer.py           # Claude API integration
    store.py                 # Markdown + Pinecone persistence

pipeline/                    # Code parsing and analysis
  file_walker.py             # Filesystem traversal
  parser.py                  # tree-sitter AST parsing
  import_resolver.py         # Import resolution
  call_tracer.py             # Call tracing (4-tier confidence)
  entry_points.py            # Framework endpoint detection
  heritage.py                # Inheritance tracking
  type_analyzer.py           # Type annotation analysis
  community.py               # Leiden clustering
  process_detector.py        # Execution flow detection
  dead_code.py               # Dead code detection
  coupling.py                # Git co-change analysis

search/                      # Search engines
  bm25.py                    # BM25 keyword index
  embeddings.py              # Semantic vector index
  hybrid.py                  # Reciprocal Rank Fusion

.github/workflows/
  rebuild-graph.yml          # Self-healing: rebuild on every PR merge
```

## License

MIT
