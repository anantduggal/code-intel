# 0030. Code review compares two in-memory snapshots, and its findings join the pull-request report

**Status:** Accepted (`f4c2973`: `code-intel review`, and the graph checks in `code-intel pr` / `prepush`).

## Context

The pull-request report lists who depends on what a diff changed, from the graph at the head. Most review
findings, though, are about whether those dependents *still work*:
- a caller that still passes the old arguments;
- an import of a name that was renamed;
- an override that no longer overrides.

Those lines are in files the diff never touches. Answering for them needs both sides of the change. On click,
adding one required parameter to `_split_opt` breaks 9 call sites, all outside the diff. Renaming `strip_ansi`
leaves 26 references.

## Decision

- **Two snapshots, built in memory.** `git archive` exports each side, also what a project keeps from its releases
  (`export-ignore`; missing until December 2026). The normal parse pipeline runs on it,
  without the database, communities or search. The resulting graph is cached by git tree id plus a hash of the
  review and pipeline code. The base of a pull request is therefore built once, however many times its head is
  reviewed.
- **An exact line map between them.** `git diff -U0 -M` maps every base line to its head line, and maps a
  rewritten line to nothing. A base reference is carried to the head through the map and re-checked there. A
  rewritten line is re-checked by its text, so a rename with every reference updated stays silent.
- **Python binding rules, not argument counts.** Each call site is bound to the new signature with the language's
  own rules: positional-only, keyword-only, `*args`, `**kwargs`, defaults. Calls through `*args` / `**kwargs`, and
  decorators not known to keep the signature, are skipped rather than guessed.
- **One set of findings.** `code-intel review` is the review command. The same findings are a section of the
  pull-request report (`code-intel pr`, `code-intel prepush`), not a second comment.

## Alternatives

- **Diff two stored databases.** That needs a stored graph for every base commit. The database adds nothing two
  in-memory graphs don't already give, and the review would depend on a build having run.
- **Check the head graph only.** The head no longer has the removed or renamed symbol, so it cannot say who used
  it. The base has the references; the head says whether they still resolve.
- **Fuzzy line matching between the sides.** Much less code, but it would pair a rewritten line with a neighbour
  and either miss a broken reference or report a fixed one.
- **A separate review comment.** It would list the same symbols as the pull-request report, with different numbers.

## Evidence

- `python -m eval.review.seeded --repo <click checkout> --per-kind 8 --clean 30 --seed 7` on click 656c391 seeds one known
  breaking edit at a time (signature change, deleted function, rename, inverted condition, unreachable helper):
  40/40 detected, no false positives. The last 30 merged commits: 0 errors, and 7 warnings on 2 commits, each
  audited as a real public-API removal or override change.
- `code_intel/tests/test_review_checks.py` covers every rule on a small shop repository, the line map, binding,
  the cache and the integration with `pr` / `prepush`.

## Consequences

- A review costs two parses of the repository: the base comes from the cache, the head is built fresh. On click
  656c391 with the base cached, `code-intel review` of one uncommitted signature change took 4.4 s. Over the same 40
  seeded cases run by `python -m eval.review.describe_bench` (which adds the description checks), at background
  CPU priority on a loaded machine, a case took 2.4 to 14.4 s. Django-sized
  repositories need an incremental head build that re-parses only the changed files (not done yet).
- Signature checks are Python-only. The reference, override and dead-code checks work for every indexed language,
  through the graph.
- A check that needs facts the pipeline does not compute (types of arguments, data flow) cannot be added here
  without extending the pipeline.
