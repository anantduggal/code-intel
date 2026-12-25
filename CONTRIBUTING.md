# Contributing to code-intel

Thanks for your interest in contributing! This guide will help you get started.

## Development setup

```bash
git clone https://github.com/anantduggal/code-intel.git
cd code-intel
pip install -e ".[dev]"
```

This installs it in development mode. `uv sync --extra dev` does so with uv; then prefix the commands with `uv run`.

Lint, format, types, dogfood and tests:

```bash
ruff check .
ruff format --check .
uvx basedpyright@1.40.2
python eval/dogfood.py --base origin/main
pytest code_intel/tests/
```

- `ruff` is configured in `pyproject.toml` (`[tool.ruff]`), and CI runs the same pinned version. `ruff check --fix .` makes the safe fixes.
  Files listed in `[tool.ruff.format] exclude` predate the formatter.
- `basedpyright` is pyright (basic; strict on core modules) with a baseline of older errors, and fails only on new ones. After a fix,
  commit the smaller `.basedpyright/baseline.json` that it writes.
- `dogfood.py` builds this repository with your change, runs `code-intel check` and lists dead code. With `--base` it also compares an
  incremental update from that ref with the full build; the CI `dogfood` job does this on every PR.
- `pytest code_intel/tests/` runs the test suite serially, `pytest -n 4 code_intel/tests/` in parallel with pytest-xdist; each module stays on one worker.

## Building a graph locally

Python only:

```bash
code-intel build --repo . --verbose
```

With TypeScript / TSX:

```bash
code-intel build --repo . --frontend /path/to/sibling/frontend --verbose
```

Incremental, which reuses the last manifest:

```bash
code-intel build --repo . --incremental
```

Artifacts land under `.code-intel/` (the graph DB, pickle, search indexes, build manifest). Delete the directory for a guaranteed clean slate.

## Project structure

```
code_intel/                      # Main package
  commands.py                    # The code-intel command: a table of its commands, each loaded when it is called
  cli.py                         # build, serve, check, docs and the other commands that need most libraries
  constants.py                   # Node / edge types, framework patterns
  db.py                          # The stored graph (SQLite): write, update, query
  question.py                    # How its file is opened, and a question from outside in a process of its own
  graph.py                       # In-memory graph + GraphDelta + pickle
  models.py                      # Node / Edge dataclasses
  agent/                         # Agent augmentation hooks
  explorer/                      # FastAPI backend + React/TypeScript frontend
  intent/                        # Intent capture (commits, PRs, Linear, Notion)
  mcp/
    server.py                    # MCP server entry point
    scope.py                     # Shared scope utilities (fe / be)
    tools/                       # 16 semantic tools (all scope-aware except sql)
  synthesis/                     # LLM-powered feature doc generation
  tests/                         # pytest suite

pipeline/                        # Code parsing and analysis stages
  file_walker.py                 # Python filesystem traversal
  parser.py                      # tree-sitter Python AST
  import_resolver.py             # Optimized Python import resolution
  call_tracer.py                 # 4-tier call resolution
  entry_points.py                # FastAPI / Flask / Temporal / Ray Serve
  heritage.py                    # Class inheritance / protocols
  type_analyzer.py               # Type annotation dependencies
  ts_file_walker.py              # pnpm workspace + package discovery
  ts_parser.py                   # tree-sitter TypeScript + JSX
  ts_import_resolver.py          # Path alias + cross-package TS imports
  api_client_mapper.py           # FE API calls → BE endpoints
  community.py                   # Leiden clustering
  process_detector.py            # Execution flow detection
  dead_code.py                   # 6-pass reachability
  coupling.py                    # Git co-change analysis
  validation.py                  # Post-build graph integrity checks
  fingerprint.py                 # File hashes + build manifest for incremental runs

search/                          # Hybrid search
  bm25.py                        # rank-bm25 keyword index
  embeddings.py                  # Gemini / local embeddings
  hybrid.py                      # Reciprocal Rank Fusion
  text_repr.py                   # Node → searchable text
  tokenizer.py
```

## How to add a command

Write it as a `@click.command` in the module of its feature, and give it a row in `code_intel/commands.py`: its name, where it is, and
the first sentence of its help. Import heavy libraries inside the function: a question like `code-intel callers` must not wait for them.
`code_intel/tests/test_commands.py` fails for a command without a row, and for a library that `--help` or a question loads.

