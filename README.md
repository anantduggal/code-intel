# code-intel

Index any Python **or** TypeScript/TSX codebase into a queryable knowledge graph that knows **what** the code does *and* **why** it exists — and that spans across frontend and backend.

```
"If I change UserDAO, what breaks?"              → structural graph (CALLS, IMPORTS, EXTENDS)
"Which React pages gate on the 'dark-mode' flag?"→ feature_flag tool (GATES / SAME_FLAG edges)
"Who calls POST /api/v1/invoice?"                   → api_surface tool (CALLS_ENDPOINT edges)
"Why was the widget pipeline rewritten?"          → intent layer (commits → PRs → Linear → Notion)
"Is this function dead code?"                     → 6-pass reachability analysis
"Which files always change together?"             → git co-change coupling
"What actually changed between these two SHAs?"   → diff_impact (batched merge + dedup)
```

Most static analysis tools stop at **what** — they can tell you a function exists, what it calls, and who calls it. But they can't tell you **why** it was built, what product requirement it serves, or which design doc describes its architecture. And almost none can follow a request across the frontend / backend boundary.

code-intel closes both gaps:

1. **Cross-stack structural graph.** Parse Python and TypeScript/TSX in a single pass, resolve imports across pnpm packages, classify React components vs hooks, and link frontend API calls to the backend Endpoint they hit. Feature flags defined on the frontend are cross-referenced in backend code, so a single "who gates on this flag?" query returns results from both stacks.
2. **Intent capture layer.** Git commits, PRs, Linear issues, and Notion design docs are embedded and linked to the symbols they changed — a bidirectional provenance chain from code to product context.
3. **Incremental rebuilds.** File-level fingerprinting plus a KuzuDB delta-persistence layer means typical push-triggered rebuilds finish in <60s instead of re-running the full 7-minute pipeline.
4. **Self-healing.** A GitHub Action rebuilds the graph on every merge to `main`, re-runs enrichment incrementally, regenerates feature docs for the diff, and commits the updated artifacts back — no manual refreshes.

## What's new in v2

| Phase | Capability |
|-------|------------|
| 36–38 | TypeScript / TSX parsing, pnpm workspace discovery, cross-package import resolution with tier-confidence scoring |
| 39 | Feature flag detection with FE + BE cross-referencing (`GATES`, `SAME_FLAG` edges; gap detection) |
| 40 | API surface mapping — FE `fetch` / `axios` call sites → BE `Endpoint` nodes via `CALLS_ENDPOINT` |
| 41 | Multi-repo scope (`fe` / `be` / `cross`) on every MCP tool; `_derive_repo` classifier + partitioned output |
| 42 | New MCP tools: `feature_flag`, `api_surface`, `diff_impact` |
| 43 | Graph validation pass catches dangling edges, duplicate IDs, broken scope before shipping bad query results; cross-repo E2E test suite |
| 44–47 | Incremental builds: file fingerprints, build manifest, `GraphDelta`, pickle round-trip, `KuzuAdapter.delta_load`, optimized Python import resolver (421s → <60s) |

## Architecture

```
Backend repo (Python)          Frontend repo (TypeScript/TSX, optional)
        │                                │
        └──────────────┬─────────────────┘
                       v
        ┌────────────────────── Structural Pipeline ──────────────────────┐
        │  py: file_walker → parser → import_resolver → call_tracer       │
        │      → entry_points → heritage → types                          │
        │  ts: ts_file_walker → ts_parser → ts_import_resolver            │
        │  shared: feature_flag_detector → api_client_mapper              │
        │          → community → process_detector → dead_code             │
        │          → coupling → validation                                │
        └──────────────────────────────┬──────────────────────────────────┘
                                       v
        ┌────────────────────── Intent Pipeline ───────────────────────────┐
        │  commit_extractor → pr_enricher → comment_extractor              │
        │  → linear_enricher → notion_enricher → backfill                  │
        └──────────────────────────────┬───────────────────────────────────┘
                                       v
                        ┌───────── Storage ─────────┐
                        │  KuzuDB (graph)           │
                        │  BM25 + embeddings index  │
                        │  Pinecone (intent / docs) │
                        │  Build manifest (delta)   │
                        └──────────────┬────────────┘
                                       v
                ┌──────────────────────┼──────────────────────┐
                v                      v                      v
           MCP Server          Graph Explorer          Feature Synthesis
          (17 tools, scoped)  (React + sigma.js)     (Claude → markdown)

                    ┌──────── Self-Healing ─────────┐
                    │  .github/workflows/           │
                    │  rebuild-graph.yml            │
                    │  (incremental rebuild on      │
                    │   every merge to main)        │
                    └───────────────────────────────┘
```

