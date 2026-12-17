# 0016. Nested defs are their own symbols

**Status:** Accepted (`558835d`). Extends [0003](0003-resolution-tiers-and-confidence.md).

## Context

The Python parser extracted only top-level and class-level definitions. That left two kinds of def without a node:
- **A def nested in a def:** a closure, a decorator's wrapper, or a tool function registered inside `register_*()`.
  Its calls were credited to the outer def.
- **A def or class under a module-level block:** `if`/`try`/`with`, platform branches, `except ImportError:`
  fallbacks, classes under `__main__`.

The cost showed up in the agent A/B eval on code-intel itself.
- **The losses.** Four of its six impact losses were "nested def → outer def". One example:
  `impact(format_context_for_llm)` answered `register_synthesize_tool` instead of its nested
  `synthesize_feature_tool`.
- **The effect.** On impact tasks, the arm with the tool fell from F1 0.94 to 0.84 (95% CI of the drop −0.17 to
  −0.02) against grep alone.

How common nested defs are, in non-test code, by a tree-sitter count:

| Repo | Nested defs | Share of defs | Calls inside them |
|---|---|---|---|
| click | 39 | 6.5% | 103 of 2,132 |
| rich | 54 | 5.5% | 264 of 4,946 |
| Django | 354 | 4.1% | 1,157 of 33,376 |
| code-intel | 80 | 7.8% | 540 of 10,097 |

## Decision

- **Nodes and edges.**
  - A def nested in a def is a `Function` node named `<owner>.<name>`, or `Cls.method.inner` inside a method.
  - It carries `metadata.nested_in` = the owner, and a `DEFINES` edge runs from the owner to it.
  - Defs and classes under module-level `if`/`try`/`with`/`for`/`while` blocks are ordinary module symbols. When
    both branches define a name, it is one node.
- **Calls.**
  - Calls inside a nested def come from the nested def.
  - It sees its enclosing scopes the way a closure does: their local names stay local, and their receiver types,
    aliases and nested defs apply.
  - Its decorators and default values run in the owner's scope.
  - A bare call to a visible nested def resolves to it (`same_file`, 1.0). A module-level call never binds to a
    nested def.
- **Liveness and dependents.**
  - Dead code counts the owner as a user of its nested defs.
  - Impact and its precomputed hubs follow `DEFINES` from a Function or Method to a Function as a dependent edge, at
    weight 0.9.
  - `trace` steps from the owner to the nested def at the same 0.9.
- **Not yet extracted:** a class defined inside a def. Its calls stay with the def. Since
  [0019](0019-classes-in-defs-are-their-own-symbols.md) such a class is its own symbol too.
- **Rebuild trigger.** `pipeline.GRAPH_FORMAT` goes to 2. It is part of the build's inputs digest, so a no-op
  `build --incremental` never keeps a graph of the old shape.

## Alternatives

- **Keep crediting the outer def:** the A/B above measured that cost. An agent trusts a caller the graph names, so
  the wrong one sends it to the wrong place.
- **A synthetic `CALLS` edge from the owner to each nested def:** it would claim calls that never happen. A
  registered tool function is called by the framework, not by `register_tools`. It would also put invented edges
  into the Jedi-graded precision. Liveness and dependents get the owner link instead, as `DEFINES`.
- **Extract classes inside defs now:** they are rarer, and their methods raise questions of their own (class
  identity per call of the def). That comes later, measured on its own.

## Evidence

Measured on the branch before it merged; each commit named here is main's copy of the branch commit. Main at
`c0c14dd` builds the same nodes and edges as the branch's final measured graphs on click, rich and
code-intel (`python -m code_intel.graph_diff <measured graph> <main graph>`).

- **Call-site recall against Jedi** (`python eval/jedi_recall.py --db <graph.db> --src <repo>`, non-test call sites).
  A call whose caller or callee has no graph node counts as a miss (`35c8be5`). Graphs before nested defs
  (`3bf21a9`) → after (`118ed62`):

  | | Before | After | Callers nested in a def | Callers under a module-level block | Pairs with a node-less end |
  |---|---|---|---|---|---|
  | click | 0.853 | 0.930 | 0/30 → 27/30 | 0/7 → 7/7 | 56 → 0 |
  | rich | 0.852 | 0.916 | 0/62 → 54/62 | 0/9 → 7/9 | 124 → 3 |

- **Depth-3 impact recall** (same command, micro over called definitions):
  - click: 0.482 → 0.798, with affected tests found 0.293 → 0.740;
  - rich: 0.786 → 0.834, with affected tests 0.806 → 0.838.
- **Precision:** Jedi's precision of all CALLS edges is 1.000 on click, rich and code-intel (`python eval/jedi_calls.py
  edges`). `code-intel check` gives 0 violations on all three.
- **The A/B cases on code-intel:** each side builds code-intel's own source. Depth-3 impact on the four A/B targets
  reaches the nested caller in 5 of 5 (target, caller) pairs at `c0c14dd`, which has nested defs, and in 0 of 5 at
  `127db48`, the main before them. The earlier mains `ec229bf`, `2cbdfbb`, `8d34098` and `ac7dd61` also gave 0 of 5.
  A sixth pair from the A/B's older source has no call path in today's source, on either graph.
- **Dead code** (`python eval/score_labels.py`): labelled confirmed-dead precision stays 1.0 on all three repos, and 0
  true dead symbols are lost. The three labelled call edges whose call sits in a nested def are kept, now coming from
  that def. code-intel gains one dead symbol, `register_synthesize_tool.synthesize_feature_tool`, a closure of an
  owner that is labelled truly dead.

## Consequences

- **More symbols.** There are about 4-8% more Function nodes, and search and `context` can return `outer.inner`
  symbols.
- **Consumers must follow the new edge.** Any tool that walks dependents must follow `DEFINES` Function/Method →
  Function as well as `CALLS`. Impact, its hubs and `trace` already do.
- **Incremental builds after an upgrade.** A partial `build --incremental` after a tool upgrade still re-parses
  only the changed files, so the old and new shapes can mix until a full build. The digest bump covers only the
  no-op case.
