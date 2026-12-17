# 0058. Kotlin's symbols take the Java graph's shapes, and are graded against the Kotlin compiler's own symbols

**Status:** Proposed (Kotlin plug-in, L1).

## Context

Kotlin compiles to the same JVM as Java, and mixed projects call across the two. A Kotlin graph that speaks Java's
id shapes lets one query, one dead-code root set and one precise-mode row serve both languages. But Kotlin declares
things Java has no syntax for:
- `object` singletons and `companion object`s;
- top-level functions and properties, outside any class;
- extension functions and properties, `fun Cart.total()`, declared outside the class they extend;
- a primary constructor in the class header, `class Cart(val id: Int)`;
- properties where Java has fields: a `val` may compile to a static final field, an instance field with a getter, or
  a getter alone;
- multiplatform `expect` declarations with one `actual` per platform.

Each needs a rule for whether it is a symbol, what it is called and where it hangs in the DEFINES tree. The rules
also need an oracle that is not code-intel. The usual one, a SCIP index from a build (scip-java through Gradle), needs
Gradle and Maven Central, which the machines that built this record's indexes could not reach.

## Decision

**Graph model.** The plug-in (`pipeline/languages/kotlin.py`) maps Kotlin onto Java's shapes (`java.py`):
- classes, interfaces, enums and annotation classes become Class, Interface, Enum and Interface nodes, as in Java.
  An `object` and a `companion object` are Classes (metadata `object` / `companion`). A companion without a name is
  `Companion`, as the compiler names it;
- a member `fun` is a Method `{Type}.{name}`, and a top-level `fun` a Function `{name}`. An extension function names
  its receiver type, `{Receiver}.{name}` (metadata `receiver`). The compiler's own symbols name it this way
  (`shop/String#shout().`), so `callers String.shout` finds it;
- constructors are Methods named after their class, as in Java. That covers the primary constructor where the header
  declares one (`class Cart(..)`, `class Base protected constructor()`) and each `constructor(..)`. A class or object
  with no constructor in its source has no constructor node, just as Java's implicit constructors have none;
- a constant is what compiles to a static final field: a `const val`, a plain `val` (no getter of its own) at the top
  level, in an `object` or in a companion, and an enum entry;
- a class's own properties are not symbols (Java's instance fields are not either), and neither are `var`s, extension
  properties or type aliases.

Overloads carry erased parameter types (`Cart.add(Item,Int)`), as in Java. An `expect` declaration and its `actual`
are two nodes, one per file, sharing one qualified name (metadata `modifiers` says which is which).

**Oracle.** scip-java 0.14.2 bundles a Kotlin indexer built on the Kotlin Analysis API
(`org.scip_code.scip_java.kotlin_analysis.MainKt`), the same one `scip-java index` runs for a Gradle Kotlin project.
It runs from the coursier cache, with no build tool: it is given a project's JVM source sets as one module, with the
Kotlin standard library on the classpath, and `scip-java aggregate` merges its shards (the commands are under
Evidence). The scorer is the shared one (`eval/scip_oracle.py`). Its Kotlin profile (`eval/oracle/kotlin_scip.py`)
counts a definition as a symbol when the identifier at its position is its own name. That one rule leaves out everything
the compiler synthesises: a data class's `copy`, `componentN` and `equals`, property getters (which display as the
property's name), and an object's `INSTANCE`.

**L1 only.** Calls are not traced yet, so every Kotlin symbol carries `calls_traced: False`
([0006](0006-calls-traced-below-l3.md)), and dead code leaves Kotlin alone.

## Alternatives

- **A model of Kotlin's own (properties as nodes, objects as their own kind).** It is more faithful, but every
  consumer would need a second shape for JVM code: queries, dead-code roots, precise mode's language row. Java's
  shapes already hold Kotlin's declarations, with metadata for what differs.
- **Top-level functions as Methods of the file facade class (`CartKt.total`).** This is what Java code sees, but no
  Kotlin source spells it, and the Kotlin compiler's own symbols do not use it.
- **Extension functions as plain Functions named `total`.** This loses the receiver, and two extensions of one name on
  different types would clash in a file.