## How to add a new pipeline stage

1. Create a new file in `pipeline/` following the pattern of existing stages (see `ts_parser.py` or `api_client_mapper.py`).
2. Your function should accept a `KnowledgeGraph` (plus any required paths / state) and return the mutated graph.
3. Add the stage call to the `build` command in `code_intel/cli.py`. Honor `--incremental` if the stage can short-circuit on unchanged inputs.
4. Add any new `NodeKind` or `EdgeType` values to `code_intel/constants.py`.
5. Write tests under `code_intel/tests/`. Integration tests belong in `test_integration_pipeline.py` or a new `test_integration_*.py` that drives a synthetic fixture through the full pipeline.

## How to add a new MCP tool

1. Create a new file in `code_intel/mcp/tools/`.
2. Define a function decorated with `@mcp_server.tool()`.
3. Accept a `scope: ScopeType = None` parameter and use `build_scope_clause` or `filter_results_by_scope` of `code_intel.mcp.scope`, so results are consistent with the rest of the suite.
4. Import and register it in `code_intel/mcp/stdio_server.py`.
5. Add tests under `code_intel/tests/test_<tool_name>_tool.py`. See `test_api_surface_tool.py` for the pattern.

## How to add a new language

Follow the TypeScript pattern in `pipeline/ts_parser.py` and `pipeline/ts_file_walker.py`:

1. Add a tree-sitter grammar dependency to `pyproject.toml`.
2. Create a `<lang>_file_walker.py` that discovers source files in the target layout (workspace file, module roots, etc.).
3. Create a `<lang>_parser.py` that emits nodes using the shared `NodeKind` enum (extend with new kinds if the language has concepts the graph doesn't yet model).
4. Create a `<lang>_import_resolver.py` that produces `IMPORTS` edges, and a call tracer (`pipeline/languages/ts_calls.py`) that
   links each call through what its file declares and imports. A name that leads nowhere gets no link: do not search the
   project for it.
5. Wire the new stages into `build` behind a language-specific CLI flag.
6. Update `_derive_repo` in `code_intel/db.py` if the new language lives in its own sibling repo.

## How to add a framework

Frameworks are plug-ins in `pipeline/frameworks/` (one module per framework; the contract is in
`pipeline/frameworks/base.py`). A plug-in declares routes (`endpoints()` → Endpoint nodes + ROUTES_TO edges) and
what the framework calls on the code's behalf (`alive()` and declarative `alive_decorators`, `alive_bases`,
`alive_functions`, `alive_files` → dead-code roots):

```python
from pipeline.frameworks import AliveBase, BaseFrameworkPlugin

class MyFrameworkPlugin(BaseFrameworkPlugin):
    id = "my-framework"
    languages = frozenset({"python"})
    packages = frozenset({"my_framework"})          # base/name rules run only when the build imports it
    alive_decorators = (("alive_framework", r"@my_framework\.handler"),)
    alive_bases = {"Handler": AliveBase("handler", frozenset({"handle"}))}
```

Register it in `_builtins()` in `pipeline/frameworks/__init__.py`, or ship it out of tree under the
`code_intel.frameworks` entry-point group. A team's own conventions need no code: `.code-intel.toml`
`[dead_code] alive_decorators` / `alive_patterns` and `[[entry_points.decorators]]` (see
`pipeline/frameworks/config_plugin.py`); `[frameworks] enabled` / `disabled` picks plug-ins.

The dead code detector also takes extra classifiers at runtime:

```python
from pipeline.dead_code import detect_dead_code, DEFAULT_CLASSIFIERS

def my_classifier(node, graph):
    for dec in node.decorators or []:
        if "@my_decorator" in dec:
            return "alive_framework: my_decorator"
    return None

detect_dead_code(graph, repo_path, classifiers=DEFAULT_CLASSIFIERS + [my_classifier])
```

## Scope-aware tools

All non-`sql` MCP tools accept an optional `scope` parameter (`"fe"`, `"be"`, or `None`). Honor it by:

1. Importing `build_scope_clause` or `filter_results_by_scope` from `code_intel.mcp.scope`.
2. Appending the scope clause to your query's WHERE, or filtering the list.
3. When `scope is None`, partition your output so the caller sees `## Backend` and `## Frontend` sections.
4. Test what a scope keeps with one case per value, in one test. See `test_scope.py`.

## A new version beside the present one

