# 0141. A review checks added lines against the rules a framework's own documentation states

**Status:** Accepted (`0929fdf` to `aa0f5a2`; `code_intel/review/rulepacks.py`, the `RULE_PACKS` entries of
`code_intel/review/libraries.py`). Extends [0140](0140-inbound-callee-contracts.md): the same data module and the same
consumer-only rule, for framework rules instead of library facts.

## Context

Some defects break no rule of Python but a rule of the framework the code runs in. A clock read in Temporal workflow
code differs on replay. A Celery task sent inside a database transaction can run before the commit and miss its data.
A FastAPI yield dependency skips its cleanup when the request raises, unless that cleanup is in `finally`. A SQLAlchemy
session that is never closed holds its connection. A repository pinned to pydantic 2 that adds the version 1 API uses a
deprecated interface. The diff shows the line; the rule is in the framework's documentation, not in the diff.

## Decision

A rule pack is one documented rule of one framework, kept as data (a `RulePack` entry: the framework's import name,
the documentation page, the names and markers the rule is about) beside the library facts of
[0140](0140-inbound-callee-contracts.md), with one check in `code_intel/review/rulepacks.py`. A pack runs only when the
repository imports its framework and is not that framework, only on non-test Python files, and only on the lines the
change added. A breach is a finding, rule `framework-rule` (warning, confidence 0.8): its title names the framework,
its message ends with the documentation page, and its evidence is the added line.

The framework classes were fixed before any measurement, one framework per class:

| class | framework | an added line that ... |
|---|---|---|
| web framework, dependency injection | FastAPI | registers an `on_event` handler (deprecated; a lifespan replaces it); yields, in a `Depends(...)` dependency, outside a `try` with `finally` |
| ORM | SQLAlchemy | opens a session from a `sessionmaker` factory that is never closed, returned, handed on or used with `with` |
| validation | pydantic | uses an API of the other major version than the one the repository's dependency files declare |
| workflow engine | Temporal | reads the clock, `random`, `secrets`, `os.urandom` or a new uuid inside a `@workflow.defn` class |
| task queues | Celery | sends a task inside a Django `transaction.atomic()` block, or before the sending function's own commit |

### Coverage rule (stated before any measurement)

A rule enters a pack only when both hold:

1. the framework's own documentation states it: a requirement, a deprecation, or the one way the documentation gives
   to make sure of a behaviour (`finally` for a yield dependency's exit code);
2. it can be read from the added lines and the file's imports alone.

Two candidates fail this. RQ's documentation states no rule about transactions, so RQ has no pack. Task idempotency
cannot be read from added lines, since whether a task is safe to run twice depends on what it writes, so it is not a
rule. A framework or a rule outside the table is added only by amending this record, before it is measured.

## Alternatives

- **Run the framework's own guards** (Temporal's workflow sandbox, deprecation warnings at run time). They are exact,
  but they need the repository's environment and a run of the code; a review reads two commits.
- **A linter plug-in per framework.** Each plug-in reads whole files, not the lines a change added, and must be
  installed in the repository's environment; its findings stay outside the review's evidence.
- **Tell a model reviewer the rules.** A model can recall a rule, but it cannot be checked, and it costs tokens on
  every change, whether or not the change touches the framework.

## Evidence

Unit specs on public, planted packages (`code_intel/tests/test_review_rulepacks.py`) plant each breach beside the code
that keeps the rule (an activity's clock read, a lifespan, a yield inside `try` / `finally`, a task sent from an
on-commit hook, the declared major's own API, a closed session), and assert exactly which lines fire. The same
workflow code without a Temporal import fires nothing, and every pack cites an https documentation page and has a
check. The record claims no measured effect on review quality. Its coverage rule is fixed first, so a later
measurement cannot shape which frameworks or rules are listed.

## Consequences

- When any pack is on, each changed non-test Python file is parsed once more at HEAD.
- The checks see only what the added lines and the file's imports show: a transaction opened in another function, or
  a dependency defined in another module, is not seen.
- A session handed to any call counts as handed on, which can hide a leak; the pack prefers silence to a guess.