## Highlights

### Cross-stack feature flag detection

A flag defined on the frontend in your flag config file is cross-referenced against usage on the backend — including expression-based gates like `flag == "treatment"`. You get:

- `FeatureFlag` nodes with `metadata.repo` in `{fe, be, cross}`
- `GATES` edges from a flag to every Component / Hook / Function whose body references it
- `SAME_FLAG` edges linking FE and BE occurrences of the same flag name
- `be_missing` / `fe_missing` metadata on flags with one-sided usage

```
> feature_flag("dark-mode")

Frontend gates (3):
  → pages/Editor.tsx:EditorPage:Component (metadata.variant: "treatment")
  → hooks/useDarkMode.ts:useDarkMode:Hook
  → components/Toolbar.tsx:Toolbar:Component
Backend gates (2):
  → services/editor/handler.py:create_session:Function
  → services/editor/engine.py:route_request:Function
Gap: flag is defined and used on FE but be_missing=False → safe to read on BE
```

### API surface across the frontend / backend boundary

`map_api_clients` walks the frontend API modules, normalizes URL templates, and emits `APICall` nodes linked via `CALLS_ENDPOINT` to matching `Endpoint` nodes on the backend. Static URL matches get 0.95 confidence; templated URLs with interpolation get 0.60. Orphan API calls (no matching backend endpoint) are flagged on the node so stale client code is easy to find.

```
> api_surface("POST /api/v1/invoices")

Callers (frontend, 4):
  → packages/app/src/api/modules/invoice.ts:createInvoice:Function (confidence 0.95)
  → packages/app/src/api/modules/invoice.ts:updateInvoice:Function (confidence 0.95)
  → pages/Upload.tsx:useCreateInvoice:Hook (confidence 0.60, template URL)
  → packages/admin/src/api/invoice.ts:adminCreate:Function (confidence 0.95)
Handler (backend):
  → services/invoice/handler.py:create_invoice:Function
Gated by (flags): dark-mode, new-invoice-player
```

### Multi-repo scope

Every MCP tool (except raw `cypher`) accepts a `scope` parameter. Results are either filtered to a single side or partitioned into per-repo sections:

```
> context("create_invoice", scope=None)

## Backend
- services/invoice/handler.py:create_invoice:Function
  callers: ...
  callees: ...
## Frontend
- packages/app/src/api/modules/invoice.ts:createInvoice:Function
  callers: ...
  callees: ...
## Cross-repo
- feature flag gates: dark-mode (both FE + BE)
```

`_derive_repo` classifies every node (paths starting with `frontend/` → `fe`, `FeatureFlag` nodes use their `metadata.repo`, everything else → `be`). Shared Cypher fragments in `code_intel.mcp.scope` keep the scope implementation identical across tools.

### Incremental builds

A full rebuild on a mid-size monorepo takes minutes. Most pushes only touch a handful of files. `--incremental` short-circuits that:

1. Load the manifest written by the last build (`fingerprint.py`)
2. Hash the current tree; derive `added` / `modified` / `removed` per repo
3. Cascade changes through `IMPORTS` edges so renames propagate to dependents
4. Re-run only the affected pipeline stages on the changed slice
5. Produce a `GraphDelta`, apply it via `KuzuAdapter.delta_load()`, and write a fresh manifest

