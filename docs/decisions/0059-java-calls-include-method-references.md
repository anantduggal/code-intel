# 0059. Java CALLS include method references

**Status:** Accepted (Java). Refines [0056](0056-precise-mode-jvm-rules.md)'s Java call graph.

## Context

A Java method reference names the method it will call. `items.forEach(this::add)` calls `add` once per item, and
`Supplier<Cart> s = Cart::new` runs `Cart`'s constructor when `s.get()` is called (JLS 15.13.3). Until now the
plug-in linked only written calls. A method used only through references had no caller, so `callers` and `impact`
left out the code that uses it.

The two references this decision can check against agree that such a use is a call:
- scip-java, the Java oracle, records a reference at the method's name in `recv::m`, resolved by javac to one
  method;
- IDE call hierarchies list method references among a method's callers.

Bug-fix tasks show the cost of the gap. In hibernate-reactive, at the base commit of upstream fix #2228, a method
the fix changes, `DialectBuilder.dialectResolutionInfo`, is reached from its caller only through
`this::dialectResolutionInfo`, so `impact` found nothing that depends on it.

[0060](0060-plugin-dead-code-roots.md) chose the other way for Rust: a function passed as a value goes into
`dead_code_refs`, not `CALLS`, because rust-analyzer, Rust's call oracle, has no call there. Each language's rule
follows its oracle.

## Decision

In Java, `CALLS` includes method references:
- **Forms.** `this::m`, `super::m`, `Type::m`, `expr::m` and `Type::new`.
- **Resolution.** A reference resolves through its receiver, as a written call would: `this::m` and `super::m`
  like a bare call, `Type::m` like a static call, `expr::m` through the expression's static type. The edge takes
  the tier that call would have.
- **Overloads.** A reference has no written arguments. It links only when the receiver's type has one method of
  that name, and `Type::new` only when the type has one constructor. Anything else is counted as
  `ambiguous_method_reference` and links nothing, as a tied overload already does.
- **Marking.** An edge made only by method references carries `via: method_reference`, so a consumer can leave such
  edges out with one key. If the same caller also calls the method with arguments, the edge's `via` names the
  call's rule, and `sites` counts both.

The Java oracle now counts a method reference as a call. The shared scorer gains a generic `call_before` profile
field, which is `None` for every other language. scip-java records `Type::new` as the type alone, so a constructor
reference is outside the oracle.

## Alternatives

- **`dead_code_refs`, as Rust does (0060).** `CALLS` would keep written calls only, and dead code would still see
  the use. But `callers` and `impact` would miss it, while the Java oracle and the IDE count it.
- **A new edge type, `REFERENCES`.** Every consumer (`callers`, `impact`, communities, dead code) would need to
  learn it. `via` gives a consumer the same choice with one key, and leaves the others unchanged.
- **Link every overload of an overloaded name.** javac chooses by the target functional interface, which the plug-in
  does not type. Every unchosen overload would then be a wrong caller, and a wrong caller reads as fact, while a
  missing one is a counted gap.
- **Type the target functional interface (JLS 15.13.1).** This is the complete answer. It needs lambda and generic
  typing, which the plug-in does not have yet.

## Evidence

**Against scip-java 0.14.2**, run over the main sources as [docs/java.md](../java.md) describes. Each graph is a
plain build, before and after this change:

```bash
code-intel build --repo commons-lang --db plain/graph.db
python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph plain
python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph plain --no-method-references
```

`--no-method-references` scores against the truth from before this decision, where only `name(` is a call. Without
it, the Java profile's `call_before` also counts `recv::m`.

| CALLS recall / precision | before | after |
|---|---|---|
| commons-lang 3.20.0, with method references (4,712 calls) | 0.970 / 0.996 | 0.974 / 0.996 |
| commons-lang 3.20.0, `--no-method-references` (4,687 calls) | 0.975 / 0.996 | 0.975 / 0.992 |
| gson 2.13.2, either truth (1,330 calls) | 0.989 / 0.970 | 0.989 / 0.970 |

- **commons-lang:** the main sources hold 25 method references into the repository. The plug-in links 21 of them,
  all correct (the report's `calls_by_resolution`, row `method_reference`). The other 4 are overloaded names. Under
  the old truth, the same 21 edges count as extras.
- **gson:** its main sources have no method reference into the repository.
- **Other languages:** the language-phase graph is byte-identical before and after on click, rich, code-intel, chi
  and zustand.

**Ten Java repositories, each at the base commit of an upstream fix.** For the three largest, only the fix's
modules were built:
- asciidoctor/asciidoctor-maven-plugin 9a528ac187 (#936)
- avaje/avaje-inject 4102421352 (#650)
- dhatim/fastexcel b3ea092db3 (#241)
- alibaba/fescar 47d40095cd (#485)
- hibernate/hibernate-reactive 29d84cdaed (#2228)
- apache/incubator-shardingsphere b68153a945 (#4517; shardingsphere-sql-parser only)
- jbake-org/jbake ac58d7e9fc (#757)
- apache/jena d131057bfd (#2909; jena-arq, jena-cmds and jena-ontapi only)
- rollerderby/scoreboard 3be009bd5a (#632)
- trinodb/trino 016a722127 (#1417; presto-parser only)

Each was measured before and after:

```bash
code-intel build --repo REPO --db out/graph.db              # the summary's CALLS count
python -m eval.dead_code_by_language out --language java    # statuses, and no_caller
code-intel impact DialectBuilder.dialectResolutionInfo --db out/graph.db
```

- **Calls:** method references add 739 CALLS edges to 80,733.
- **Dead code:** unchanged. Every Java method is `skipped`, because Java is not in dead code until it has roots.
- **No caller:** the Java methods outside tests that no call reaches fall from 15,556 to 15,320.
- **Impact:** of the functions the ten fixes change, `code-intel impact` (depth 3) finds more dependents for 4, all
  in hibernate-reactive, and fewer for none:
  - `dialectResolutionInfo`: 0 → 2;
  - `buildResolutionInfo`: 0 → 3;
  - `resolutionInfoStage`: 1 → 3;
  - `CockroachDatabaseMetadata`: 2 → 3.
- **Build time:** user CPU of a commons-lang build is unchanged, 3.35 → 3.37 s (one run each).

## Consequences

- `callers` and `impact` list the code that uses a method through a reference, and they say so through `via`.
- Once Java has dead-code roots (L4), a method used only through a reference will count as used. Before this
  decision it would have been called dead.
- An overloaded name used as a reference stays a gap until the target type is modelled. `build --verbose` counts
  each such case as `ambiguous_method_reference`.
- Kotlin's callable references (`::m`, `obj::m`) can follow the same rule when Kotlin reaches L3.
