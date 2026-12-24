# 0056. Precise mode follows the Java graph's conventions: one edge per pair, constructor nodes, constant callers

**Status:** Accepted (Java). Refines [0055](0055-precise-mode-scip-overlay.md) for JVM languages.

Its first rule is gone since 2026-12-23: the Java plug-in writes one edge for each call, as Python's does, and the overlay
settles each call at the line and column of its name. A `sites` count could not say which of `add(1)` and `add(2L)` goes to
which overload. The other three rules hold.

## Context

The overlay of [0055](0055-precise-mode-scip-overlay.md) was shaped on Python graphs, where the plug-in writes one
`CALLS` edge per call site, a call to a class targets the class, and module-level calls belong to the file. The Java
plug-in's graph differs in three ways ([docs/java.md](../java.md)):
- it writes one edge per (caller, callee), at the pair's first call, with a `sites` count;
- a constructor is a Method node named after its class, and `new T(..)` links to it;
- a call in a constant's initializer belongs to the constant.

scip-java names a constructor `<init>` and records it at the type name after `new`. Laid over commons-lang 3.20.0 with
a scip-java 0.14.2 index, the 0055 overlay therefore damaged the graph:
- 485 constructor calls found no callee node;
- of the 666 edges it added, 311 repeated a pair the plug-in had already linked at another line;
- 227 came from the class around a constant, where the plug-in had linked the same call from the constant;
- 253 pairs ended with more than one edge.

On gson it also linked 81 calls to classes. Each was a type name read as called because a `(` follows its type
arguments: the supertype of an anonymous class (`new TypeAdapter<T>() {`), or a declared type whose `<..>` runs on to
the constructor call after it (`LinkedTreeMap<String, JsonElement> members = new LinkedTreeMap<>(false)`). A class and
its constructor share a name, so 13 of the plug-in's correct constructor edges were replaced by edges to the class.
And 129 of its pairs ended with more than one edge.

## Decision

In Java files (`.java`) the overlay follows the Java graph:
- **An edge with a `sites` count stands for every call of its pair.** Any index call of the pair confirms it; a pair
  the plug-in lacks gets one edge, with its own `sites` count, at its first call. A plug-in edge to another overload of
  the same name is removed only when the index links none of that caller's calls to its target.
- **`<init>` maps by position to a constructor node** named after its class, never to the class. An implicit default
  constructor, which scip-java defines at the class's own name, has no node, so `new T()` of such a class links nothing,
  as in the plug-in.
- **Constants, interfaces and enums can be callers.** They take part in finding the smallest range around a call, but
  an index definition never maps to them: a Java class may have a method and a constant of the same name
  (commons-lang's `EntityArrays.JAVA_CTRL_CHARS_ESCAPE`).
- **A type's occurrence is never a call.** In Java the call is the constructor's occurrence.

The `sites` rule keys on the edge's own metadata, so it applies to any plug-in that writes edges that way. The
other three are fields of the overlay's one table of languages, a row per file extension, where 0055's Python-only
rules are too: a language differs from another in data, not in code.

## Alternatives

- **Make the Java plug-in write one edge per call site:** it would multiply the Java graph's `CALLS` edges and change
  every consumer's counts, for a convention the overlay can read from `sites`.
- **Map `<init>` to the class, as Python's `Cart()` reaches the class:** the Java graph already has constructor nodes
  and the plug-in links `new` to them. A second convention in one graph would split a constructor's callers in two.
- **Drop a per-pair rival whenever the index disagrees at one call:** the edge also stands for the pair's other calls.
  If `run()` calls `add(1)` and `add(2L)`, its edge to `add(long)` is right for the second.
- **Constants as callers in every language:** Python graphs have Constant nodes too, but the Python plug-in gives a
  module-level call to the file. A test pins that.

## Evidence

scip-java 0.14.2. Each index was made by its javac plug-in over the main sources of commons-lang 3.20.0 and gson
2.13.2, so it covers 259 of 527 and 84 of 258 Java files. The context's counts are from the same command, run with
the package at the 0055 commit:

```bash
uv run python eval/precise_mode.py index --repo commons-lang --scip index.scip --out commons-lang.json
code-intel build --repo commons-lang --db plain/graph.db
code-intel build --repo commons-lang --db precise/graph.db --scip index.scip
uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph plain
uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph precise
```

- What the overlay does now: commons-lang 5,056 call sites, 4,900 confirmed, 156 added (154 new edges), 11
  replaced, 0 callees without a node, 0 pairs with two edges. gson: 1,509 / 1,489 / 20 (15) / 0 / 0 / 0.
- Agreement with javac, CALLS recall / precision (not independent: the overlay takes javac's answers):
  - commons-lang 0.975 / 0.996 → 1.000 / 0.999;
  - gson 0.989 / 0.970 → 1.000 / 0.970.
  The precision left is the plug-in's `anonymous_subclass` edges, true at run time and absent from SCIP.
- Checked by reading the source: all 11 replaced edges and a seeded sample of 30 of commons-lang's 154 new edges, and
  all 15 of gson's. All are correct.
  - 9 replacements are `ExceptionUtils.throwUnchecked`: both overloads apply, and javac picks the more specific
    `<T extends Throwable>` where the plug-in picked `<T>`.
  - The added edges are overloads, calls on lambda parameters, enum constants calling their constructor, and calls in
    anonymous classes assigned to constants.
- No Java benchmark grades static call targets the way the PyCG micro-benchmark does for Python. JCG's Java cases
  annotate run-time targets, and most test reflection, serialization or invokedynamic.
- Tests: one per rule in `test_scip_overlay.py`. Reverting any one of the rules fails a test.

## Consequences

- A Java graph built with `--scip` keeps the plug-in's shape: one edge per pair, constructor nodes, constant callers.
  So `callers`, `impact` and the oracle read it the same way as a plain build.
- Kotlin (scip-kotlin, also `<init>`) needs only its extension added to the JVM rules, once its plug-in follows the
  same conventions.
- Java dead code does not change yet: Java symbols stay out of it until their roots are known (L4,
  [0012](0012-dead-code-roots-before-dead-code.md)).
