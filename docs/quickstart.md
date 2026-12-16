# Quickstart

Two minutes, no account or API key. You need Python 3.11+ and git.

## 1. Install

```bash
pip install "git+https://github.com/anantduggal/code-intel"
code-intel --help
```

## 2. Build the graph of a repository

Any Python, TypeScript/JavaScript or Go repository works. Here, click:

```bash
git clone --depth 1 --branch 8.1.8 https://github.com/pallets/click
code-intel build --repo click --db click/.code-intel/graph.db
```

The build parses every tracked source file, resolves imports and calls, finds entry points, dead code,
communities and co-change coupling. It writes everything under `click/.code-intel/`. Click takes a few seconds;
[Benchmarks](benchmarks.md) has measured times.

## 3. Read the generated docs

```bash
code-intel docs --repo click --out /tmp/click-docs
```

Open `/tmp/click-docs/index.md`: a module map, entry points, the most-called symbols, and one page per module
with call maps, tests, dead code and owners. See [Generated docs](generated-docs.md).

## 4. Give it to your coding agent

Register the MCP server with Claude Code (or any MCP client) over stdio:

```bash
claude mcp add code-intel -- python -m code_intel.mcp.server --db "$PWD/click/.code-intel/graph.db"
```

Or serve it over HTTP on localhost:

```bash
code-intel serve --db click/.code-intel/graph.db --port 8765
```

The agent now has `query`, `context`, `impact`, `diff_impact`, `dead_code` and the other
[MCP tools](reference/mcp-tools.md).

## 5. Keep it fresh

```bash
code-intel build --repo click --db click/.code-intel/graph.db --incremental
```

`--incremental` re-parses only the files changed since the last build, and falls back to a full build when it
cannot do that safely.

## Next

- [Concepts](concepts.md): what the graph holds and how far to trust each edge.
- [Configuration](configuration.md): `.code-intel.toml`, excludes, languages.
- [CLI reference](reference/cli.md).
