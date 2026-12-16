# 0006. `calls_traced: false` for languages whose calls are not traced yet

**Status:** Accepted (Java plug-in, `9f4b937`). Refined by [0012](0012-dead-code-roots-before-dead-code.md): calls traced is necessary but not sufficient for dead code.

## Context

Language plug-ins grow in steps:
- L0: files;
- L1: symbols;
- L2: imports;
- L3: calls;
- L4: types, heritage and tuned dead code.

A new language usually lands at L1 or L2 long before its calls are traced. Several analyses read the absence of a
`CALLS` edge as a fact, though:
- dead code reads "no callers" as "unreachable";
- community detection clusters the call network;
- test reach reads "no path from a test" as "untested".

For a language with no traced calls, every one of those readings is wrong for every symbol. Every Java method would
be reported dead, and every Java class would be a community of one.

## Decision

A plug-in below L3 marks each symbol it emits with `metadata["calls_traced"] = False`. Consumers that infer
something from missing edges skip those symbols. They neither flag them nor count them:
- `pipeline/dead_code.py` leaves them out, so they get no `dead_status` and are reported alive;
- `pipeline/community.py` leaves them out of the call network.

The symbols stay in the graph, and `search`, `context` and the generated docs still list them.

## Alternatives

- **Gate on the plug-in's maturity level in each consumer:** every consumer would need to know the plug-in registry,
  and a mixed repo (Python at L4, Java at L1) needs a per-symbol answer anyway.
- **Do not emit symbols until calls are traced:** the symbols are useful on their own for search, context and
  imports, and withholding them throws that away.
- **Emit them and accept the false dead code:** one L1 language would then drown the dead-code report of a whole
  repo.

## Evidence

- `code_intel/tests/test_java_plugin.py` checks that every Java symbol carries `calls_traced: False`.
- The rule is per symbol, so a Python file next to Java files keeps its full dead-code analysis.

## Consequences

- When a plug-in reaches L3, it drops the flag, and its symbols enter dead code and communities automatically. That
  step has to be graded, because the analyses then start trusting its edges.
- Every new consumer that reads "no edge" as a fact must honour the flag. The generated module pages do:
  - test reach, the "no test reaches" list, the call map and dead code leave such symbols out;
  - the page says that calls are not traced for that language;
  - the public API comes from the plug-in's `visibility` instead
  (`test_symbols_whose_calls_are_not_traced_make_no_call_claims`).
