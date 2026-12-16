# Generated docs

`code-intel docs` writes a Markdown docs tree for an indexed repository, straight from its graph. No LLM writes it.
Every sentence is copied from the code (docstrings) or computed from the graph, with a `path:line` citation you
can click through.

```bash
code-intel build --repo . && code-intel docs --repo . --out docs/code-intel
```

The [code map of code-intel itself](code-map/index.md) on this site is this command's output.

## What a module page holds

A module is a folder of source files. Each page has:

| Section | From |
|---|---|
| Purpose | the package docstring (`__init__.py`, `doc.go`, a leading `/** */` in `index.ts`), else the docstring of the module's most-used file, quoted with its source |
| At a glance | file, line and symbol counts; calls in and out; test reach; dead and suspected counts |
| Files | each file's line count, symbol count and docstring summary |
| Entry points | HTTP routes (`ROUTES_TO`) and symbols kept alive by a framework decorator (CLI commands, tasks, handlers) |
| Public API | symbols exported by the package |
| Key types | classes ranked by how many symbols outside them call, subclass or annotate with them |
| Most-called functions | callers, and how many of those are in other modules |
| Call map | a Mermaid flowchart of the module's most connected symbols, grouped by file, plus the busiest links to other modules |
| Dependencies | modules it calls and is called from (linked), and packages it imports from outside the repository |
| Tests | test files that call into it, and public callables no test reaches |
| Dead code | dead and suspected symbols, with the reason |
| Change coupling | file pairs that change together in git history |
| Owners and recent changes | the most active authors (weighted toward the last six months) and the latest commits |

`index.md` maps the whole repository: a module map (Mermaid), the module table, entry points, the most-called
symbols, imports from outside the repository and the largest communities.

## Options

| Option | Effect |
|---|---|
| `--module PATH` | only that folder and its subfolders (repeatable) |
| `--include-tests` | also write pages for test folders |
| `--no-git` | leave out owners and recent changes |
| `--frontend PATH` | the frontend repository mounted at `frontend/`, for its docstrings and history |
| `--dry-run` | list the pages that would be added, changed or removed; write nothing |
| `--check` | the same, and exit 1 when the pages on disk are out of date (for CI) |
| `--json` | print the result as JSON: every page, plus `added`, `changed`, `removed` and `unchanged` |

Every page is regenerated in memory on each run, and only the pages that differ are written. A rerun on an
unchanged repo writes nothing. That includes `docs.json`, whose `commit` moves only when a page or a fact moves.
So a CI job can regenerate the docs on every merge and commit only when they changed, and `--dry-run` on a pull
request lists exactly the pages its merge will change:

```bash
code-intel docs --repo . --out docs/code-intel --dry-run
code-intel docs --repo . --out docs/code-intel --check    # exit 1 if the committed pages are stale
```

The output is deterministic for a given commit:
- there are no timestamps;
- git recency is measured from the commit's own date;
- pages that a previous run wrote and this run no longer generates are deleted;
- other files in the output folder are never touched.

[Decision 0008](decisions/0008-deterministic-outputs.md) explains why.

Regenerating everything, instead of only the modules a diff touched, is deliberate. A page cites its callers and
callees, so a change in one module can make a page elsewhere wrong: remove a call, and the caller's page is stale.
Full regeneration cannot miss such a page. It reads the graph the build already wrote, and parses nothing again. [Decision 0013](decisions/0013-generated-docs-regenerate-fully.md)
has the alternatives and the evidence.

Languages whose calls are not traced yet (`calls_traced: false`, [decision 0006](decisions/0006-calls-traced-below-l3.md))
get no test reach, call map or dead code on their pages. Their public API comes from the plug-in's visibility.

## How accurate it is

Next to the pages, `docs.json` lists every fact they state: each cited symbol and line, each quoted docstring, each
count and each call drawn in a call map. `eval/docs_facts.py` checks those facts against oracles that are
independent of the graph:

| Fact | Oracle |
|---|---|
| a symbol at `path:line` | the checkout: the file exists and a definition of that name starts there |
| a quoted docstring | Python's `ast` reads the same text from the file |
| a module's file count | `git ls-files` |
| a call-map edge | the graph holds it, and Jedi resolves the call site to the same callee (`--jedi`) |
| test reach | coverage.py on the subject's own test suite (`--coverage`) |

```bash
python eval/docs_facts.py --docs docs/code-intel --src . --db .code-intel/graph.db --jedi
```

[Benchmarks](benchmarks.md) has the current results on public repositories.

### Test reach is an estimate

"Reached from tests" follows resolved calls from every test file. It also counts:
- the methods of each class the tests reach, and of its bases;
- overrides of each method reached (virtual dispatch);
- top-level functions and classes with a unique name that a test file mentions.

Tests often call the public API through the package (`pkg.func(...)`), a call the static graph cannot always
bind. Read the "no test reaches" list as a list of candidates to check, not a coverage report.
