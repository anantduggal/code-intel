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
| Purpose | the package docstring (`__init__.py`, `doc.go`, a leading `/** */` in `index.ts`), else the docstring of the module's most-used file, else the first prose paragraph of the folder's README, quoted with its source |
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
| Owners and recent changes | the most active authors (weighted toward the last six months), the commit that added the module, and the latest changes with their PR, issues and stated reason ([below](#why-the-code-changed)) |

`index.md` maps the whole repository: a module map (Mermaid), the module table, entry points, the most-called
symbols, imports from outside the repository and the largest communities.

## Why the code changed

A commit subject says what changed. The reason is usually in the body, which a list of subjects leaves out. So a
page's history gives each of its latest changes a **Why** column, read from the commit message. It uses the rules
of [`code-intel why`](why.md), imported rather than copied, so a page and that tool agree on every commit:

- the PR: the "(#N)" at the end of a squash-merge subject, else the pull-request merge on the first-parent line
  that brought the commit in (for example "Merge pull request #N"), found by `why`'s merge rule;
- issue references the message gives (`Fixes #12`, `gh-34`, an issue URL);
- the first sentence of the message that states a reason, a constraint or a decision ("because", "so that",
  "must not", "otherwise", "regression", ...). A subject alone is not repeated as its own reason;
- mechanical commits (formatting, lint, typo and whitespace passes) are left out of the list.

On code-intel's own `code_intel/synthesis` page:

```markdown
Introduced in `d6442e3c0` on 2026-03-05: Initial open-source release.

| Commit | Date | Subject | Why |
|---|---|---|---|
| `f4cde70ca` | 2026-12-16 | feat(docs): a summarizer hook for module pages that never churns or wipes a summary | And CI runs without a key must not delete the summaries a keyed run wrote. |
| `92946913f` | 2026-12-16 | feat(docs): `code-intel docs --dry-run / --check`; docs.json stays put when no page… | Full regeneration cannot miss such a page. |
```

How much the column says depends on how a project writes its commits. On code-intel, 58 of the 90 listed changes
state a reason, and none has a PR number, because its history is linear. On click 8.1.7, 1 of 57 states a reason
and 21 have a PR, from their merge commits.

The pages read the latest 5,000 commits that change documented code. Commits that change only other files do not
count, so a README edit, or a commit of the generated pages themselves, never pushes an older change off a page.

The "Introduced in" line is written only when the history was read back to the first commit. In a shallow clone
(`git clone --depth`, a CI default) or with more commits to documented code than that limit, the oldest commit read
did not add the module, so the page says nothing rather than something false.

For one symbol rather than a whole module, `code-intel why <symbol>` follows its current lines through blame and
`git log -L`.

## Options

| Option | Effect |
|---|---|
| `--module PATH` | only that folder and its subfolders (repeatable) |
| `--include-tests` | also write pages for test folders |
| `--no-git` | leave out owners and recent changes |
| `--frontend PATH` | for a graph built with the deprecated `--frontend`: that repository, for its docstrings and history |
| `--dry-run` | list the pages that would be added, changed or removed; write nothing |
| `--check` | the same, and exit 1 when the pages on disk are out of date (for CI) |
| `--json` | print the result as JSON: every page, plus `added`, `changed`, `removed` and `unchanged` |

Every page is regenerated in memory on each run, and only the pages that differ are written. A rerun on an
unchanged repo writes nothing. That includes `docs.json`, whose `commit` moves only when a page or a fact moves.
So a CI job can regenerate the docs on every merge and commit only when they changed, and `--dry-run` on a pull
request lists exactly the pages its merge will change:

```bash
code-intel docs --repo . --out docs/code-intel --dry-run
```

With `--check` in place of `--dry-run` it exits with 1 if the committed pages are stale:

```bash
code-intel docs --repo . --out docs/code-intel --check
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
| a quoted docstring or README paragraph | Python's `ast` reads the same docstring from the file; a README's paragraph is in its text |
| a module's file count | `git ls-files`, counting the languages a build of the checkout parses (TypeScript and JavaScript only in a `--frontend` repository) |
| a commit in a module's history | git: the commit changed a file now in that folder, its message holds the quoted reason, and (for "Introduced in") no earlier commit changed the folder's files |
| a call-map edge | the graph holds it, and Jedi resolves the call site to the same callee (`--jedi`) |
| test reach | coverage.py on the subject's own test suite (`--coverage`) |

```bash
python eval/docs_facts.py --docs docs/code-intel --src . --db .code-intel/graph.db --jedi
```

[Benchmarks](benchmarks.md) has the current results on public repositories. The history facts need full clones,
and the benchmark subjects are shallow, so they were measured separately. All verified:
- code-intel at 90a57f2: 114 of 114;
- click 8.1.7, a full clone of 1,520 commits: 69 of 69.

```bash
code-intel build --repo click --db click.db
code-intel docs --repo click --db click.db --out docs-click
python eval/docs_facts.py --docs docs-click --src click
```

### Test reach is an estimate

"Reached from tests" follows resolved calls from every test file. It also counts:
- the methods of each class the tests reach, and of its bases;
- overrides of each method reached (virtual dispatch);
- top-level functions and classes with a unique name that a test file mentions.

Tests often call the public API through the package (`pkg.func(...)`), a call the static graph cannot always
bind. Read the "no test reaches" list as a list of candidates to check, not a coverage report.
