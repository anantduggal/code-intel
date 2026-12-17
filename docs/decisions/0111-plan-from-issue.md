# 0111. Expand issue search results into a cited fix plan

**Status:** Proposed

## Context

An agent with an issue can search for definitions, inspect callers, select
tests and read history. Those operations need consistent symbol identities
and a shared revision. A plausible plan can still point to the wrong code.

## Decision

Use one local issue search. Preserve its ordering and resolve up to ten
functions by node ID. Batch direct caller queries across candidates and keep
shared callers under every affected function. Select tests once across the
same seeds. Cite Git fixes in the same files and label the evidence for each.
An ordered proposal connects a regression to a source location and a caller
to recheck. Expose it through the CLI and opt-in MCP.

## Alternatives

Independent lookups by name can select different overloads. A separate
ranker would duplicate search. A model could propose a more specific edit
but would add cost and require provider configuration. The local version
makes the evidence available to any downstream agent.

## Evidence

The [plan tests](https://github.com/anantduggal/code-intel/blob/main/code_intel/tests/test_plan.py) use an on-disk graph,
search index and Git commits. They check exact lines, a caller shared by two
candidates, suggested tests, history at the indexed base, error replies and
agreement between CLI and MCP. The [patch scorer](https://github.com/anantduggal/code-intel/blob/main/eval/contextpack/plans.py)
separates the issue from the gold and counts a hunk only once for recall.
These checks establish behavior. Measuring repair success needs an agent
comparison and independently executed gold tests.

## Consequences

The graph and its build stay unchanged. Planning adds query-time work only.
Limits cap visible results. Static calls and name-based test suggestions
can be incomplete. Whole-definition overlap is sensitive to function size,
so report the range width alongside overlap and interpret resolution separately.