End-to-end: 421s full build → <60s incremental on a typical slice. A pickle round-trip of the in-memory graph keeps warm startup under a second.

Full rebuilds are the automatic fallback when the manifest is missing or schema-incompatible, so there's no "stuck in a bad state" mode — just `rm -rf .code-intel` and the next run is a clean build.

### Dead code detection (6 passes)

Most dead code tools check "is this function called?" and stop. That misses mutual recursion clusters, test-only reachability, and framework-injected calls. code-intel runs **6 passes**:

**Pass 1 — Alive classification (8 pluggable classifiers).** Before looking for dead code, identify what's *definitely alive*:

| Classifier | What it catches |
|-----------|----------------|
| Framework decorators | `@app.get`, `@router.post`, `@workflow.defn`, `@click.command`, `@serve.deployment`, custom gateway decorators |
| Flask blueprint routes | `@bp.route("/...")` on any blueprint |
| Protocol/ABC implementations | Classes implementing `Protocol` or `ABC` |
| Dunder methods | `__init__`, `__eq__`, `__hash__`, etc. |
| `__init__.py` exports | Re-exported symbols are public API |
| Test functions | `test_*` functions and `@pytest.fixture` |
| Pydantic models | Models and their methods |
| FastAPI `Depends()` | Dependency-injected functions |
| Signal handlers | `@receiver`, `@on_event` |

**Pass 2 — Fixed-point propagation.** Mark all zero-caller symbols as dead. Loop: if *every* caller of a symbol is already dead, that symbol is dead too.

**Pass 3 — SCC detection.** Build a directed graph of remaining ambiguous symbols and find strongly connected components (iterative Tarjan, standard library). Mutual recursion clusters with no external entry point are collectively dead.

**Pass 4 — Suspected detection.** Only reachable through test files, or single-caller with ≤0.5 confidence.

**Pass 5 — Deprecated detection.** `@deprecated` decorators, `DeprecationWarning` in source, and `AGENTS.md` markers.

**Pass 6 — Hierarchical rollup.** Every symbol in a file dead → dead file. Every file in a dir dead → dead dir.

Every symbol gets `dead_status`, `dead_reason`, and `dead_confidence` metadata.

### Blast radius analysis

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
Affected frontend callers (via CALLS_ENDPOINT): 4
```

### Shared MCP server via ngrok

Share the knowledge graph with your team without everyone building locally:

```bash
# Terminal 1: a shared secret, and the ngrok hostname as an accepted Host header
export CODE_INTEL_TOKEN=$(openssl rand -hex 24)
code-intel serve --port 8765 --allowed-host <your-subdomain>.ngrok-free.app
# Terminal 2
ngrok http 8765
```

Then point any Claude Code MCP config at the ngrok URL, with the header `Authorization: Bearer $CODE_INTEL_TOKEN`, and
everyone queries the same graph.

**Security defaults of `serve`:**
- It binds `127.0.0.1`. Pass `--host` to widen it; it warns when you do.
- It accepts only loopback `Host` headers plus `--host` / `--allowed-host`, which blocks DNS rebinding.
- CORS is off unless you pass `--cors-origin`.
- `--token` (or `CODE_INTEL_TOKEN`) requires a bearer token on every request.
- The graph is opened read-only.
- The `cypher` tool accepts only reading clauses: no `LOAD FROM`, `COPY`, `CALL`, writes or extensions.

## Quick start

### Prerequisites

- Python 3.11+
- Git
- (Optional) A sibling TypeScript repo if you want FE parsing

### Installation

```bash
git clone https://github.com/anantduggal/code-intel.git
cd code-intel
pip install -e .            # core: build, serve, structural MCP tools, BM25 search
```

Vendor integrations are optional extras; the core install needs no account or API key:

```bash
pip install -e '.[embeddings]'   # hybrid search with Gemini embeddings (google-genai)
pip install -e '.[synthesis]'    # `code-intel synthesize` with Claude (anthropic)
pip install -e '.[intent]'       # intent + feature vector store (pinecone), Notion enrichment
pip install -e '.[all]'          # everything above
```

### Build a graph

```bash
# Python-only repo
code-intel build --repo /path/to/backend --verbose

