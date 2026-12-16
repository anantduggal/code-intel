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
| `untested-hub-change` | a symbol in the top decile of fan-in changed and no test reaches it | reverse CALLS to tests (4 hops) |
| `logic-flip` | an inverted condition (`not`, `==`/`!=`, `<`/`>=`, `and`/`or`) in a function with callers, with no test change | diff hunks, fan-in, tests |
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

## How well it works

`eval/review/` measures the checks on public repositories in two ways:
- it seeds one known breaking edit at a time into a real commit (a signature change, a deleted function, a rename,
  an inverted condition, an unreachable helper) and counts how many the checks catch;
- it counts the false alarms on the last 30 merged commits.

The method and commands are in `eval/review/README.md`.
