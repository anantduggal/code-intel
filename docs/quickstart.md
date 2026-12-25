# Quickstart

Two minutes, no account or API key. You need git and [uv](https://docs.astral.sh/uv/getting-started/installation/), which brings the
right Python (3.11 to 3.13). Without uv, see [the other ways to install](https://github.com/anantduggal/code-intel#install).

## 1. Install

```bash
uv tool install --python 3.13 "git+https://github.com/anantduggal/code-intel"
export PATH="$(uv tool dir --bin):$PATH"
code-intel --help
```

The `export` line lets this terminal find `code-intel`; `uv tool update-shell` does the same for every new one.

## 2. Build the graph of a repository

Any repository in a supported language works; `code-intel languages` lists them. Here, click:

```bash
git clone --branch 8.1.8 https://github.com/pallets/click
code-intel build --repo click
```

The build parses every tracked source file, resolves imports and calls, finds entry points, dead code,
communities and co-change coupling. It writes everything under `click/.code-intel/`. Click takes a few seconds;
[Benchmarks](benchmarks.md) has measured times.

## 3. Ask it something

```console
$ code-intel callers Context.invoke --repo click
Callers of Method src.click.core:Context.invoke  src/click/core.py:737
5 callers
caller                                 ┃ kind     ┃ where                       ┃ at              ┃ via   ┃ conf
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━
Context.forward                        │ Method   │ src/click/core.py:790       │ 807 (uncertain) │ CALLS │ 0.60
Command.invoke                         │ Method   │ src/click/core.py:1432      │ 1443            │ CALLS │ 0.80
MultiCommand.invoke._process_result    │ Function │ src/click/core.py:1664      │ 1666            │ CALLS │ 0.80
make_pass_decorator.decorator.new_func │ Function │ src/click/decorators.py:76  │ 92              │ CALLS │ 0.80
pass_meta_key.decorator.new_func       │ Function │ src/click/decorators.py:115 │ 118             │ CALLS │ 0.80
```

Each line is a function that calls `Context.invoke`: where it is defined, at which line it calls, and in `conf` how sure the link is
([Concepts](concepts.md)). These are all five in click's own code. Its tests have six more, where `ctx` is a parameter without a
type: a call that code-intel cannot place is left out, not guessed. So search for the name as well before you delete or rename
something. `code-intel impact Context.invoke --repo click`
goes on from there: what breaks if you change it, and which tests to run. [Terminal commands](terminal.md) has the others.

## 4. Give it to your coding agent

```bash
code-intel setup --repo click
```

This registers the MCP server for Claude Code, Codex and Cursor in the folder `click`, and adds a few lines that point the agent to it
(`--dry-run` shows the changes first, `--remove` takes them out). Which tool answers what, the server says itself, so after an upgrade the
agent goes by the new rules without another `setup`. Start your agent in `click`, approve the server `codeintel`
when it asks, and say "who calls `Context.invoke`?".

The agent now has the six core tools: `search`, `explain`, `callers`, `context`, `impact` and `sql`. Set
`CODE_INTEL_TOOLS=core,dead_code,diff_impact` (or `all`) to add opt-in ones; the
[README](https://github.com/anantduggal/code-intel#mcp-server) lists them all.

For a client that speaks HTTP, serve it on localhost instead:

```bash
code-intel serve --repo click --port 8765
```

[Pointing the server at a graph](serve-config.md) has every other way.

## 5. Read the generated docs

```bash
code-intel docs --repo click --out /tmp/click-docs
```

Open `/tmp/click-docs/index.md`: a module map, entry points, the most-called symbols, and one page per module
with call maps, tests, dead code and owners. See [Generated docs](generated-docs.md).

## 6. Keep it fresh

```bash
code-intel build --repo click --incremental
```

`--incremental` reads the files changed since the last build and those that depend on them, and falls back to a full
build when it cannot do that safely.

## Next

- [Concepts](concepts.md): what the graph holds and how far to trust each edge.
- [Configuration](configuration.md): `.code-intel.toml`, excludes, languages.
- `code-intel --help` and `code-intel COMMAND --help`: every command and option.
