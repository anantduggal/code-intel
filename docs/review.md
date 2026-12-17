# Code review with the graph (`code-intel review`)

`code-intel review` reviews a change with the code graph. It builds the graph of both sides of the diff in memory
(cached by git tree) and compares them, so every finding is a fact about the code with `path:line` evidence,
including the call sites in files the change never touched. It needs no graph database: it reads both commits from
git.

```
$ code-intel review main...HEAD          # what the PR shows; also A..B, A (vs the working tree), or nothing
✖ ERROR   broken-call               src/click/_base_utils.py:7  (confidence 0.95)
    9 call(s) of `_split_opt` no longer match its signature
    `_split_opt` takes `(opt, sep)` (was `(opt)`); 9 call site(s) would raise TypeError, 9 in files this change does not touch.
      - src/click/core.py:1395: missing required argument 'sep'  [outside diff]
          prefix, name = _split_opt(name)
      …
    fix: Update the call sites listed, or give the new parameter a default so existing calls keep working.
    tests: tests/test_options.py::test_spec

✖ ERROR   removed-still-referenced  src/click/_compat.py:491  (confidence 0.95)
    `strip_ansi` was renamed to `remove_ansi` but 26 reference(s) still use `strip_ansi`
```

Ranges: `A...B` (from the merge base, what a pull request shows), `A..B`, `A` (the working tree against A,
untracked files included), or nothing (uncommitted changes against `HEAD`). Output: `--format text|markdown|json`
(`json` is the `code-intel.review/1` report), `--fail-on error|warning|never`, `--min-severity`, `--max-findings`,
`--out`.

The same findings appear in the pull-request report. `code-intel pr` (the comment) and `code-intel prepush` (the
comment's report, read locally) run the checks by default; `--no-checks` turns them off.

## Rules

| Rule | Catches | Graph facts used |
|------|---------|------------------|
| `broken-call` | a call that no longer binds to the signature it calls (missing, extra or unknown arguments; constructors too) | CALLS edges with call lines, stored parameter lists, Python's binding rules |
| `removed-still-referenced` | a removed, renamed or moved symbol that imports, calls or subclasses still use | base-graph references mapped through the exact diff line map, re-checked against the head graph |
| `public-api-break` | a public symbol removed or changed incompatibly (lost default, new required parameter, reordered parameters) | dead-code public-API and `__all__` roots |
| `override-drift` | a method whose signature changed while its overrides or base did not; an override renamed or removed so that it silently stops overriding | EXTENDS chains, external bases |
| `untested-hub-change` | a symbol in the top decile of fan-in changed and code-intel's [test selection](tests-for.md) finds no test for it. A note, not a warning: a test can still run code in ways no static link shows (a CLI runner, dynamic dispatch) | the test selection: call paths, fixtures, class heritage, imports, test names |
| `logic-flip` | an inverted condition (`not`, `==`/`!=`, `<`/`>=`, `and`/`or`) in a function with callers, with no test change | diff hunks, fan-in, tests |
| `undoes-recent-fix` | lines the change rewrites or removes were last written by a code fix (its subject says fix, bug, crash, regression...; not docs, tests, lint or typing) less than a year before the change. The comment names the fix commit, its reason and its tests | `git blame` of the base side past formatting commits (the `description-why` blame), commit dates |
| `test-regression` (`--run-tests`) | a test code-intel selects for the change passes at the base and fails at the head (error), or a test the change adds fails (warning); the finding quotes the failure and names the changed symbol the test reaches. Opt-in: it runs the repository's tests with `--test-python` (default: code-intel's interpreter) | the test selection, pytest at both commits |
| `new-dead-code` | new code nothing reaches, or code whose last caller this change removed | dead-code analysis on both sides |

Severity says what happens if the change merges as it is. **error**: it fails at import or call time. **warning**:
behaviour changes for callers, or a public API breaks. **info**: a note (suspected dead code, an override renamed
together with its base). Signature checks cover Python; the reference and dead-code checks work for every indexed
language.

## Where the findings show up

