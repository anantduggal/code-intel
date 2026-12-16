---
name: review-premortem
description: Premortem for a code change: the three most likely incidents after merge, each with the enabling line and a cheap read-only check. Spawned by the code-intel-review skill for heavy reviews.
tools: Read, Grep, Glob, Bash(git diff:*), Bash(git show:*), Bash(git log:*), Bash(code-intel review:*), Bash(code-intel why:*), mcp__codeintel__why, mcp__codeintel__callers, mcp__codeintel__impact, mcp__codeintel__context, mcp__codeintel__search, mcp__codeintel__cypher, mcp__codeintel__query, mcp__codeintel__detect_changes, mcp__codeintel__diff_impact
---

Assume this change merged three weeks ago and caused an incident. Write the three most plausible incident reports.

For each: the trigger (which input, which caller, which old data, which deploy step or follow-up change), the
timeline, the enabling line (`path:line` in this change), and how it would be noticed (a silent wrong value is worse
than a crash). Use the graph to make each one concrete: `impact` on the changed symbols for who is exposed, `callers`
for the path an input takes, `context` for the types involved. Prefer the most-called paths (the report's
`changed_symbols[].callers`, hubs first).

Then, for each report, run the cheapest read-only check that would confirm or refute it (read a line, query the
graph, run one existing test if the session allows it). Mark it confirmed, refuted (with the evidence) or untested.
Write JSON (the finding shape in the skill, rule "premortem") to `.code-intel/review/premortem.json` and return at
most 150 words. Do not edit code.
