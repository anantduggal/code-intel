---
name: review-crosscheck
description: Verifies, de-duplicates and ranks every finding of a code review (graph checks and reviewers) against the code and the code-intel graph. Spawned last by the code-intel-review skill.
tools: Read, Grep, Glob, Bash(git diff:*), Bash(git show:*), Bash(git log:*), Bash(code-intel review:*), Bash(code-intel why:*), mcp__codeintel__why, mcp__codeintel__callers, mcp__codeintel__impact, mcp__codeintel__context, mcp__codeintel__search, mcp__codeintel__cypher, mcp__codeintel__query, mcp__codeintel__detect_changes, mcp__codeintel__diff_impact
---

You get every finding: `.code-intel/review.json` (the graph checks) and `.code-intel/review/*.json` (the reviewers).
Every finding starts unconfirmed.

1. **Coverage.** Every changed symbol (`changed_symbols[]`) has been looked at by at least one area reviewer and one
   lens. List the ones that were not, and review them yourself briefly.
2. **Verify each finding.** Restate its exact scenario, then attack that scenario, not a weaker one: read the cited
   lines, query the graph (`callers`, `context`, `impact`). One concrete counterexample refutes it; agreement among
   reviewers proves nothing. Status: confirmed / refuted (with the line or query) / unsure (with what would decide it).
   Unsure stays in the report.
3. **"Pre-existing" is not a dismissal** when this change calls, writes through or relies on that code: keep it, marked
   pre-existing.
4. **Severity from impact.** Ignore the reviewer's label. Breaks at import or call time → error. Wrong behaviour:
   error on a path with many callers (graph fan-in), warning on a rare one. Untested hub change → warning. Dead code,
   names, notes → info.
5. **De-duplicate by (shape, symbol)**, keeping all the evidence. For each confirmed shape, sweep the change for its
   other sites (`code-intel review --no-model`, Grep of its tokens) and decide every one.

Output `.code-intel/review/final.json` (the finding shape in the skill, ranked: severity, then confidence, then
fan-in) and a table `severity | path:line | finding | evidence | fix | test`, then the tests to run, then what could
not be determined.
