# 0016. Nested defs are their own symbols

**Status:** Accepted (`5e83556`). Extends [0003](0003-resolution-tiers-and-confidence.md).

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
- **Not yet extracted:** a class defined inside a def. Its calls stay with the def.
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

- **Call-site recall against Jedi** (`python eval/jedi_recall.py`). A call whose caller or callee has no graph node
  counts as a miss (`cea7ca5`). Graphs before (`63c7780`) → after (TBD):

  | | Before | After | Callers nested in a def | Callers under a module-level if/try |
  |---|---|---|---|---|
  | click | 0.853 | TBD | 0/30 → TBD | 0/7 → TBD |
  | rich | 0.852 | TBD | 0/62 → TBD | 0/9 → TBD |

- **Depth-3 impact recall:** click 0.482 → TBD; rich 0.786 → TBD.
- **The A/B cases on code-intel:** impact on the four targets reaches the true nested caller in TBD of 6 pairs
  (main: TBD).
- **Dead code:** labelled confirmed-dead precision TBD; true dead symbols lost TBD (`python eval/score_labels.py`).

## Consequences

- **More symbols.** There are about 4-8% more Function nodes, and search and `context` can return `outer.inner`
  symbols.
- **Consumers must follow the new edge.** Any tool that walks dependents must follow `DEFINES` Function/Method →
  Function as well as `CALLS`. Impact, its hubs and `trace` already do.
- **Incremental builds after an upgrade.** A partial `build --incremental` after a tool upgrade still re-parses
  only the changed files, so the old and new shapes can mix until a full build. The digest bump covers only the
  no-op case.
