# Java

Java is a built-in language plug-in (`pipeline/languages/java.py`, grammar tree-sitter-java, MIT). It runs on the
root repository by default and is skipped with a note when the grammar is not installed. It currently stands at
**L3**: symbols, imports and calls. Dead-code verdicts for Java wait for L4, when entry points (`main`, JUnit,
Spring, ServiceLoader) and overrides are modelled. Until then, Java symbols carry `dead_code_roots: False`: they have
no `dead_status` and count as alive, while communities, callers, impact and trace use their calls ([decision 0012](decisions/0012-dead-code-roots-before-dead-code.md)).

## What the graph holds

| Layer | What | Where it comes from |
|---|---|---|
| Symbols (L1) | classes, records, interfaces, annotation types, enums (nested too); methods, constructors, annotation elements; constants (`static final` fields, interface fields, enum constants) | the vendored tags query plus `queries/java.scm` |
| Imports (L2) | file → file for imports of repository types (single-type, nested, static, and `a.b.*` limited to the types the file names); file → one ExternalModule per external package | `JavaPlugin.resolve_imports` |
| Calls (L3) | method calls, `new`, `this(..)` / `super(..)`, from methods, constructors, constant and field initializers and initializer blocks | `java_calls.JavaIndex` |

Overloads get distinct nodes: `Discounts.apply(int)` and `Discounts.apply(double)`. Local and anonymous classes are
not nodes. A call inside one, or inside a lambda, belongs to the member around it.

## How calls are resolved, and why

Call sites come from the same tree-sitter pass as the symbols, so no file is parsed twice. Resolution runs after every
file is indexed, because a call's target can live in any file.

- **The receiver's static type.** It can come from a local or parameter (`var` takes its initializer's type), a field
  (inherited ones too), a type name (a static call), a field chain, the return type of a resolved call, a cast, `new`,
  or `this`/`super`. The target is the most derived declaration in the receiver's type or its supertypes. Like javac,
  this links the declared method, not the run-time override.
- **Generic JDK types type their values.** A call on a `List<Cart>`, a `Map<String, List<Cart>>`, an `Optional<Cart>`
  or an `Iterator<Cart>` is a JDK call and is not linked. Its value is typed from the receiver's type arguments, so the
  next call in the chain is linked: `carts.get(0).total()` reaches `Cart.total`, through a field, a local, a nested
  map or a repository method's declared return. A table in `java_jdk.py` (`GENERIC_RETURNS`) says which of the type
  arguments a method returns; a JDK subtype finds its base type's entries (an `ArrayList` is a `List`). A wildcard
  with no upper bound (`? super Cart`, `?`) and a raw type type nothing.
- **So do the repository's own generic types.** `get()` returning `T` on a `Box<Cart>` is a Cart, and `List<T> all()`
  is a `List<Cart>`. The receiver must be declared as the method's own class: a subclass that fixes the argument
  (`class CartBox extends Box<Cart>`) is not followed, and a method's own type variable (`<R> R convert()`) types
  nothing.
- **Overloads follow Java's rules (JLS 15.12.2)**, not a string match on the method name:
  - an argument either passes to a parameter (exactly, by widening, by boxing) or rules the overload out;
  - overloads applicable without boxing or varargs beat those that need them;
  - the most specific applicable overload wins.

  Argument types come from literals, declarations, the fields and return types of repository code, and a small table
  of JDK facts: the supertypes of common JDK types, and return types such as `toString()` → String. A type variable
  stands for its bound (`<B extends Appendable>`) where Java checks it that way.
- **A call that fits no more keeps its link.** `price(1)` stands there, and `price` takes two arguments now: Java looks for the name first and
  refuses the call then (JLS 15.12.1), so the call is linked to the one method of the name, and `diff-impact` says who breaks. Nothing is
  linked where the type can have another one that no file of the project shows: a base outside the project, a file that uses Lombok or
  has a syntax error, what an enum, a record or `Object` has by itself.
- **Ties link nothing.** When the argument types the graph knows cannot single out one overload, the site is counted
  (`ambiguous_overload` in the `build --verbose` log), not linked. On commons-lang, linking every tied overload cost 5 points of
  precision for 1.5 points of recall. A wrong caller in `callers` or `impact` reads as fact, while a missing one is a
  counted gap.
- **Method references are calls** ([decision 0059](decisions/0059-java-calls-include-method-references.md)).
  `this::m`, `super::m`, `Type::m`, `expr::m` and `Type::new` link through their receiver, as a written call would.
  Their arguments are not written, so an overloaded name, or a type with two constructors, links nothing
  (`ambiguous_method_reference`). An edge that only references make has `via: method_reference`.
- **Calls into the JDK and libraries are counted, not linked**, because their targets are not in the graph.
  `new T() { .. }` links T's constructor, because the anonymous class's implicit constructor calls it (edge metadata
  `via: anonymous_subclass`).

Tiers: `same_file` 1.0 (a call in its own file), `import_resolved` 1.0 (static calls, static imports and constructors
across files), `receiver_method` 0.8 (typed receivers; 0.9 for an inherited bare call). The edge metadata `via` says
which rule linked it.

## Accuracy

Measured against scip-java 0.14.2, which is compiler-grade: javac's own symbol resolution, run by scip-java's javac
plug-in over the main sources. Scored with the shared SCIP oracle (`eval/scip_oracle.py`, Java profile), where a
method reference `recv::m` is a call, as scip-java records it. commons-lang's main sources hold 25 of them; the
plug-in links 21, all right, and leaves out 4 overloaded names. gson's have none into its own code.

| Repository (pinned) | CALLS recall | CALLS precision | Definitions R / P | Imports R / P |
|---|---|---|---|---|
| commons-lang 3.20.0, 259 main files, 4,712 oracle calls | 0.975 | 0.996 | 0.997 / 0.993 | 1.000 / 0.996 |
| gson 2.13.2, 84 main files, 1,330 oracle calls | 0.991 | 0.970 (0.999 with the 40 `anonymous_subclass` edges set apart) | 1.000 / 1.000 | 1.000 / 0.993 |

With a scip-java index, precise mode (`code-intel build --scip`) lays javac's answers over these edges: CALLS recall
is 0.999 on commons-lang and 1.000 on gson, and the calls fixed are checked by reading the source
([precise mode](precise-mode.md)). The 4 overloaded method references are not filled in yet: the overlay does not read
a reference as a call.

The oracle has no `anonymous_subclass` edges, so it counts all 40 of gson's as wrong. They are true at run time,
which is why they are kept and reported apart. Most calls left out are calls of an overloaded
method where the plug-in did not pick javac's overload: 98 of commons-lang's 117, 30 of them passing a
lambda or a method reference.

## Cost

On commons-lang (527 files), Java parsing with call-site collection takes 1.8 s and call resolution 0.3 s. The
CALLS edges (15,161) and the 1,850 Java communities they make possible take the graph from 14,445 to 40,342
edges. A full build goes from 4.9 s to 5.6 s.

## Not yet

- **L4:** dead-code roots (`main`, JUnit/TestNG, Spring stereotypes and `@Bean`, ServiceLoader) and override links.
- **Generics:** type arguments are not followed through a subclass that fixes them (`class CartBox extends
  Box<Cart>`), through streams or lambdas' parameters, or into `for (var c : carts)`.
- **Lambdas:** a call through a lambda has no target (a lambda body's own calls do). A method reference to an
  overloaded name links nothing until the target functional interface is typed.
- **Incremental builds:** a `.java` edit falls back to a full build.
