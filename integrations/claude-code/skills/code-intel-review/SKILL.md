---
name: code-intel-review
description: Review a code change (a PR, a branch, or uncommitted work) with the code-intel graph. Use when asked to review a diff or PR, before pushing, or when asked "what does this change break". Runs the graph checks first (broken callers, removed-but-used symbols, signature and API breaks, new dead code, untested hubs), then sends reviewers that are fed graph facts instead of grepping.
---

# Code review with the code-intel graph

A diff shows what changed. Most review findings live outside it: the callers that still pass the old arguments, the
import that still names a removed function, the override that no longer matches, the test that does not exist. The
graph knows those exactly. This skill makes every reviewer start from those facts.

## 0. Inputs

- The range. A PR: `BASE...HEAD` (merge base, what the PR shows). A branch: `main...HEAD`. All of this branch's work, committed or not: no range. Uncommitted work alone: `HEAD`.
- What the change is for (the PR description, the task). Keep it next to you; every finding is judged against it.

## 1. Graph checks first (always; seconds on a mid-size repository, the base side is cached)

```bash
code-intel review BASE...HEAD --no-model --format json --out .code-intel/review.json --description pr.md
code-intel review BASE...HEAD --no-model --context   # the same, readable, plus the graph context per changed symbol
```
`--description` takes the PR description (title and body) and adds the description checks: claims the diff
contradicts, changes the text never mentions, removed lines that came with a fix, or with another commit that
gives a reason, which it does not name.

The report gives you, per finding: rule, severity, confidence, the anchor (`path:line`, on a changed line when one
exists), the evidence (every site with `path:line`, the code on that line, and the graph fact behind it; sites in files
the change does not touch are marked), a fix, and the tests that reach the symbol. It also gives `changed_symbols`
(callers, callers outside the diff, tests, hub, public) and `units` (groups of changed symbols that call each other).

Graph findings at confidence >= 0.9 are facts about the code: verify the cited line, do not re-derive them. Lower
confidence (a text match the graph did not resolve, a call through a receiver type) needs one read to confirm.

## 2. Pick the depth (by rule, not by preference)

**Light**: no error or warning finding, at most ~150 changed lines, no hub and no public symbol among the changed
symbols. Review it yourself in one pass: read the diff with `code-intel review RANGE --no-model --context` next to it, and go
to step 4.

**Heavy**: anything else. Run the reviewers in step 3, in parallel, each in its own context.

Splitting a change into small PRs does not make it light: review a stack as one change.

## 3. Reviewers (heavy)

Every reviewer gets the same packet: the range, the purpose, `.code-intel/review.json`, and the graph context for its
scope. Each one writes its findings to `.code-intel/review/<reviewer>.json` in the finding shape below and returns at
most 150 words. Reviewers read code; they do not edit it.

| reviewer (agent) | scope | what it does with the graph |
|---|---|---|
| `review-area` × one per unit (`units[]`, at most ~300 changed lines each) | depth on one unit | for every changed function: `callers` and `impact` (depth 2) → what each caller now receives; follows every changed value to where it is read |
| `review-lens` × lenses: **consumers** (outside the diff), **contracts** (public API, overrides, wire and file formats), **state** (defaults, persisted data, flags, old data meeting new code), **failure** (errors, edge cases, resource cleanup), **tests** (does a test go red without this change?) | breadth over the whole change, one lens each | builds the lens's table (e.g. changed symbol × caller; branch × test that covers it) from `callers` / `impact` / `context` / `tests`; a finding is an empty or wrong cell |
| `review-owner` | the touched modules | as their maintainers: right layer, an existing mechanism (`search`), a necessary surface, every affected caller told (`callers`, `impact`); `code-intel why <symbol>` for the reasons a changed hub or public symbol is the way it is |
| `review-premortem` | the whole change | writes the three most likely incident reports dated after merge, each with the enabling line and a cheap check, run read-only |
| `review-crosscheck` (after the others) | every finding | verifies, de-duplicates, sets severity (below) |

## 4. Verify (crosscheck), then report

For every finding (the graph's and the reviewers'):
- Restate the exact scenario, then try to break it: read the cited lines, query the graph (`callers`, `context`,
  `impact`). One concrete counterexample refutes; votes do not.
- Status: **confirmed** (the check was run and it holds), **refuted** (with the line or query that refutes it), or
  **unsure** (with what would decide it). Unsure is reported, never dropped.
- "It was already like that" does not dismiss a finding when this change calls, writes through or depends on that
  code: report it as pre-existing.
- Severity from impact, not from the reviewer's label: breaks at import or call time → error; wrong behaviour on a
  path with callers (fan-in from the graph) → error if common, warning if rare; an untested hub change → warning;
  dead code, naming, notes → info.
- De-duplicate by (shape, symbol). When a shape is confirmed once, sweep for it: `code-intel review --no-model` plus a Grep of its
  characteristic tokens over the change, and decide every site.

Report one table, most severe first: `severity | path:line | finding | evidence | fix | test`. Then the tests to run
(`tests_to_run` from the report). Then what you could not determine. A finding without a `path:line` is not a finding.

## Finding shape (every reviewer writes this)

```json
{"rule": "<graph rule or a short shape name>", "severity": "error|warning|info", "confidence": 0.0,
 "status": "confirmed|refuted|unsure", "path": "src/x.py", "line": 12, "symbol": "<qualified name>",
 "title": "<one sentence>", "evidence": [{"path": "...", "line": 0, "note": "...", "fact": "graph: callers(...)"}],
 "check": "<the read or query that would prove it wrong, and its result>", "fix": "...", "test": "<test id or a test to add>"}
```

## What the graph cannot tell you

Runtime flags and cohorts, data written by older versions, deploy order, concurrency, money and permission semantics.
The graph says where to look (which callers, which consumers); a reviewer still has to decide what the state will be.