# Python + TypeScript (cross-stack)
code-intel build --repo /path/to/backend --frontend /path/to/frontend --verbose

# Incremental rebuild (uses last manifest under .code-intel/)
code-intel build --repo /path/to/backend --frontend /path/to/frontend --incremental

# Full build with intent enrichment (commits, PRs, Linear, Notion)
code-intel build --repo /path/to/backend --enrich --verbose
```

### Docker

```bash
# Build the image
docker build --target builder -t code-intel:builder .

# Build the graph from a mounted repo (writes to a volume)
docker run --rm \
  -v /path/to/repo:/repo \
  -v code-intel-data:/data \
  code-intel:builder \
  build --repo /repo --db /data/graph.db --verbose

# Cross-stack variant
docker run --rm \
  -v /path/to/backend:/repo \
  -v /path/to/frontend:/frontend:ro \
  -v code-intel-data:/data \
  code-intel:builder \
  build --repo /repo --frontend /frontend --db /data/graph.db --verbose
```

### Connect your coding agent

```bash
code-intel build --repo . --db .code-intel/graph.db
code-intel setup            # Claude Code, Codex and Cursor; --agents claude to pick, --dry-run to preview
```

`setup` registers the stdio MCP server in `.mcp.json`, `.codex/config.toml` (Codex reads it for trusted projects)
and `.cursor/mcp.json`. It also writes a short managed block of trigger rules into `CLAUDE.md`, `AGENTS.md` and
`.cursor/rules/code-intel.mdc`, saying when to call which tool instead of grepping. Only the managed parts are ever
rewritten, so re-running is safe, and `code-intel setup --remove` takes it all out.

### Start the MCP server

```bash
# HTTP transport on localhost (see "Shared MCP server via ngrok" for sharing it safely)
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
code-intel explore --port 8765
# Opens http://localhost:8765 — WebGL visualization of the cross-stack graph
```

### Generate feature documentation

```bash
pip install -e '.[synthesis]'
export ANTHROPIC_API_KEY=sk-ant-...
code-intel synthesize --db .code-intel/graph.db --recent
```

### Generate module docs (no LLM)

`code-intel docs` turns the graph into a Markdown docs tree for the indexed repo: an `index.md` (module map,
entry points, most-called symbols, third-party imports, communities) and one page per module (folder of source
files). Each page covers:
- purpose (the package docstring);
- files with their summaries;
- entry points (routes, CLI commands) and public API;
- key types and most-called functions;
- a Mermaid call map, and calls in and out by module;
- tests that reach the module, plus public callables no test reaches;
- dead code with reasons, and change coupling;
- owners and recent commits.

Every line is copied from the code or computed from the graph, with `path:line` citations, and the output is
deterministic, so a CI job regenerates it only when the code changed.

```bash
code-intel build --repo ../click --db ../click/.code-intel/graph.db
code-intel docs --repo ../click --out /tmp/click-docs     # 13 pages in ~1 s
```

A `docs.json` next to the pages lists every fact they state. `eval/docs_facts.py` grades those facts against
oracles that do not come from the graph:
- cited lines against the source;
- quoted docstrings via `ast`;
- file counts via `git ls-files`;
- call-map edges via Jedi (`--jedi`);
- the test-reach estimate via coverage.py (`--coverage`).

On click 8.1.7 and code-intel itself, every checked citation, docstring, count and edge holds. The test-reach
estimate scores recall 0.98 and precision 0.86 against click's own suite under coverage.py:

```bash
python eval/docs_facts.py --docs /tmp/click-docs --src ../click --db ../click/.code-intel/graph.db --jedi \
    --coverage click-cov.json     # coverage json, after: coverage run --source=src/click -m pytest tests