- **The Gradle build as the oracle (scip-java through Gradle, or kotlinc + scip-kotlin).** This needs network and a
  build tool. The bundled indexer is the same analysis without them, and its scope is set by the source dirs passed.

## Evidence

scip-java 0.14.2's Kotlin indexer on Temurin 17.0.21.1, with the Kotlin standard library 2.4.21 that scip-java's own
classpath brings, over each project's JVM source sets. For okio:

```bash
cs fetch --classpath org.scip-code:scip-java:0.14.2 > cp.txt  # coursier
java -cp "$(cat cp.txt)" org.scip_code.scip_java.kotlin_analysis.MainKt --sourceroot okio --targetroot shards \
  --classpath kotlin-stdlib-2.4.21.jar --jdk-home "$JAVA_HOME" \
  okio/okio/src/{commonMain,zlibMain,systemFileSystemMain,nonJsMain,jvmMain}
java -cp "$(cat cp.txt)" org.scip_code.scip_java.ScipJava aggregate --output index.scip shards
code-intel build --repo okio --db out/graph.db
python -m eval.oracle.kotlin_scip --index index.scip --repo okio --graph out
```

kotlinx.coroutines is indexed the same way over `kotlinx-coroutines-core/{common,concurrent,jvm}/src`.

| | okio 3.18.2 (9403a09) | kotlinx.coroutines 1.11.0 (8564f65) |
|---|---|---|
| Documents indexed | 96 | 169 |
| Definitions recall | 0.980 (1,249 / 1,275) | 0.983 (2,297 / 2,337) |
| Definitions precision | 0.788 (1,249 / 1,585) | 0.971 (2,297 / 2,365) |
| Precision, the second half of each `expect`/`actual` pair set apart | 0.983 (1,249 / 1,270) | 0.992 (2,297 / 2,316) |

- **The halves.** The compiler gives an `expect` declaration and its `actual` one symbol; the graph has a node for each
  (315 on okio, 49 on kotlinx.coroutines). 21 and 19 extra nodes remain. Which half the indexer records first varies
  from run to run, and the shared scorer keeps a symbol's first definition: scored at that half, two runs of the same
  job read okio's recall as 0.980 and 0.945. So the Kotlin scorer counts a symbol found when the graph has either
  half.
- **The misses** are the grammar's (tree-sitter-kotlin 1.1.0), not the model's. A soft keyword used as a name fails
  the parse, and the declarations around it are lost: on okio, 20 in `ByteString.kt` (a `get(..)` call on the line
  after a local `val`) and 6 in `CipherSource.kt` (an assignment to a variable named `final`); on kotlinx.coroutines,
  28 in `Semaphore.kt` (an argument named `suspend`). 8 in kotlinx.coroutines' `LockFreeLinkedList.kt` and 4 elsewhere
  are not yet traced. Three other misreads are recovered or masked (`docs/kotlin.md`); together they found 4
  definitions on okio and 57 on kotlinx.coroutines, and lost none.
- **Calls and imports** are not produced at L1, so every call in the index is unmatched. Its call count moves between
  runs (okio 1,016 and 1,109), since a call is read from whichever half the indexer records first.
- **Cost**, one build on a Linux server: parsing okio's 313 Kotlin files takes 0.4 s of a 1.5 s build, and
  kotlinx.coroutines' 1,039 files 0.7 s of 2.3 s.

## Consequences

- Kotlin files are parsed in every build that contains them. A repository with no `.kt` file builds as before.
- The grammar (tree-sitter-kotlin 1.1.0, MIT) is a dependency, like tree-sitter-java. Without it the build skips Kotlin
  with a note.
- The grammar does not parse a `fun interface` body: such an interface is a node, but its method is lost.
- L2 (imports) and L3 (calls) follow on this model. Constructor calls (`Cart(0)`) then link the constructor node, or
  nothing for a class with no constructor in its source, as in Java.
- Precise mode needs one more row in its language table for `.kt`: the indexer's symbols are scip-java's, with
  `<init>` constructors.
