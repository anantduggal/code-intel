# 0058. Kotlin's symbols take the Java graph's shapes, and are graded against the Kotlin compiler's own symbols

**Status:** Accepted (Kotlin plug-in, L1).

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
Gradle and Maven Central, which the lanes do not have.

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
It runs offline from the coursier cache, with no build tool. `tools/scip_kotlin_local.sh` in the lane passes it a
project's JVM source sets as one module, with the Kotlin standard library on the classpath, then aggregates the
shards. The scorer is the shared one (`eval/scip_oracle.py`). Its Kotlin profile (`eval/oracle/kotlin_scip.py`) counts
a definition as a symbol when the identifier at its position is its own name. That one rule leaves out everything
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

EVIDENCE

## Consequences

- Kotlin files are parsed in every build that contains them. A repository with no `.kt` file builds as before.
- The grammar (tree-sitter-kotlin 1.1.0, MIT) is a dependency, like tree-sitter-java. Without it the build skips Kotlin
  with a note.
- The grammar does not parse a `fun interface` body: such an interface is a node, but its method is lost.
- L2 (imports) and L3 (calls) follow on this model. Constructor calls (`Cart(0)`) then link the constructor node, or
  nothing for a class with no constructor in its source, as in Java.
- Precise mode needs one more row in its language table for `.kt`: the indexer's symbols are scip-java's, with
  `<init>` constructors.