```

Options: `--module PATH` (repeatable), `--include-tests`, `--no-git` (no owners or history), `--json` (list of
pages written).

## CLI reference

| Command | Description |
|---------|-------------|
| `code-intel build` | Build the knowledge graph from a repository (supports `--frontend`, `--incremental`) |
| `code-intel docs` | Write extractive Markdown docs for the indexed repo: one page per module plus an index |
| `code-intel serve` | Start the MCP server over HTTP |
| `code-intel explore` | Launch the interactive graph explorer |
| `code-intel synthesize` | Generate feature documentation from changes |
| `code-intel backfill-features` | Rebuild Pinecone + JSON index from existing markdown |

### `code-intel build`

```
Options:
  --repo PATH            Repository root (default: .)
  --frontend PATH        Path to a sibling frontend (TS/TSX) repository. Empty = skip TS parsing.
  --db PATH              KuzuDB output path (default: .code-intel/graph.db)
  --verbose              Show progress for each pipeline stage
  --enrich               Run Notion + Linear enrichment after build
  --full-enrichment      Force complete re-enrichment (ignore incremental state)
  --incremental          Use the last manifest to rebuild only changed files
```

## Pipeline stages

The `build` command runs these sequential stages. Each enriches the in-memory graph before flushing to KuzuDB. TS stages run only when `--frontend` is set.

| # | Stage | Output | Description |
|---|-------|--------|-------------|
| 1 | `file_walker` | File, Folder nodes | Filesystem traversal (Python) |
| 2 | `parser` | Function, Class, Method, Constant nodes | tree-sitter Python AST |
| 3 | `import_resolver` | IMPORTS edges | Python import resolution (optimized) |
| 4 | `call_tracer` | CALLS edges | 4-tier call resolution with confidence |
| 5 | `entry_points` | Endpoint, Workflow, Activity nodes | FastAPI, Flask, Temporal, Ray Serve |
| 6 | `heritage` | EXTENDS, IMPLEMENTS edges | Class inheritance + protocols |
| 7 | `type_analyzer` | USES_TYPE edges | Type annotation deps |
| 8 | `ts_file_walker` | File nodes (ts/tsx) | pnpm-workspace + package discovery |
| 9 | `ts_parser` | Function, Class, Method, Component, Hook, Interface, TypeAlias, Enum nodes | tree-sitter TypeScript AST + JSX |
| 10 | `ts_import_resolver` | IMPORTS edges (ts) | Path alias, relative, and cross-package imports |
| 11 | `feature_flag_detector` | FeatureFlag nodes, GATES + SAME_FLAG edges | FE flag config → FE + BE usage |
| 12 | `api_client_mapper` | APICall nodes, CALLS_ENDPOINT edges | FE API calls → BE endpoints |
| 13 | `community` | Community nodes, MEMBER_OF edges | Leiden clustering on call graph |
| 14 | `process_detector` | Process nodes, STEP_IN_PROCESS edges | Execution flow detection |
| 15 | `dead_code` | `dead_status` metadata | 6-pass reachability (Python + TS) |
| 16 | `coupling` | COUPLED_WITH edges | Git co-change analysis |
| 17 | `validation` | (warnings) | Dangling edges, duplicate IDs, broken scope |
| 18 | `bulk_load` / `delta_load` | KuzuDB | Flush full graph or apply GraphDelta |
| 19 | `bm25_index` | JSON index | BM25 keyword index |
| 20 | `embeddings` | Vector index | Semantic embeddings (optional) |
| 21 | `fingerprint` | manifest.json | File hashes + repo SHAs for next incremental run |

### Call resolution tiers

| Tier | Confidence | Method |
|------|-----------|--------|
| 1 | 1.0 | Direct import + local call (same file) |
| 2 | 1.0 | Module-level call via import |
| 3 | 0.8 | Qualified module call |
| 4 | 0.5 | Global fuzzy match (filtered by builtin blocklist) |

### TS import resolution tiers

| Tier | Confidence | Method |
|------|-----------|--------|
| 1 | 0.95 | Exact symbol match via direct import |
| 2 | 0.75 | Package-level match via bare import (`@scope/pkg`) |
| 3 | 0.50 | Fuzzy / re-export chain match |

## Intent pipeline — the "why" layer

The structural pipeline tells you **what** the code does. The intent pipeline tells you **why**. When you run `code-intel build --enrich`, it captures developer intent from five sources:

| # | Source | Extractor | Captures |
|---|--------|-----------|----------|
| 1 | Git commits | `commit_extractor` | Messages mapped to changed symbols |
| 2 | Pull requests | `pr_enricher` | PR descriptions + substantive review comments (via `gh` CLI) |
| 3 | Code comments | `comment_extractor` | TODO / FIXME / HACK / NOTE |
| 4 | Linear issues | `linear_enricher` | Issue titles, descriptions, comments (3-tier linking) |
| 5 | Notion docs | `notion_enricher` | Design documents discovered by searching Linear issue titles |

### Linear linking (3-tier)

| Tier | Confidence | Method |
|------|-----------|--------|
| 1a | High | Linear attachment lookup (PR URL → issue) |
| 1b | High | PR body scan for `linear.app` URLs or `ENG-123` patterns |
| 1c | High | Branch name prefix (`ENG-123-feature-name`) |
| 2 | Medium | Semantic search of Linear issues using PR title |
| 3 | None | No match |

### Provenance chain

```
Code Symbol
  └── changed in Commit abc123
        └── part of PR #42
              └── implements Linear ENG-123
                    └── designed in Notion doc "Auth Architecture"
