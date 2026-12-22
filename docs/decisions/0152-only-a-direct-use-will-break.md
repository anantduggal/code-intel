# 0152. Only a direct use will break

**Status:** Accepted (`_classify_tier` and `_label` in `code_intel/mcp/tools/impact.py`).

## Context

A dependent's tier came from its path confidence alone, so a chain of certain calls was "will break" at any depth. A
caller of a caller does not break: what it calls still has the same name and signature. The hints called every such row a
direct dependent.

## Decision

- **"Will break" needs a direct use of what changed, at 0.7 or more**: a resolved call, a subclass, an implementation, an
  import, or code that still uses a removed name. The other rows at 0.3 or more are "likely
  affected"; below that they "may need testing", as before.
- **Code that builds an object uses its class's `__init__` directly.** The graph goes through the class, so that hop does
  not count as distance.
- **A surer path through other code does not lift an unsure direct call.**
- **No row is dropped, and the order stays by certainty, then distance.** Where a list is cut, "likely affected" gets the
  room "will break" leaves.
- **One function decides**, for `impact`, `diff-impact`, the pull-request comment, the MCP tools and the explorer. The
  shortcuts stored with a graph hold tiers, so shortcuts saved under the old rule are not read.

## Alternatives

- **Lower the confidence with every hop.** A sure path would then look unsure, and the order, which is by certainty,
  would change with it.
- **Change the hint's words only.** The label is what people, the pull-request comment and its check act on.
- **Ask whether this change can break this call.** Better, and next: it needs the kind of change, checked against a
  compiler in each language.

## Consequences

- Filters on `will_break` see fewer rows.
- A direct caller is still "will break" when the change could not break it, such as an edit inside the body.
- In Python and TypeScript an override of a changed base method is not a dependent in the graph, so it is not listed.

## Evidence

`test_tier_rule.py`, one case each for Python, TypeScript, Go and Rust; each failed before the change.
