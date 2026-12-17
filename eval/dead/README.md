# eval/dead: independent oracles for the dead-code finder

code-intel's dead-code verdicts used to be graded on hand-labelled samples of *its own flags*. That measures
precision on what it already says, and nothing about what it misses. After the false-positive fixes it flags almost
nothing (click: 3 confirmed-dead constants, 0 visible in the MCP tool), so precision 1.00 on that sample is hollow.
These oracles grade every tool the same way, without code-intel's graph:

| oracle | measures | how |
|---|---|---|
| **deletion** (`deletion.py`) | precision of a tool's flags | delete the symbol in a temp worktree → compile → pyflakes → import every package module → run the tests (all of them for click / rich / flask; the test modules naming the symbol or its module for Django / code-intel) → scan every other occurrence of the name (`git grep -w`, classified with `ast` / `tokenize`; attribute reads resolved with Jedi) |
| **planted** (`planted.py`) | recall by shape | inject dead code into a worktree (11 shapes, ≥ 5 each, ≥ 55 per repo), plus alive "trap" controls (registry decorators, module-level f-string reads, closure registrations, getattr / dict dispatch) that must NOT be flagged |
| **git-history** (`history.py`) | real recall | commits where maintainers removed a function / class / constant whose callers were already gone at the parent (strict grep at the parent + compile + import), then every tool runs on the parent |
| calibration (`calibrate.py`) | the deletion oracle itself | agreement with the two-labeller hand labels in `eval/labels/` (kappa 1.00) |

The rule throughout: **never grade with code-intel's own graph.** Jedi is used only as secondary evidence (to resolve
attribute reads), as ADR 0007 allows.

## Deletion-oracle verdicts (the first that applies)
- `alive`: a check failed after the deletion (compile, a new pyflakes "undefined name", a new import failure, a new
  test failure outside tests-only uses), or a static use exists: an import of the name, a Jedi-resolved attribute
  read, a call through a same-named method of an in-repo base or subclass (dispatch), packaging config, or a
  registering decorator (`@cli.command()`, `@app.route(...)`, `@register_x(...)`).
- `test_only`: only tests break or use it. Deleting it breaks the tests, so it is NOT dead. It is its own category.
- `unused_export`: a library's public API (the `eval/labels/README.md` definition) with no in-repo use. It is NOT
  dead; it is its own category.
- `unsure`: nothing failed, but one of these holds:
  - the name appears as a string, in config or in a doctest;
  - it appears as an attribute read that Jedi cannot resolve, or as more than 40 attribute reads;
  - the method overrides a method of an external base (`textwrap.TextWrapper`, `io.RawIOBase`);
  - it is a file-protocol method of a file-like class;
  - it has an unknown decorator.
- `dead`: nothing failed and nothing else names it. Comments, docs and changelogs don't count as names.

**Precision** = dead / graded (strict: unsure counts as not dead; this is the figure the bar uses). Lenient =
dead / (graded − unsure), printed beside it. When a tool flags more than 50 symbols, a seeded random 50 are graded
(seed 20261216). Verdicts are cached per repo in `work/deletion/<repo>.jsonl` and shared by every tool's sample.

**Recall** (planted / history) = cases whose key the tool flags in its *confirmed* tier. "Any tier" (confirmed or
possibly dead) is reported beside it. For code-intel the confirmed tier here is `dead_status: "dead"`, so it covers
both of the tool's listed tiers: Confirmed dead, where nothing refers to the symbol, and Unreachable, where only dead
code does ([ADR 0072](../../docs/decisions/0072-dead-code-tiers.md)). Test-only plants count as found only in a test-only category. Unused-export
and unused-import plants are reported as their own strata.

**F1** = 2PR / (P + R), with P strict, per recall oracle.