```

`.code-intel/.enrichment_state.json` tracks state so subsequent runs only process new PRs and commits. Use `--full-enrichment` to force a rebuild.

## Self-healing via GitHub Actions

`.github/workflows/rebuild-graph.yml` triggers on every push to `main`, rebuilds the graph (incrementally when possible), re-runs enrichment, regenerates feature docs for recent changes, and commits the artifacts back.

Required secrets: `ANTHROPIC_API_KEY`. Optional: `PINECONE_API_KEY`, `LINEAR_API_KEY`, `NOTION_TOKEN`, `GCP_CREDENTIALS_JSON`.

## Knowledge graph schema

### Node types

| Kind | Description | Example ID |
|------|-------------|------------|
| `File` | Source file (Python or TS/TSX) | `backend/api/handlers.py:handlers:File` |
| `Folder` | Directory | `backend/api:api:Folder` |
| `Function` | Top-level function | `backend/api/handlers.py:handle_request:Function` |
| `Class` | Class definition | `backend/models/user.py:UserModel:Class` |
| `Method` | Class method | `backend/models/user.py:UserModel.validate:Method` |
| `Constant` | Module-level constant | `backend/config.py:MAX_RETRIES:Constant` |
| `Component` | React component (TS/TSX) | `frontend/pages/Editor.tsx:EditorPage:Component` |
| `Hook` | React hook (TS/TSX) | `frontend/hooks/useAuth.ts:useAuth:Hook` |
| `Interface` | TypeScript interface | `frontend/types.ts:InvoiceProps:Interface` |
| `TypeAlias` | TypeScript type alias | `frontend/types.ts:InvoiceID:TypeAlias` |
| `Enum` | TypeScript / Python enum | `backend/constants.py:InvoiceStatus:Enum` |
| `ExternalModule` | Third-party import | `ext:requests:ExternalModule` |
| `Endpoint` | HTTP route | `endpoint:POST:/api/v1/users` |
| `Workflow` | Temporal workflow | `workflow:data_processing` |
| `Activity` | Temporal activity | `activity:send_email` |
| `FeatureFlag` | Feature flag | `flag:dark-mode:FeatureFlag` |
| `APICall` | FE call site pointing at a BE endpoint | `frontend/api/modules/invoice.ts:createInvoice:APICall` |
| `Community` | Detected cluster | `community:3:Community` |
| `Process` | Execution flow | `process:user_signup:Process` |

### Edge types

| Type | Description |
|------|-------------|
| `CONTAINS` | Directory contains file |
| `DEFINES` | File defines symbol |
| `IMPORTS` | File imports from file (Python + TS) |
| `CALLS` | Function calls function (with confidence) |
| `EXTENDS` | Class inherits from class |
| `IMPLEMENTS` | Class implements protocol / TS interface |
| `USES_TYPE` | Symbol uses type in annotations |
| `USES_HOOK` | Component uses React hook |
| `RENDERS` | Component renders component (JSX tree) |
| `GATES` | FeatureFlag gates a symbol |
| `SAME_FLAG` | Two nodes reference the same flag across repos |
| `CALLS_ENDPOINT` | APICall → BE Endpoint |
| `MEMBER_OF` | Symbol belongs to community |
| `STEP_IN_PROCESS` | Symbol is a step in an execution flow |
| `COUPLED_WITH` | Files always change together in git history |
| `ROUTES_TO` | Endpoint routes to handler function |

## MCP server

The default surface is five tools, so an agent loads about 1.1k tokens of tool definitions rather than about 4k.
Each core tool takes a symbol name or an id. Each answers in plain text, or fails with `isError` and a `status`:
`not_found`, `ambiguous_id` (with `candidates`), `index_missing`, `rejected`, `bad_input` or `bad_ref`.

| Tool | Description |
|------|-------------|
| `search` | Where is X defined or handled? Exact names first, then literal strings, then BM25 (and semantic, when built) |
| `callers` | Who calls X? Direct callers with file:line |
| `context` | Tell me about X: signature, docstring, callers, callees (`include` for more) |
| `impact` | What breaks if I change X? Ranked production callers by file, plus the tests to run |
| `cypher` | Any other question about the graph: read-only Cypher (MATCH ... RETURN only) |

More tools are opt-in. Set `CODE_INTEL_TOOLS=all`, or name some, e.g. `CODE_INTEL_TOOLS=core,dead_code,coupling`.
These keep the optional `scope` parameter (`fe` / `be` / `cross` / null).

| Tool | Description |
|------|-------------|
| `query` | Search with scope, mode and hints (the pre-diet search tool) |
| `diff_impact` | Combined diff-level impact: merged + deduped + capped results for a commit range |
| `detect_changes` | Map a git diff to affected graph nodes |
| `dead_code` | Find unreachable functions / components via 6-pass reachability |
| `coupling` | Find files that always change together |
| `feature_flag` | Look up a flag: definition + gated symbols per repo + FE/BE coverage gap |
| `api_surface` | Bidirectional endpoint ↔ frontend caller lookup with confidence + orphan status |
| `list_features` | Browse the feature doc catalog |
| `feature_context` | Read a full feature document |
| `query_intent` | Search the "why" layer for commits, PRs, issues and docs (needs the `intent` extra and `PINECONE_API_KEY`) |
| `link_doc` | Manually link a design document to code symbols (needs the `intent` extra and `PINECONE_API_KEY`) |
| `query_feature` | Semantic search over synthesized feature documentation (needs the `intent` extra and `PINECONE_API_KEY`) |

Feature docs are generated by the `code-intel synthesize` CLI command, not by an MCP tool.

### Resources

| URI | Description |
|-----|-------------|
| `repo://schema` | Node and edge types with properties and repo partitioning |
| `repo://communities` | Community list with metadata |
| `repo://processes` | Detected execution flows |
| `repo://staleness` | Index freshness status + last manifest diff |
| `repo://context` | Repository overview |

