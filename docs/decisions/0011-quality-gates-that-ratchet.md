# 0011. Quality gates that ratchet: lint, format, types and a dogfood build in CI

**Status:** Accepted (the `lint`, `types` and `dogfood` CI jobs; `[tool.ruff]` and `[tool.basedpyright]` in
`pyproject.toml`).

## Context

CI ran only the test suite. On `eb38e40`, before the gates:
- `ruff check --statistics .`, run with this change's `pyproject.toml`, found 95 findings under 25 rules;
- `basedpyright` (1.40.2, this change's config, no baseline) found 175 errors in 182 files;
- one test assertion could never fail (RUF040, one of the 95);
- code-intel had never been built on its own repository in CI, so a broken `build`, `check` or incremental update on
  real code would go unseen.

The suite took 111 s serially (`eb38e40`, 867 tests, `pytest -q code_intel/tests`, one run) and used 69 s of CPU,
so most of the wall clock was spent waiting, not computing.

Fixing everything at once was not an option. Formatting every file rewrites 6,016 lines in 98 files (`eb38e40`,
`ruff format --diff . | grep -c '^[+-][^+-]'` at line length 140). Many open branches are editing those lines, and
every one of them would then rebase onto a conflict.

## Decision

- **Lint:** `ruff check` with E W F I UP B C4 PIE RUF, zero findings, in CI and in pytest (`test_lint.py`), so a local
  run catches what the merge gate would.
- **Format, as a ratchet:** `ruff format --check` covers every file except the list in `[tool.ruff.format] exclude`,
  which holds the files that predate the formatter. New files must be formatted. The list only shrinks: a file is
  removed from it when someone formats it.
- **Types, as a ratchet:** basedpyright, which is pyright plus a committed baseline (`.basedpyright/baseline.json`).
  Basic mode everywhere, strict on the core data modules (`models.py`, `constants.py`, `graph.py`, `graph_diff.py`,
  `symbol_table.py`). CI fails only on errors that are not in the baseline and never writes the baseline.
- **Dogfood:** `eval/dogfood.py` builds this repository and runs `code-intel check`, which fails on any violation. On a
  pull request it also updates the base branch's graph incrementally to the head and compares Layer 1 with a full
  build. That comparison and the dead-code list are reported, not enforced.
- **Parallel tests:** pytest-xdist with `--dist loadfile`, so each module runs on one worker and module-scoped fixtures
  are built once.
- **Pinned tools:** ruff is pinned in the dev extra and in CI (`ruff==0.14.14`, `uvx ruff@0.14.14`), and basedpyright
  in CI (`uvx basedpyright@1.40.2`). `test_workflows.py` checks that the two ruff pins match and that basedpyright is
  pinned, so a new release cannot fail a branch that did not change.

## Alternatives

- **Format and fix everything now:** puts a conflicting rebase on every open branch, for no change in behaviour.
- **Plain pyright with a home-made baseline script:** more code to keep. basedpyright keys baseline entries on file,
  rule and column range, not line numbers, so an edit elsewhere in a file does not trip it.
- **ruff defaults (E4, E7, E9, F) only:** miss the bug-shaped rules. RUF040 found the test assertion that could never
  fail (its message was the literal `True`). B023 flags closures that read a loop variable, and B007 flags unused loop
  names; both point at code worth a second look.
- **Enforce the dogfood incremental comparison now:** it would fail on a known gap. Incremental builds diff commits
  only, so uncommitted edits are invisible to them. It can be enforced once that gap is fixed (`--strict-incremental`).
- **`--dist load` (xdist's default):** spreads one module's tests over every worker, so each worker rebuilds the
  module's fixtures. The incremental replay alone takes about 15 s to set up.

## Evidence

- Suite wall clock on one machine: serial 111.0 s (`eb38e40`, 867 tests, one run, 1-minute load 23-31). With `-n 4`,
  two runs: 27.9 s (the same 867 tests, load 15-19) and 41.2 s (870 tests on this branch, load 20-21). CPU time is
  unchanged (69.4 s serial; 68.9 s and 73.6 s with `-n 4`), so the speed-up is parallelism, not load. The floor is
  the single-module incremental replay.
- No behaviour change, checked rather than assumed: click (`934813e`), rich (`43d3b04`) and code-intel itself are
  built with the code before and after each lint batch, and `python -m code_intel.graph_diff BEFORE AFTER --attrs`
  reports IDENTICAL every time (node fields, edge confidence and metadata included).
- `eval/dogfood.py` found a real bug on its first run (`python eval/dogfood.py --base eb38e40`, run on this branch
  with its dead-code deletions not yet committed). Layer 1 of the incremental update differed from the full build by
  4 stale nodes (3 functions, 1 constant): the deleted symbols stayed in the graph because the edits were not
  committed.
- While this change waited in the merge queue, each batch that merged ahead of it (#14 onward) needed a small fix-up under
  the same rules, and none changed behaviour. One example was B007 in the Rust plug-in: two unused loop names were renamed with
  a leading underscore after checking that each later loop binds the name again.

## Consequences

- A branch with lint errors fails pytest. The fix is one command, `uv run ruff check --fix .`, after a one-time
  `uv sync --extra dev`.
- Adding a rule, or raising a module from basic to strict, means fixing or baselining its findings in the same change.
- The format list and the type baseline only shrink. Growing either one is visible in review, as a `pyproject.toml`
  or `baseline.json` diff.
- The types job runs only in CI (about 20 s) and is not part of pytest, so a local `pytest` run does not catch new type
  errors. Run `uvx basedpyright@1.40.2` before pushing.
- The full `ruff format .` sweep is still owed. It is cheapest when few branches are open.