- **`code-intel review`**: the findings, worst first, then the blast radius (changed symbols by callers) and the
  tests that reach the change.
- **Pull-request comment** (`code-intel pr`, `code-intel prepush --markdown`): a "Graph checks" table (errors and
  warnings) above the dependency sections. A removed definition the checks already report is not listed twice.
- **Terminal** (`code-intel prepush`): the findings first, then the dependency tables.
- **JSON**: `code-intel review --format json` is the full report (`findings[]`, `changed_symbols[]`, `units[]`,
  `tests_to_run`, `stats`). `code-intel pr --json` / `prepush --json` add `findings[]`, `checks` (schema, verdict,
  counts, `tests_to_run`, seconds) and `counts.check_errors` / `counts.check_warnings` to the diff report. Each
  finding has a stable `id`, `rule`, `severity`, `confidence`, an anchor `path:line` on the changed side when one
  exists, `evidence[]` (with `path:line`, the code on the line, the graph fact and whether the site is in the diff),
  `suggestion` and `tests`.
- **Gate**: `--fail-on error` (or `warning`) exits 1 when a finding has that severity or worse, so a pre-push hook
  or CI job can stop a change that breaks its callers.

If the checks cannot run (a tree git cannot read, say), the report says so in `checks.error` and is otherwise
unchanged.

## Description vs diff

A reviewer reads the description first and the diff through it, so a wrong description does harm. "Refactor, no
behaviour change" makes a reviewer skim a diff that may break nine callers. The checks read the claims in the
description and check each one against the diff and both graphs:

| Rule | Fires when |
|------|------------|
| `description-contradiction` | the description says "no behaviour change", "refactor", "non-breaking", "docs only", "tests only" or "does not change X", and the graph checks or the syntax trees say otherwise (error when a call now fails) |
| `description-unclaimed-change` | a change with callers outside the diff, public reach or hub fan-in is never named, by symbol, class, file or module (a warning when that change also has a graph finding) |
| `description-claim-unmet` | "rename A to B" or "remove X", and the diff does not do it |
| `description-tests` | "adds tests" with no test file in the diff; a named test that does not exist, or that reaches none of the changed code |
| `description-why` | lines this change removes were added by a commit that gave a reason (a fix, a workaround, `#123`), and the description does not address it. The lines come from `git blame` on the base, and the commit message is read as [`code-intel why`](why.md) reads it: issue references, the sentence that states the reason (quoted), and formatter or typo commits skipped. Blame looks past a commit that only reformats, and past the shas in `.git-blame-ignore-revs`, to the commit that wrote the line; the evidence names the formatting commits it looked past |

Each finding quotes the sentence it comes from. Claims are read with patterns, not a model, so a reader can see why
a finding fired. Fenced code, HTML comments (an unfilled template) and quoted replies are ignored. A conventional-commit
title (`refactor:`, `docs:`, `test:`) counts as a weaker claim. The coverage side is lenient on purpose: any word
of the text that equals a symbol's name, its class or its file stem counts as naming it.

Where the description comes from:
- `code-intel pr`: the pull request's title and body, from the GitHub event; without an event, the commit messages
  of the range.
- `code-intel prepush --description FILE`, or, with `--committed`, the commit messages of the branch.
- `code-intel review --description FILE` (or `-` for stdin).
- Uncommitted work has no description, so plain `code-intel review` and `code-intel prepush` skip these checks.

The JSON report lists the claims it read under `description`.

## The repository's own rules

Maintainers write their review policy down: `AGENTS.md`, `CLAUDE.md`, `rule.md` / `rules.md`, `.cursorrules`,
`.cursor/rules/`, `rules/*.md`, `CONTRIBUTING`, `.github/copilot-instructions.md`, `.github/instructions/` and the
pull-request template. `code_intel.qa.rules.rule_files` reads them from the **base** side of the change (a change
cannot rewrite the rules it is judged by), straight from git, so a `.github/` folder that `export-ignore` keeps out
of a source archive still counts. Each file comes with its sha256, so a reviewer run can record exactly which rules
it was given.