## Graph explorer

React + TypeScript frontend using sigma.js for WebGL graph rendering. Handles 10K+ nodes smoothly with ForceAtlas2 layout.

Features:
- Community overview with meta-graph visualization
- Drill-down into individual communities
- Node detail panel (callers, callees, source code, flags, endpoints)
- Filter by repo scope (fe / be / cross), community, node kind, file prefix, edge type
- BM25 search bar
- Double-click to expand node neighbors

## Dependencies

| Package | Purpose | Required? |
|---------|---------|-----------|
| `kuzu` | Embedded graph database | Yes |
| `tree-sitter` | Incremental AST parsing | Yes |
| `tree-sitter-python` | Python grammar | Yes |
| `tree-sitter-typescript` | TypeScript + TSX grammar | Yes |
| `pandas` | DataFrame-based bulk loading into KuzuDB | Yes |
| `rank-bm25` | BM25 keyword search | Yes |
| `graspologic-native` | Leiden community detection (MIT) | Yes |
| `click` | CLI framework | Yes |
| `fastapi` / `uvicorn` | Explorer REST API + HTTP MCP transport | Yes |
| `mcp[cli]` | Model Context Protocol server | Yes |
| `anthropic` | Claude API client for synthesis | `[synthesis]` |
| `backoff` | Retry with exponential backoff | Yes |
| `httpx` | HTTP client for Linear GraphQL | Yes |
| `pyyaml` | pnpm-workspace.yaml parsing | Yes |
| `pinecone` | Vector store for intent + feature docs | `[intent]` |
| `notion-client` | Notion API for document enrichment | `[intent]` |
| `google-genai` | GCP Gemini embeddings | `[embeddings]` |

