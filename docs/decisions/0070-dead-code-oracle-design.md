# 0070. How the dead-code oracles decide, and why

**Status:** Accepted. Extends [0007](0007-dead-code-bars-and-the-deletion-oracle.md): how the oracles it requires
decide a verdict.

## Context

[0007](0007-dead-code-bars-and-the-deletion-oracle.md) fixed the bars and said "grade by deletion, planting and git
history", but not how a deletion is judged. The judgement decides every precision number, so the choices below are
recorded with what forced each one. Most were forced by **calibration**: the oracle was run on the 142 hand-labelled
rows of click and rich (`eval/labels/`, two blind labellers, kappa 1.00), and every row where the oracle said "dead"
but a human had found a use became a rule.

## Decision

1. **Dynamic checks, then a static scan, and both must pass for "dead".**
   - Delete, compile, pyflakes, import the affected modules, then run the tests.
   - "Tests pass" alone calls an untested-but-called helper dead, so every other occurrence of the name is also
     classified with `ast` / `tokenize`: an import, an attribute read, a string, config, docs, a comment.
   - A static use outside tests is "alive" without running the deletion; this skips ~90 % of the cost on alive symbols.
2. **Jedi only as secondary evidence.** It resolves attribute reads (`x.name`) to a definition. It never decides
   "dead" on its own, and an attribute read it cannot resolve makes the verdict "unsure". code-intel's own graph is
   never consulted (0007).
3. **"unsure" is a verdict, and it counts as NOT dead in the headline.** A name in a string, a data file, a doctest,
   an override of an external base, or a protocol hook is evidence of a possible dynamic use, not proof. The strict
   precision (unsure = not dead) is the bar's number; the lenient one (unsure left out) is printed beside it.
4. **Things the language or a framework calls by name are not dead, even when nothing in the repo names them.** Each
   rule came from a calibration row where a human found the use and the first oracle missed it:
   - dunders (`__subclasshook__`: ABCMeta calls it for `isinstance`);
   - duck-typed protocol hooks (`_repr_mimebundle_`: IPython);
   - file-protocol methods of file-like classes (`seekable`: `io.TextIOWrapper` calls it);
   - overrides of external bases (`textwrap.TextWrapper._handle_long_word`);
   - registering decorators (`@cli.command()`, `@app.route`, `@register_x(...)`);
   - module-level names in files a framework reads (Sphinx `docs/conf.py`, settings, `conftest.py`);
   - benchmarks that asv discovers by name prefix under its `benchmark_dir` (rich's `*Suite` classes).
   A word hit in a data file counts only as a quoted value, a dotted-path tail or a key; a bare word match let one
   JSON results file mark 40 rich symbols "unsure" by accident.
5. **Library public API with no in-repo use is `unused_export`, not dead.** It uses the labels' public-API
   definition, so the oracle and the hand labels agree on what "public" means.
6. **Targeted tests where the suite is slow.** Click and flask run the whole suite. Rich, Django and code-intel run
   the test files that name the symbol or its module, because a full run per symbol costs 20-60 s under background
   QoS. The import check covers the module and its textual importers, and the static scan covers what the tests
   miss.
7. **Pooled recall beside planted and history recall.** Every symbol some tool flagged and the oracle graded dead
   is real dead code (the TREC pooling idea). Each tool's share of the pool measures recall on real code, as a
   lower bound.

## Alternatives

- **Tests only.** This is the plainest reading of 0007's "run the tests". It calls every untested helper dead. Click's examples are
  never imported by its tests, so all of them would be "dead".
- **Count "unsure" as dead, or drop it.** Counting it as dead inflates precision with exactly the cases where
  dynamic use is likely. Dropping it hides how often the oracle cannot tell. Printing strict and lenient keeps
  both visible.
- **Jedi as the oracle.** It is a resolver with its own blind spots, and grading code-intel's resolver against
  another resolver measures agreement, not truth.

## Evidence

- **Calibration** (`python -m eval.dead.calibrate --repo click|rich`; `work/results/calibrate-<repo>.json`):

  | repo | rows | oracle dead, human alive (before → after the rules) | human dead found | agree |
  |---|---|---|---|---|
  | click 8.1.8 | 48 | 3 → 0 | 3 / 3 | 42 |
  | rich 13.9.4 | 94 | 3 → 0 (then 8 → 0 once the data-file rule was made strict) | 3 / 3 | 90 |

  The rest are conservative: the oracle says unsure or unused_export where a human said alive.
- **Baseline table:** `python -m eval.dead.baseline table`.

## Consequences

- A new false "dead" verdict found in use becomes a calibration row and a rule, never a silent edit.
- The oracle is Python-only. Rust (`cargo check` after a deletion) and TS (knip, `tsc --noUnusedLocals`) are
  separate arms with their own compilers as truth.