## Fixtures (pinned)
| repo | tag | sha | type |
|---|---|---|---|
| pallets/click | 8.1.8 | 934813e | library (the hand labels' pin) |
| Textualize/rich | v13.9.4 | 43d3b04 | library |
| django/django | 5.1.4 | 2d4add1 | library |
| pallets/flask | 3.1.0 | ab81496 | library (history oracle) |
| code-intel | main | 81a8c9a | application |

## Tools under test
| name | what |
|---|---|
| `code-intel-base` | code-intel at d5d1d2c (before the dead-code false-positive work) |
| `code-intel-main` | code-intel at 81a8c9a, frozen so the pre-registered baseline does not move |
| `code-intel-now` | code-intel at the current main: `tools/main-now`, a worktree moved to origin/main; its cache is keyed by that commit (last run: 8d34098) |
| `code-intel-proto8` | 81a8c9a plus the call-graph resolver prototypes (protos 1-8 + value references): "the call graph after the resolver work lands". It splits call-graph recall from classification. |
| `code-intel` | this working tree: the change under test |
| `vulture-60`, `vulture-100` | vulture 2.16 at `--min-confidence 60` / `100`, run on the whole repo (tests included, as its users run it) |

## Run
```bash
# one-time layout under $DEAD_EVAL_HOME (default: three levels above this file): ext/<repo> checkouts,
# venvs/<repo> test environments (pytest 8.3.4), venvs/oracle (vulture, jedi, pyflakes), tools/<arm> code-intel copies
cd code-intel
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.calibrate --repo click     # oracle vs hand labels
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.baseline grade --repo click # flags + deletion verdicts
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.planted run --repo click
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.history mine --repo click && ... evaluate
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.baseline table
```
Long runs go under `taskpolicy -c background`, with thread caps of 2.

## A public labelled benchmark: skylos-groundtruth
`groundtruth.py` scores code-intel against Skylos, vulture and ruff on the labelled Python rounds of
github.com/duriantaco/skylos-groundtruth, pinned at eb3f447. Only its labels and its matching rule are used, for
evaluation; nothing from it enters code-intel. Its module docstring covers:
- the matching rule;
- the arms;
- the split, which was fixed before any run: DEV = py-2026-12 and -r2, HELD-OUT = -r3 and -r4;
- the paired bootstrap.

`validate` comes first. It rescores the benchmark's published raw outputs and must reproduce its published scores.

Two code-intel arms are scored. `code-intel` is the confirmed tier. `code-intel+unreachable` reads the same graph
with the unreachable tier added. Before 2026-12-16 they were named `ci-lane` and `ci-lane+unreachable`; runs cached
under those names are still read, and `--tools` still accepts them.

```bash
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth fetch-bench --slug duriantaco/skylos-groundtruth
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth validate
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth fetch --round dev
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth run --round dev --tools skylos,vulture-60,ruff,code-intel,code-intel+unreachable
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth score --split dev
PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth compare --split dev --a code-intel --b skylos
```

`score` and `compare` use the labels as published. `--overlay <dir>` scores a secondary label set instead: a directory
of `<round>.json` label corrections. `score --published` adds the benchmark's own published scores of the competitors.

## Results (2026-12-16; click 8.1.8, rich 13.9.4)
The `code-intel` rows are the change that added this directory. Precision: the deletion oracle on every confirmed flag, or a seeded
50. Planted: 54 dead plants per repo. History: 10 (click) and 12 (rich) maintainer deletions. The "possibly" column is
the hidden tier (its precision bar is 0.60).

| repo | tool | confirmed flagged | precision strict (n) | planted recall | history recall (n) | pooled recall (pool) | F1 planted / history | possibly tier: flagged, precision |
|---|---|---|---|---|---|---|---|---|
| click | code-intel-base | 409 | 0.02 (50) | 0.83 | 0.90 (10) | 0.50 (6) | 0.04 / 0.04 | 10, 0.00 (10) |
| click | code-intel-main | 3 | 1.00 (3) | 0.72 | 0.70 (10) | 0.50 (6) | 0.84 / 0.82 | 51, 0.00 (50) |
| click | code-intel-proto8 | 3 | 1.00 (3) | 0.72 | 0.70 (10) | 0.50 (6) | 0.84 / 0.82 | 36, 0.00 (36) |
| click | code-intel | 3 | 1.00 (3) | 0.83 | 0.90 (10) | 0.50 (6) | 0.91 / 0.95 | — |
| click | vulture-60 | 94 | 0.08 (50) | 0.83 | 0.80 (10) | 1.00 (6) | 0.15 / 0.14 | — |
| click | vulture-100 | 0 | — (0) | 0.00 | 0.00 (10) | 0.00 (6) | — / — | — |
| rich | code-intel-base | 663 | 0.02 (50) | 0.83 | 1.00 (12) | 0.62 (8) | 0.04 / 0.04 | 99, 0.00 (50) |
| rich | code-intel-main | 3 | 1.00 (3) | 0.72 | 0.83 (12) | 0.38 (8) | 0.84 / 0.91 | 39, 0.05 (39) |
| rich | code-intel-proto8 | 3 | 1.00 (3) | 0.72 | 0.83 (12) | 0.38 (8) | 0.84 / 0.91 | 30, 0.07 (30) |
| rich | code-intel | 4 | 1.00 (4) | 0.83 | 1.00 (12) | 0.50 (8) | 0.91 / 1.00 | 4, 0.00 (4) |
| rich | vulture-60 | 81 | 0.12 (50) | 0.83 | 0.83 (12) | 0.75 (8) | 0.21 / 0.21 | — |
| rich | vulture-100 | 0 | — (0) | 0.00 | 0.00 (12) | 0.00 (8) | — / — | — |

What the numbers say:
- **main is precise because it flags almost nothing.** It flags 3 symbols per repo, and its possibly tier is 0.00-0.05
  precise.
- **The branch keeps that precision and recovers recall.** Planted recall goes from 0.72 to 0.83, and history from
  0.70 / 0.83 to 0.90 / 1.00.
- **Planted misses** are nested defs (not modelled yet) and `_UPPER` constants.
- **Pooled recall is below vulture's** (0.50 against 1.00 and 0.75). vulture also finds module-level variables that
  code-intel does not model: ctypes handles and example-script variables.

### Alive controls (planted, 18 per repo)
Each control is live code that no call in the repo reaches. There are 3 of each shape: a registering decorator, a
constant read only in an f-string, getattr with a computed name, a closure registration, dict dispatch, and a
framework hook. The framework hooks are Flask / pluggy / Django / Celery / FastAPI handlers in a new private module;
the frameworks are not installed. A control the confirmed tier flags is a false positive. The rows are for click and
rich; on code-intel, code-intel-base and code-intel-main flag 2/3 framework hooks (17/18 and 11/18).
code-intel-now has the framework
plug-ins: they cover all but the pluggy marker bound to a custom name, the same on all three repos.

| tool | registry decorator | f-string read | getattr prefix | closure registration | dict dispatch | framework hook | flagged |
|---|---|---|---|---|---|---|---|
| code-intel-base | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 18/18 |
| code-intel-main | 3/3 | 3/3 | 3/3 | 0/3 | 0/3 | 3/3 | 12/18 |
| code-intel-now (8d34098) | 3/3 | 3/3 | 3/3 | 0/3 | 0/3 | 1/3 | 10/18 |
| code-intel | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 | 0/18 |
| vulture-60 | 3/3 | 0/3 | 3/3 | 1/3 | 0/3 | 3/3 | 10/18 |

Dead-plant recall stayed at 0.83 when the controls went to 0 (code-intel-main and code-intel-now: 0.72).