Entries marked `[extra]` are optional extras (`pip install 'code-intel[extra]'`, or `[all]`). Without them, and without their keys, the system degrades gracefully: BM25-only search, and the vector-store tools are not registered.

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

## Project structure

```
code_intel/                      # Main package
  cli.py                         # CLI entry point (build, serve, explore, synthesize)
  constants.py                   # Node / edge types, framework patterns
  db.py                          # KuzuDB persistence (+ delta_load, _derive_repo)
  graph.py                       # In-memory graph (+ GraphDelta, diff, pickle)
  models.py                      # Node / Edge dataclasses
  agent/                         # Agent augmentation hooks
  explorer/                      # FastAPI backend + React frontend
    app.py                       # REST API
    frontend/                    # React + TypeScript + sigma.js source
    static/                      # Pre-built frontend assets
  intent/                        # "Why" layer
    store.py                     # Pinecone-backed intent store
    commit_extractor.py
    pr_enricher.py
    comment_extractor.py
    linear_enricher.py
    notion_enricher.py
  mcp/
    server.py                    # MCP server entry point
    scope.py                     # Shared scope utilities (fe / be / cross)
    tools/                       # 16 scoped tools
      context.py  coupling.py  cypher.py  dead_code.py
      detect_changes.py  diff_impact.py  feature_context.py
      feature_flag.py  api_surface.py  impact.py  link_doc.py
      list_features.py  query.py  query_feature.py  query_intent.py
      synthesize.py
  synthesis/                     # Feature doc generation
    assembler.py  synthesizer.py  store.py
  tests/                         # pytest suite (20 files)

pipeline/
  file_walker.py                 # Filesystem traversal (Python)
  parser.py                      # tree-sitter Python parsing
  import_resolver.py             # Python imports (optimized for scale)
  call_tracer.py                 # 4-tier call resolution
  entry_points.py                # FastAPI / Flask / Temporal / Ray Serve
  heritage.py                    # Class inheritance
  type_analyzer.py               # Type annotation dependencies
  ts_file_walker.py              # pnpm workspace + package discovery
  ts_parser.py                   # tree-sitter TS/TSX + JSX classification
  ts_import_resolver.py          # Path alias + cross-package resolution
  feature_flag_detector.py       # FE flag config + FE / BE cross-reference
  api_client_mapper.py           # FE API calls → BE endpoints
  community.py                   # Leiden clustering
  process_detector.py            # Execution flow detection
  dead_code.py                   # 6-pass reachability
  coupling.py                    # Git co-change
  validation.py                  # Post-build graph integrity checks
  fingerprint.py                 # File hashes + build manifest

search/                          # Search engines
  bm25.py                        # BM25 keyword index
  embeddings.py                  # Semantic vector index
  hybrid.py                      # Reciprocal Rank Fusion
  text_repr.py                   # Node → searchable text
  tokenizer.py

.github/workflows/
  rebuild-graph.yml              # Self-healing — rebuild on every push to main
```

## License

MIT
