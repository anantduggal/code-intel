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

Known gap: the grammar (1.1.0) does not parse the body of a `fun interface`. The interface is a node, but its method
is not.

## Accuracy

ACCURACY