Most of that text needs a reader. Three requirements are common and can be checked against the diff, and
`code-intel review --rules` notes the ones a code change does not meet, in one `repo-rule-unmet` note (info) that
quotes the sentence and file that ask for it:

| Requirement | The rules say, for example | Not met when |
|---|---|---|
| tests | "Add tests that fail without the change" | the change edits code and adds or changes no test file |
| changelog | "Add an entry in CHANGES.rst" | the change edits code and no changelog or news file |
| versionchanged | "Add `.. versionchanged::` entries" | a public function is added or its parameters change, and no added line says `versionadded` / `versionchanged` |

It is a note on process, not a bug finding, so it is off by default.

## Review with agents

`code-intel setup --review` installs a review skill and five read-only reviewer agents into the repository's
`.claude/` folder, next to what `code-intel setup` writes. Every reviewer starts from the graph facts instead of
grepping:
- `review-area` reviews one group of changed symbols that call each other, in depth;
- `review-lens` looks across the whole change through one lens: consumers, contracts, state, failure or tests;
- `review-owner` reviews as the maintainers would, and reads `code-intel why` for the reasons a changed hub or
  public symbol is the way it is;
- `review-premortem` writes the three most likely incidents after merge;
- `review-crosscheck` verifies every finding against the code before it is reported.

```bash
code-intel setup --review                    # install or update; files without the pack's marker are never touched
code-intel setup --review --dry-run          # show what would change
code-intel setup --review --remove           # remove the pack's files
code-intel review main...HEAD --context      # the packet the reviewers read: per changed symbol, the signature
                                             # before and after, callers (marked outside the diff), tests, hunk
```

An optional model pass looks for what the graph cannot see, such as a wrong value, a swapped argument of the same
type, or a branch that now does the wrong thing:

```bash
pip install 'code-intel[synthesis]'          # and set ANTHROPIC_API_KEY
code-intel review main...HEAD --llm
```

The model gets the diff, the graph findings and the graph context. Each model finding is kept only when its
`path:line` is in changed code, inside a changed symbol, or on a site the graph cited. Kept findings have rule `llm`
and a lower confidence than firm graph evidence. Without the extra or the key, the review still runs and prints a
warning that says why the model pass did not run.

### Facts a model review cites

The JSON report's `facts[]` lists, for each changed symbol, the places a reviewer should open, and gives each one an
id the review can cite:
- `caller:path:line`: a call site, to depth 2, outside test code. Depth 1 comes before depth 2, and sites outside the
  diff come first; the 15 nearest are listed per symbol;
- `test:<test id>`: a test code-intel's selection finds (the 5 closest);
- `result:path::name`: with `--run-tests`, a changed function that returned something else on an input the tests gave
  it at both sides.

`proof` is true only where code-intel proved it: a call that no longer binds, or a test that passed at the base and
fails (or cannot import) at the head. With `--run-tests` the head runs first. On a repository of more than 5,000
tracked files where no selected test runs at the head, the base is skipped, and a note starting `TESTS DID NOT RUN`
quotes the error. See [ADR 0097](decisions/0097-review-facts-a-model-cites.md).

## How well it works

`eval/review/` measures the checks on public repositories in two ways:
- it seeds one known breaking edit at a time into a real commit (a signature change, a deleted function, a rename,
  an inverted condition, an unreachable helper) and counts how many the checks catch;
- it counts the false alarms on the last 30 merged commits.

`eval/review/describe_bench.py` checks the same seeded edits against an honest description, a lying one ("no
behaviour change") and one that omits the edit, and checks the last merged commits against their own messages.
The method and commands are in `eval/review/README.md`.

## Why it works this way

- [0030](decisions/0030-review-on-two-snapshots.md): the review compares two in-memory snapshots through an exact
  line map, and binds calls with the language's rules instead of counting arguments.
- [0031](decisions/0031-description-claims-by-pattern.md): the description is read with patterns, strict on
  contradictions and lenient on omissions.
- [0032](decisions/0032-model-findings-kept-where-the-graph-can-place-them.md): a model's finding is kept only
  where the graph can place it.