The tests are small programs. `.github/workflows/gate.yml` holds a candidate beside the present version on real, pinned
projects (`eval/gate/projects.json`), and on kinds of code that most projects do not have (`eval/gate/made.py`): each
command ends, an update is what a whole build is, no link and no line of an answer is gone, nothing is newly said to break,
and seconds and memory stay. The projects are read and never run, and no model is asked. It runs by hand, with two full shas.

What a change takes away on purpose it names itself, in a new file `eval/gate/named/<short-description>.txt`:

```
# impact leaves out lines that only compare the function
starlette | answer | impact * | no more under 'handed_on, NoMatchFound'* | 9
```

That is a row of the run's `all.txt`, with `*` where rows differ, and how many it covers. The number has to be right, so
that nobody waves through what nobody has looked at. An error is never named away. The run keeps both records, to read
again: `python eval/gate/judge.py base.json.gz new.json.gz --all all.txt`.

A fault that the gate let through gets its project or its kind of code there, with the cure.

## Code style

- Python: ruff with 140-char line length, type hints everywhere possible. New files must be `ruff format` clean;
  when you format an old file, delete it from the `[tool.ruff.format] exclude` list.
- TypeScript: strict mode, no `any` where avoidable.
- Prefer docstrings on public functions; keep them terse.
- Keep imports sorted (ruff handles this).
- Errors (decision 0075): a broad `except Exception` re-raises, logs with `logger.exception(...)`, or is marked
  `# noqa: BLE001 - <what is tolerated and what happens instead>` and still logs: the error's message for an expected
  degradation, `exc_info=True` at debug level for a routine miss. Never a silent `pass`/`continue`. Log with `%s`
  arguments, not f-strings. Files listed under `[tool.ruff.lint.per-file-ignores]` predate the rule; fixing one means
  deleting its entry.

## Documentation

The docs site lives in `docs/` and builds with MkDocs Material:

```bash
python tools/docs_gen.py --code-map
pip install -r docs/requirements.txt && mkdocs serve
```

The first line writes the CLI, MCP and language references and the code map from the code.

- Reference pages (`docs/reference/`) and the code map (`docs/code-map/`) are generated at build time and not
  committed. Change the help text or the docstring and they follow.
- Numbers are never typed by hand. `docs/benchmarks.md` and the README's numbers block are written by
  `python eval/doc_numbers.py --write`.
- `code_intel/tests/test_docs_site.py` fails when a page shows a command or flag the CLI lacks, has a broken link,
  or names a nav page that does not exist.
- A design decision is one new file, `docs/decisions/NNNN-slug.md`, numbered from your block. Its row in the
  decisions index and its nav entry are built from the file (`tools/docs_hooks.py`), so add neither by hand.
  `docs/decisions/index.md` says what a record holds.

## Pull requests

1. Fork the repo, create a feature branch from `main`.
2. Keep each PR to one change, with its tests and documentation. Add a changelog entry in
   `changes/<short-description>.md`. Use a new filename. Put the section name from the Unreleased part of
   `CHANGELOG.md` on the first line, then one bullet. Indent continuation lines by two spaces.

   ```markdown
   Fixed

   - Search now finds symbols in a renamed module.
   ```

   Preview with `python3 tools/changelog.py`. Leave `CHANGELOG.md` from "Unreleased" on unchanged. The release script
   runs `python3 tools/changelog.py --apply` in the combined checkout to insert the entries and remove their files.
   If your branch starts from an open pull request, keep its note and add your own. CI checks your branch
   against the nearest open pull request on its first-parent history and validates the combined changelog.

   What stands above "Unreleased" is the short version, for people who do not read the full list. No program writes it: a
   line comes in by hand, with the pull request, beside its entry. Write one only for what a user would tell somebody else:
   something they can do now, or that is much faster, in one or two plain sentences and with the command. Most changes,
   and nearly every fix, have none. It stands under the day on which the change comes to `main`, at most eight a day.
3. Run `ruff check .`, `ruff format --check .` and `pytest -n 4 code_intel/tests/` before pushing.
   A test that starts the `claude` or the `codex` CLI names it: `@pytest.mark.program("codex")`. No other test finds one, and
   where the program is not installed the test is skipped.
4. Open a PR describing what changed and why. Link any issues / design docs.

When your change touches a pipeline stage, include a minimal synthetic fixture in the integration test suite so the behavior is locked in end-to-end.
