# Contributing to code-intel

Thanks for your interest in contributing! This guide will help you get started.

## Development Setup

```bash
# Clone the repository
git clone https://github.com/anantduggal/code-intel.git
cd code-intel

# Install in development mode
pip install -e ".[dev]"

# Run linting
ruff check .
ruff format --check .
```

## Project Structure

```
code_intel/          # Main package
  cli.py             # Click CLI entry point (build, serve, explore, synthesize)
  config.py          # Centralized configuration with env var overrides
  constants.py       # Node/edge types, framework patterns, builtin blocklist
  db.py              # KuzuDB persistence layer
  graph.py           # In-memory knowledge graph accumulator
  models.py          # Node and Edge dataclasses
  agent/             # Agent augmentation hooks
  explorer/          # FastAPI backend + React/TypeScript frontend
  intent/            # Intent capture (commits, PRs, Notion, Linear)
  mcp/               # MCP server with 14+ semantic tools
  synthesis/         # LLM-powered feature documentation generation

pipeline/            # Code parsing and analysis stages
  file_walker.py     # Filesystem traversal -> File/Folder nodes
  parser.py          # tree-sitter AST -> Function/Class/Method nodes
  import_resolver.py # Import resolution -> IMPORTS edges
  call_tracer.py     # Call tracing -> CALLS edges (4-tier confidence)
  entry_points.py    # Framework endpoint detection (FastAPI, Flask, Temporal, Ray Serve)
  heritage.py        # Inheritance -> EXTENDS/IMPLEMENTS edges
  type_analyzer.py   # Type annotations -> USES_TYPE edges
  community.py       # Leiden clustering -> Community nodes
  process_detector.py# Execution flow detection -> Process nodes
  dead_code.py       # Reachability analysis with pluggable classifiers
  coupling.py        # Git co-change analysis -> COUPLED_WITH edges

search/              # Hybrid search (BM25 + embeddings)
  bm25.py            # rank-bm25 keyword index
  embeddings.py      # Gemini/local embedding index
  hybrid.py          # Reciprocal Rank Fusion
```

## How to Add a New Pipeline Stage

1. Create a new file in `pipeline/` following the pattern of existing stages
2. Your function should accept a `KnowledgeGraph` and return it (mutated in place)
3. Add the stage call to the `build` command in `code_intel/cli.py`
4. Add any new `NodeKind` or `EdgeType` values to `code_intel/constants.py`

## How to Add a New MCP Tool

1. Create a new file in `code_intel/mcp/tools/`
2. Define a function decorated with `@mcp_server.tool()`
3. Import and register it in `code_intel/mcp/server.py`
4. See existing tools for the response format pattern

## How to Add Framework-Aware Dead Code Patterns

The dead code detector uses pluggable classifiers. To add patterns for your framework:

```python
from code_intel.constants import FRAMEWORK_ALIVE_PATTERNS
import re

# Add to FRAMEWORK_ALIVE_PATTERNS in constants.py:
("alive_framework", re.compile(r"@my_framework\.handler")),

# Or pass custom classifiers at runtime:
from pipeline.dead_code import detect_dead_code

def my_classifier(node, graph):
    if node.decorators:
        for dec in node.decorators:
            if "@my_decorator" in dec:
                return "alive_framework: my_decorator"
    return None

detect_dead_code(graph, repo_path, classifiers=DEFAULT_CLASSIFIERS + [my_classifier])
```

## Code Style

- Python: ruff with 140-char line length, type hints everywhere
- TypeScript: strict mode, no `any` where avoidable
- Prefer docstrings on public functions
- Keep imports sorted (ruff handles this)

## Pull Requests

1. Fork the repository
2. Create a feature branch from `main`
3. Make your changes with clear commit messages
4. Run `ruff check .` and fix any issues
5. Open a PR with a description of what changed and why
