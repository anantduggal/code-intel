# code-intel

**A code knowledge graph for coding agents and the people who work with them.** It links functions, classes,
imports, calls, entry points, tests and dead symbols of a repository, each cited to `path:line`; a call that it cannot place is
left out, not guessed. Agents query it over MCP; people read it as generated docs. It reads TypeScript, JavaScript, Python, Go and Rust,
and Java, C, C++ and Kotlin as well (`code-intel languages` lists how deep each goes). It runs locally and needs no account or API key.

## Try it in a minute or two

You need git and [uv](https://docs.astral.sh/uv/getting-started/installation/), which brings the right Python (3.11 to 3.13).

```bash
uv tool install --python 3.13 "git+https://github.com/anantduggal/code-intel"
export PATH="$(uv tool dir --bin):$PATH"
git clone --branch 8.1.8 https://github.com/pallets/click
code-intel build --repo click
```

The `export` line lets this terminal find `code-intel`; `uv tool update-shell` does the same for every new one. The build parses,
resolves and analyses the repository in a few seconds. Now ask who calls a method:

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

These are all five in click's own code. Its tests have six more, where `ctx` is a parameter without a type: a call that
code-intel cannot place is left out, not guessed.

Then give it to your coding agent, and write pages for people:

```bash
code-intel setup --repo click
code-intel docs --repo click --out /tmp/click-docs
```

`docs` writes call maps, tests, dead code and owners into `/tmp/click-docs`. `setup` registers the MCP server for Claude Code, Codex
and Cursor: start the agent in the folder `click`, approve the server `codeintel` when it asks, and say "who calls `Context.invoke`?" or
"what breaks if I change it?". It can now ask `callers` and `impact` instead of grepping.

## What you get

- **A resolved graph:** files, symbols, imports, calls, inheritance, type use, entry points (HTTP routes, CLI
  commands, tasks), communities, execution flows and git co-change. Each call edge records how it was resolved,
  and a call the resolver cannot place is left out rather than guessed.
- **Precise mode:** where only types tell what a call reaches, `build --scip index.scip` adds or corrects calls from what a
  compiler-grade indexer (SCIP) has found. Without `--scip` nothing changes ([Precise mode, with its numbers](docs/precise-mode.md)).
- **MCP tools for agents:** five by default (`search`, `callers`, `impact`, `context`, `sql`), to keep tool
  definitions small. `dead_code`, `diff_impact`, `coupling`, `trace` (call paths from A to B), `span`, `why` (the
  history behind a symbol), `tests_for` (the tests that exercise a symbol or a diff), `overview` (the shape of a
  folder, file or community), `changes` (what changed lately, in and around a symbol, file or folder) and more are
  opt-in (see [MCP server](#mcp-server)).
- **Generated docs, no LLM:** `code-intel docs` writes a page per module. Each page has its purpose, entry points,
  key types, a Mermaid call map, tests, dead code and owners. Its history says why each change was made: the PR,
  the issues and the reason from the commit message, by the same rules as `why`
  ([docs](docs/generated-docs.md#why-the-code-changed)). Every fact is cited and machine-checked
  (`eval/docs_facts.py`).
- **In the terminal:** `code-intel where`, `callers`, `impact`, `dead` and `diff-impact` print the answers the MCP
  tools give, as tables for people ([Ask the graph from the terminal](docs/terminal.md)).
- **On pull requests:** one sticky comment per pull request with what the diff can break, callers outside the diff,
  removed-but-referenced definitions and the tests to run. It comes from a GitHub Action, or locally from
  `code-intel prepush` ([Pull requests](docs/pull-requests.md)).
- **Why it is this way:** `code-intel why <symbol>` cites the history behind a symbol's current lines: the commit
  that introduced them, the commits and PRs that changed them, issue references and the reasons their messages give.
  It reads git history on demand. In a partial clone, git may fetch missing file contents ([Why](docs/why.md)).
- **Code review:** `code-intel review main...HEAD --no-model` builds the graph of both sides of a diff and reports broken calls,
  removed-but-used symbols, API breaks, override drift, logic flips and new dead code, each with `path:line`
  evidence. The same findings appear in the pull-request comment. Without `--no-model` a model reviews the change: Codex, as
  an agent that searches this graph, or Claude over its facts ([Code review](docs/review.md)).
- **Companion files:** before you commit, `code-intel companions` lists up to three tracked files that often change
  with your staged paths or have similar filenames, each shared change with the commit to inspect. Pass paths to ask
  before staging. It needs only local git, no graph ([Companion files](docs/companions.md)).
- **See it:** `code-intel explore` draws the project in the browser: what it is made of, what hangs on what, and in red what can
  break if you change a function, what a diff touches (your uncommitted work, or any ref such as `main...HEAD`), or the dead
  code ([Graph explorer](docs/explorer.md)).
- **Semantic search on your machine:** with an open model, `search` also finds code from a description whose words
  are not in the code. No API key, and no network at build or query time:
  see [Install](#install). The right code is among the first ten answers for 30 of 30 written questions about click (24 without it),
  28 of 30 about rich (24) and 22 of 28 about code-intel (17); its settings were chosen on these questions,
  so expect somewhat less on other code (`eval/retrieval/run.py`; [Local embeddings](docs/local-embeddings.md)).
- **Frameworks:** plug-ins for FastAPI, Flask, Django, Celery, Click/Typer, pytest, Temporal, Ray, Alembic and more,
  and for Express-style routers, NestJS and Next.js in a `--frontend` repository, turn each route into an `Endpoint`
  node linked to its handler, and mark the code a framework calls for you
  (handlers, models, commands, tasks, fixtures) as alive, so it is not reported dead
  ([Frameworks](docs/frameworks.md)).
- **Fresh:** every build publishes a new graph revision atomically. A failed build leaves the last one current, and
  running servers switch to a new revision on their next request, with no restart. `--incremental` rebuilds only
  what changed, and a question does that first when Go, Python, TypeScript or JavaScript has changed, whether you ask on the command line, an agent asks the server, or you use the explorer. `code-intel status` shows how far the graph is behind HEAD, and with `--max-lag` it fails a CI job
  when the graph falls too far behind. `code-intel check` validates graph invariants
  ([Keeping the graph fresh](docs/freshness.md)).
- **General:** a plug-in per language (`code-intel languages` lists them and how deep each goes), `.code-intel.toml` for excludes and
  languages, and an optional frontend repository for cross-stack API calls.

## Numbers

<!-- numbers:start -->
<!-- --8<-- [start:numbers] -->
| | click | rich | code-intel |
|---|---:|---:|---:|
| Full build, wall time | 2.3 s | 4.0 s | 44.1 s |
| Graph size (nodes / edges) | 2,099 / 8,673 | 3,624 / 16,904 | 32,090 / 151,953 |
| CALLS precision, of the links that Jedi could judge | 0.996 | 0.999 | 0.999 |
| impact F1@5 vs Jedi references | 0.739 | 0.789 | 0.670 |
| Symbols that an older build called dead: how many this one does | 1 of 40, and it is dead | none of 40 | – |
| Generated-docs facts verified | 164/164 | 134/134 | 1621/1621 |
<!-- --8<-- [end:numbers] -->

Measured by `python eval/doc_numbers.py` at code-intel `d64cd5047` (with the measuring scripts that came with this page) on Darwin arm64, 10 cores; commands and details in [docs/benchmarks.md](docs/benchmarks.md).
<!-- numbers:end -->

## Install

With [uv](https://docs.astral.sh/uv/getting-started/installation/), which brings the right Python. It puts `code-intel` into a folder of its own programs; if your
terminal does not find it there, `uv tool update-shell` puts that folder on the path of every new terminal:

```bash
uv tool install --python 3.13 "git+https://github.com/anantduggal/code-intel"
```

That is the core: build, docs, serve and every structural tool. Or with semantic search on your machine. The first build after it takes longer, because every symbol is embedded once:

```bash
uv tool install --force --python 3.13 --with 'fastembed>=0.10,<0.11' "git+https://github.com/anantduggal/code-intel"
code-intel models pull
```

With pip, in an environment of its own, under Python 3.11 to 3.13: `python3 -m venv .venv && .venv/bin/pip install "git+https://github.com/anantduggal/code-intel"`, then
`.venv/bin/code-intel` in place of `code-intel`. Agents run `code-intel` by its name, so start them with that environment active.

Extras are optional and the core needs none of them: `embeddings` (semantic search with Gemini instead, which needs a
cloud key), `synthesis` (LLM feature docs), `intent` (commits, PRs, issues and design docs as a "why" layer), `all`.
From a checkout: `pip install -e '.[dev]'`.
Docker: `docker build --target builder -t code-intel:builder .`.

## Use it from an agent

In your repository:

```bash
code-intel setup
```

That is for Claude Code, Codex and Cursor; `--agents claude` picks one, and `--dry-run` shows first what it would write.

`setup` registers the stdio MCP server in `.mcp.json`, `.codex/config.toml` (Codex reads it for trusted projects)
and `.cursor/mcp.json`. It also writes a short managed block into `CLAUDE.md`, `AGENTS.md` and `.cursor/rules/code-intel.mdc`, which
points the agent to the server instead of grep. When to call which tool, the server says itself, in the words of the version that is
installed; for an agent that does not see them, `code-intel rules` prints the same. Only the managed parts are ever
rewritten, so re-running is safe, and `code-intel setup --remove` takes it all out. Where `.claude`, `.codex` or
`.cursor` is a link to another folder, the entry is written there.

Any other MCP client can start the same server: give it the `command` and the `args` that `setup` has written into `.mcp.json`,
with the full path of the graph after `--db`. Keep its name, `codeintel`: the review's agents look for its tools under it.
Over HTTP, `code-intel serve` binds localhost and opens the graph read-only, and
`--token` requires a bearer token.

## MCP server

The default surface is six tools, so an agent loads about 500 tokens of tool definitions rather than about 5,400 for all of them.
Each core tool takes a symbol name or an id. Each answers in plain text, or fails with `isError` and a `status`:
`not_found`, `ambiguous_id` (with `candidates`), `index_missing`, `rejected`, `bad_input` or `bad_ref`.

| Tool | Description |
|------|-------------|
| `search` | Where is X defined or handled? Exact names first, then literal strings, then BM25 (and semantic, with [local embeddings](docs/local-embeddings.md)). A pasted issue, traceback or long question works too ([docs](docs/issue-search.md)) |
| `explain` | How does X work? In your own words ("messages and bells"): the way through it in one answer, function by function, with the code |
| `callers` | Who calls X? Every direct user that the graph has, with its line of code, and every other line in the files that names X: no text search is needed after it |
| `context` | Tell me about X, or X, Y, Z: the code as the file is now, callers, callees (`include` for more) |
| `impact` | What breaks if I change X? Ranked production callers by file, plus the tests to run |
| `sql` | Any other question about the graph: one read-only SELECT |

More tools are opt-in. Set `CODE_INTEL_TOOLS=all`, or name some, e.g. `CODE_INTEL_TOOLS=core,dead_code,coupling`.
These keep the optional `scope` parameter (`fe` / `be` / null).

| Tool | Description |
|------|-------------|
| `query` | Search with scope, mode and hints (the pre-diet search tool) |
| `diff_impact` | Combined diff-level impact: merged + deduped + capped results for a commit range |
| `detect_changes` | Map a git diff to affected graph nodes |
| `dead_code` | What can I delete, and why is it safe? Confirmed-dead symbols grouped by file, each with the evidence for the verdict ([docs](docs/dead-code.md)) |
| `coupling` | Find files that always change together |
| `api_surface` | Which frontend calls reach a route, which match none, and which routes no call reaches. ([docs](docs/frameworks.md#api-calls-across-the-stack)) |
| `trace` | How does A reach B? Call paths between two symbols, shortest first, with path:line per hop ([docs](docs/trace.md)) |
| `span` | Which code emits this trace span? Emitting symbol, callers and tests ([docs](docs/span.md)) |
| `why` | Why is this code like this? The commits, PRs, issues and stated reasons behind a symbol's current lines, from local git history ([docs](docs/why.md)) |
| `overview` | What is this part of the codebase? A folder's, file's or community's entry points, hubs, dependencies both ways and packages, counted from the graph ([docs](docs/overview.md)) |
| `changes` | What changed in and around a symbol, a file or a folder since a date or a ref: the commits (PRs and reasons), the symbols changed with lines added and removed, and a symbol's callers and callees that changed too ([docs](docs/changes.md)) |
| `tests_for` | Which tests exercise this? The tests that reach a symbol, a file or a diff, closest first, with the pytest / go test / cargo test command that runs them, in JavaScript and TypeScript the project's own ([docs](docs/tests-for.md)) |
| `review_skills` | Which review skills apply to this change? The skills whose triggers fire on a ref, with where and why, one line each ([docs](docs/review.md)) |
| `review_skill` | What does a review skill check? One skill's checks and the views it reads ([docs](docs/review.md)) |
| `review_view` | What does a view show for this symbol? One view of one symbol of the change, by the review's fact ids ([docs](docs/review.md)) |
| `list_features` | Browse the feature doc catalog |
| `feature_context` | Read a full feature document |
| `query_intent` | Search the "why" layer for commits, PRs, issues and docs (needs the `intent` extra and `PINECONE_API_KEY`) |
| `link_doc` | Manually link a design document to code symbols (needs the `intent` extra and `PINECONE_API_KEY`) |
| `query_feature` | Semantic search over synthesized feature documentation (needs the `intent` extra and `PINECONE_API_KEY`) |

Feature docs are generated by the `code-intel synthesize` CLI command, not by an MCP tool.

The docs site's MCP tool reference, generated from the server by `tools/docs_gen.py`, lists every tool with its
parameters. [Serving the graph](docs/serving.md) covers HTTP and sharing with a team.

## Documentation

The docs site is built from [`docs/`](docs/) by `mkdocs build` (see [`docs/requirements.txt`](docs/requirements.txt)):
- [Quickstart](docs/quickstart.md) and [Concepts](docs/concepts.md): nodes, edges, resolution tiers, freshness.
- [Generated docs](docs/generated-docs.md) and [Configuration](docs/configuration.md).
- [Terminal commands](docs/terminal.md), [pull requests](docs/pull-requests.md), [code review](docs/review.md),
  [why a symbol is the way it is](docs/why.md), [the tests for a symbol](docs/tests-for.md), [dead code](docs/dead-code.md)
  and the [graph explorer](docs/explorer.md).
- [Searching with an issue or a long question](docs/issue-search.md) and
  [semantic search with local embeddings](docs/local-embeddings.md).
- [Precise mode](docs/precise-mode.md): a SCIP index's calls laid over the graph (`build --scip`).
- [Frameworks and API calls](docs/frameworks.md), the [intent layer](docs/intent.md), [serving](docs/serving.md)
  and [pointing the server at a graph](docs/serve-config.md).
- [Architecture](docs/architecture.md) and [Benchmarks](docs/benchmarks.md).
- The CLI, MCP tool and language references, generated from the code by `tools/docs_gen.py`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Run the tests with `uv run --extra dev python -m pytest -q code_intel/tests`.
[CHANGELOG.md](CHANGELOG.md) lists what changed.

## License

[MIT + NO CLAUDE (MITNC-1.0)](LICENSE): free for everyone except Anthropic. You can use code-intel with any agent you
like, Claude Code included. What was published before this change stays under MIT.
