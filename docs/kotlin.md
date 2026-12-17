# Kotlin

Kotlin is a built-in language plug-in (`pipeline/languages/kotlin.py`, grammar tree-sitter-kotlin, MIT). It runs on the
root repository by default and is skipped with a note when the grammar is not installed. It currently stands at
**L1**: symbols with their line spans. Calls are not traced yet, so Kotlin symbols carry `calls_traced: False` and dead
code leaves them out ([decision 0006](decisions/0006-calls-traced-below-l3.md)).

## What the graph holds

Kotlin takes the Java graph's shapes ([Java](java.md)), so one query reads both languages of a JVM project
([decision 0058](decisions/0058-kotlin-symbols-on-the-java-graph-model.md)).

| Kotlin | Graph node | Example id |
|---|---|---|
| `class`, `data class`, `sealed class`, `inner class` | Class (modifiers in metadata) | `Cart.kt:Cart:Class` |
| `interface`, `enum class`, `annotation class` | Interface, Enum, Interface (metadata `annotation_type`) | `Catalog.kt:Size:Enum` |
| `object`, `companion object` | Class (metadata `object`, `companion`; a companion with no name is `Companion`) | `Cart.kt:Cart.Companion:Class` |
| member `fun` | Method | `Cart.kt:Cart.add:Method` |
| top-level `fun` | Function | `Catalog.kt:lookup:Function` |
| extension `fun Item.describe()` | Function named after its receiver (metadata `receiver`) | `Catalog.kt:Item.describe:Function` |
| primary constructor in the header, `constructor(..)` | Method named after its class (metadata `constructor`, `primary`) | `Cart.kt:Cart.Cart(String):Method` |
| `const val`; a plain `val` at the top level, in an `object` or a companion; an enum entry | Constant | `Cart.kt:Cart.Companion.LIMIT:Constant` |

Overloads carry their erased parameter types (`Cart.add(Item,Int)`), as in Java. A class's own properties, `var`s,
extension properties, type aliases and declarations inside function bodies, lambdas, object expressions or enum entry
bodies are not symbols. An `expect` declaration and its `actual` are two nodes with one qualified name; their
`modifiers` say which is which. Files whose header says "DO NOT EDIT" are skipped.

The grammar, tree-sitter-kotlin 1.1.0, misreads some Kotlin. The plug-in works around what it can:
- **Read wrongly, with no syntax error, and recovered from the tree:**
  - an annotation class with annotations before it, read as an expression;
  - the body of `class C : I by d { .. }`, read as a lambda passed to `d`;
  - a name in backticks, which keeps its backticks in the tree.
- **Fails to parse, so the words that trip it are blanked before parsing.** Blanking keeps every byte offset and line:
  - two or more modifiers or annotations before a primary constructor alone on the line after its class name
    (`class ByteString` / `internal actual constructor(`). The constructor keeps its visibility and loses the rest;
  - an annotation alone on the line before the getter of a property with no declared type.

  A file keeps the blanks only when they make it parse without an error. Where an error remains, blanking moves the
  damage instead of removing it: the rest of a class can float out as top-level functions, which is worse than
  missing them.

Known gaps, where the grammar fails and nothing is recovered: the body of a `fun interface` (the interface is a node,
its method is not), and a soft keyword used as a name: an assignment to a variable named `final`, an argument named
`suspend` (`suspend = { .. }`), or a call to `get(..)` on the line after a local `val`. The rest of the enclosing
declaration's symbols are then lost.

## Accuracy

Graded against the Kotlin compiler's own symbols, from scip-java 0.14.2's Kotlin indexer
([decision 0058](decisions/0058-kotlin-symbols-on-the-java-graph-model.md) has the commands):

| | okio 3.18.2 | kotlinx.coroutines 1.11.0 |
|---|---|---|
| Definitions recall | 0.980 (1,249 / 1,275) | 0.983 (2,297 / 2,337) |
| Precision, the second half of each `expect`/`actual` pair set apart | 0.983 | 0.992 |
| Precision, both halves counted | 0.788 | 0.971 |

The compiler names an `expect` declaration and its `actual` once, the graph twice. The symbol counts as found when
the graph has either half, since which half the indexer records first varies from run to run. The misses come from
the grammar's known gaps above.
