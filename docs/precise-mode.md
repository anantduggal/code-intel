# Precise mode (`build --scip`)

The language plug-ins trace calls with tree-sitter alone: fast, with no environment to set up, but blind where only
types tell the target. In `def checkout(cart): cart.total()` nothing says what `cart` is, so the tracer leaves the call
out rather than guess ([decision 0003](decisions/0003-resolution-tiers-and-confidence.md)). On the PyCG
micro-benchmark that rule keeps precision at 0.887, and recall is 0.406.

Precise mode reads a **SCIP index** that a compiler-grade indexer wrote beforehand, and lays its call edges over the
graph site by site: where the index resolves a call site, its answer wins; everywhere else, the plug-in's edges stay.
The index is an input you pass to one build. The build never runs the indexer, and without `--scip` nothing changes.

```bash
# 1. index the repository, from its root (scip-python, MIT: npm install -g @sourcegraph/scip-python)
scip-python index --project-name shop --output index.scip
#    or, for Java (scip-java, Apache-2.0), from the root of a Maven or Gradle build
scip-java index --output index.scip
# 2. build with it
code-intel build --repo . --scip index.scip
```

TypeScript is parsed from the `--frontend` repository, so index that one, or each package of a monorepo, after
installing its dependencies (scip-typescript, Apache-2.0: `npm install -g @sourcegraph/scip-typescript`). An index
lands where the build mounts the folder it was made in:

```bash
scip-typescript index --cwd web/packages/core --output core.scip
code-intel build --repo . --frontend web --scip core.scip      # placed at frontend/packages/core/
```

The build reports what the index changed and which files it covers (click 8.1.7):

```text
  Precise mode (scip-python 0.6.8, index.scip): 2142 call sites, 1664 edges confirmed, 478 added, 0 replaced, 0 kept; covers 71/71 files (100%) in 0.11 s
```

## What changes in the graph

For every call site of the index whose caller and callee are both symbols of the graph:

| The plug-in had | Result | Edge |
|---|---|---|
| the same edge | **confirmed** | `resolution_tier` becomes `scip`, confidence 1.0; the plug-in's tier stays in `tree_sitter_tier` |
| no edge | **added** | a new `CALLS` edge, tier `scip`, confidence 1.0, `via: scip` |
| an edge from that site to another symbol of the same name: in Python inferred from a receiver's type (`receiver_method`), in other languages any (in Java and TypeScript, unless the index links another call of that caller to it: see below) | **replaced** | the plug-in's edge is removed |
| in a Python file, an edge from that site to another symbol of the same name, bound through the file's own imports and definitions (`same_file`, `import_resolved`) | **kept** | the plug-in's edge stays and the index's is not added |

The last row is the one place where the index does not win. In Python, a name bound twice in a file (one of two
conditional imports, an import shadowed by a later `def`) is called through its last binding at run time. The plug-in
follows the file's bindings in that order, while scip-python follows the first one. Other languages have no such case:
Java names are not rebound, and scip-java is javac, so there the index's choice of overload replaces the plug-in's.

Calls the index does not resolve, and files it has no document for, keep the plug-in's edges. The caller follows the
graph's conventions: a call in a function body comes from that function, a call in a nested function from the
function around it, a call at module level from the file, a call in a class body (decorators of its methods too) from
the class, and `Cart()` reaches the class. The enclosing function is the smallest range around the call, taken from
the index's definitions or the graph's spans. Each covers what the other misses: the graph keeps one node per name,
spanning its last definition, so a property's getter is in the index's ranges only. scip-python records only the first
of several `@overload` definitions, so the real one is in the graph's spans only. Recursive calls are left out, as the
plug-ins leave them out.

### Java

Four rules follow the Java plug-in's graph, which differs from Python's in each:

- **One edge per caller and callee.** The Java plug-in writes one `CALLS` edge per pair, at its first call, with a
  `sites` count. Any call of the pair confirms that edge, and an added pair gets one edge with its own `sites` count.
  The plug-in's edge to another overload of the same name is removed only when the index links none of that caller's
  calls to it: if `run()` calls `add(1)` and `add(2L)`, its edge to `add(long)` is right for the second call.
- **Constructors.** scip-java names a constructor `<init>`; the graph names it after its class. `new Cart(3)` and
  `this(0)` reach the matching constructor node, never the class. A class that declares no constructor has none in
  the graph, so `new Receipt()` links nothing, as in the plug-in.
- **Callers.** A call in a constant's initializer belongs to the constant: an enum constant's arguments, which call
  its enum's constructor, and the methods of an anonymous class assigned to a `static final` field. A call in an
  interface or enum body belongs to that type.
- **A type name is never a call.** The call is the constructor's occurrence. In `new ArrayList<Box<Cart>>()`, `Box`
  before `<Cart>>(` is a type argument, and in `new TypeAdapter<T>() {..}` the name is the anonymous class's
  supertype.

### TypeScript

The TS plug-in writes its graph differently again (decision 0057):

- **One edge per caller and callee, of three types.** The TS plug-in links a call with `CALLS`, a JSX tag with
  `RENDERS` and a hook with `USES_HOOK`, one edge per pair across the three, at the line where the first call's
  expression starts. So any call of a pair confirms the pair's edge, of whichever type, even when a chained call
  (`client` on one line, `.getQueryCache()` on the next) puts the index's name a line below the plug-in's. An added
  pair gets one `CALLS` edge, without a `sites` count, which the TS plug-in does not write.
- **Constructors.** `new Cart(1)` reaches the class, where the plug-in links it, though scip-typescript names Cart's
  constructor when Cart declares one. Calls in a constructor's body belong to the graph's `Cart.constructor`.
- **Components, hooks and arrow functions.** Components and hooks are callers and callees like functions, and
  `const useCart = () => ..`, which scip-typescript calls a term, maps to the plug-in's node of that name.
- **A type name is a call only after `new`.** In `useStore<S extends Store<Cart>>(`, `Store` is a type argument.

Because the overlay runs right after the calls phase, before communities, processes and dead code, every one of
those, and `callers`, `impact` and `trace`, reads the precise edges.

## Coverage: check the line it prints

An index made in an incomplete environment does not fail. It just resolves less. click has its code under `src/`:
indexed without `src` on the import path, scip-python found 484 call edges; with it, 1,720. So the build reports, for
the languages of the index, how many of the graph's files have a document in it, and names some that do not.

- **No document matches a graph file:** the indexer ran somewhere other than the repository root (or, for
  TypeScript, the `--frontend` repository or a folder in it), or on another machine, so its paths do not line up with
  the graph's. Run it there. The line says where an index landed when that is not the root: `index.scip at
  frontend/packages/core/`.
- **A TypeScript monorepo without its dependencies installed:** calls from one package into another resolve only
  when the workspace's packages are installed (`pnpm install` or the like). Each package's own calls resolve anyway.
- **A src layout (Python):** tell the indexer where the packages live with a `pyrightconfig.json` at the root:
  `{"extraPaths": ["src"]}`.
- **Files you expect are missing:** the indexer skipped them (excluded, or a parse error). Its own output says why.

## Freshness

The index is a snapshot of the code when it was made, and its positions are only right for that code.
- **A file changed since indexing is skipped:** every definition its document records must still name its symbol on
  the recorded line. If one does not, the whole document is left out, its plug-in edges stay, and the build names it
  ("Skipped 1 changed since indexing (re-index to use them)").
- **`--scip` needs a full build:** `--incremental` with it is refused.
- **A later `build --incremental` without `--scip`** keeps the precise edges of files that did not change and
  re-traces changed files with their plug-in alone. Run `build --scip` with a new index to restore them.

## Which indexers

The overlay reads any SCIP index: scip-python, scip-java, scip-typescript, rust-analyzer (`rust-analyzer scip .`).
Python, Java and TypeScript are measured (below). Until a language is measured, treat its precise edges as
unmeasured: the mapping from index symbols to graph nodes (overloads, constructors) is checked per language, and Java
and TypeScript each needed rules of their own (above).

**rust-analyzer and scip-java run the project's own code.** `rust-analyzer scip .` starts its build scripts,
procedural macros and any compiler wrapper its `.cargo/config.toml` names. Turning `cargo.buildScripts` and
`procMacro` off with `--config-path` did not stop that (1.100.1). `scip-java index` runs its Maven or Gradle build.
Make such an index only for a project you trust, or in a sandbox. `code-intel build` never starts an indexer.

## How well it works

Measured with scip-python 0.6.8 by `eval/precise_mode.py`. Neither grader is pyright or Jedi, since scip-python is
built on pyright. Each grader indexes every case or repository itself:

```bash
npm install -g @sourcegraph/scip-python                       # MIT
# PyCG micro-benchmark: vitsalis/PyCG at 855432172f91 (Apache-2.0)
git clone https://github.com/vitsalis/PyCG /tmp/PyCG && git -C /tmp/PyCG checkout 855432172f91
uv run python eval/precise_mode.py pycg --bench /tmp/PyCG/evaluation/micro-benchmark/snippets --out pycg.json
# human labels: the labelled repositories at the labels' commits (eval/labels/README.md)
git clone -q --depth 1 --branch 8.1.8 https://github.com/pallets/click /tmp/src/click
git clone -q --depth 1 --branch v13.9.4 https://github.com/Textualize/rich /tmp/src/rich
git worktree add /tmp/src/code-intel d5d1d2c
uv run python eval/precise_mode.py labels --src /tmp/src --out labels.json
```

| Grader | tree-sitter alone | with `--scip` |
|---|---|---|
| PyCG micro-benchmark, CALLS precision / recall (696 cases, 1,503 edges) | 0.887 / 0.406 | 0.877 / 0.463 |
| human labels: symbols labelled alive because something calls them, that have a caller (69) | 55 | 65 |
| human labels: receiver calls labelled correct, linked (35) | 34 | 34 |

- **What the index adds:** methods found through the MRO and `super()`, calls on values whose class the source does
  not state, and calls through type hints.
- **What it loses:** no correct edge of the tree-sitter graph, on either grader.
- **What it costs in the build:** 0.11 to 0.27 s to read the index (click, rich, code-intel). On click 8.1.7 the build
  goes from 1.19 to 1.35 s.

### Java

Measured with scip-java 0.14.2 on commons-lang 3.20.0 and gson 2.13.2. Each index was made by scip-java's javac
plug-in over the main sources: the plug-in that `scip-java index` runs inside Maven or Gradle. Test sources were not
indexed, so the index covers 259 of commons-lang's 527 Java files and 84 of gson's 258.

No Java grader plays the PyCG micro-benchmark's part. JCG's Java cases annotate run-time targets, and most of them
test reflection, serialization or invokedynamic, which no static indexer resolves. So Java has three measures, and
only the third is independent of javac.

**Agreement with javac:** the Java oracle's score of a build without and with the index. scip-java is javac, and the
overlay takes its answers, so this shows that the answers reach the graph intact, not that they are right:

```bash
code-intel build --repo commons-lang --db plain/graph.db
code-intel build --repo commons-lang --db precise/graph.db --scip index.scip
uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph plain
uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph precise
```

| CALLS recall / precision | tree-sitter alone | with `--scip` |
|---|---|---|
| commons-lang (4,712 javac calls) | 0.974 / 0.996 | 0.999 / 0.999 |
| gson (1,330 javac calls) | 0.989 / 0.970 | 1.000 / 0.970 |

The precision left is the plug-in's `anonymous_subclass` edges (`new T() {..}` to `T`'s constructor), which are true
at run time and absent from SCIP. With them set apart, precision is 1.000 and 0.999. The oracle counts a method
reference `recv::m` as a call ([decision 0059](decisions/0059-java-calls-include-method-references.md)). Of
commons-lang's 5 calls left, 4 are references to overloaded names: the overlay keeps the plug-in's reference edges
but does not read a reference as a call yet, so it cannot add javac's choice. The fifth is `JavaVersion`'s enum body
calling its constructor, which the oracle attributes to the enum.

**What the overlay does** (`uv run python eval/precise_mode.py index --repo commons-lang --scip index.scip --out
commons-lang.json`):

| | commons-lang | gson |
|---|---|---|
| index call sites in graph symbols | 5,056 | 1,509 |
| confirmed | 4,900 | 1,489 |
| added (new edges) | 156 (154) | 20 (15) |
| replaced | 11 | 0 |
| callees with no graph node | 0 | 0 |

**Checked by reading the source:** every replaced edge, a seeded sample of 30 of commons-lang's 154 new edges (the
command's `sample_of_new_pairs`, `--seed 0`), and all 15 of gson's. All are correct.
- **Replaced:** 9 are calls of `ExceptionUtils.throwUnchecked`, where both overloads apply and javac picks the more
  specific `<T extends Throwable>`, while the plug-in picked `<T>`. The other two are `getIfNull(duration,
  Duration.ZERO)` (a `Duration` is not a `Supplier`) and a call that the plug-in had linked to its own method.
- **Added:** overloads the plug-in left tied or did not match, such as `IntFunction` against `Supplier` for a lambda;
  calls on lambda parameters, whose types only javac infers; enum constants calling their enum's constructor; and
  calls in anonymous classes assigned to constants.

**What it costs in the build:** on commons-lang the index command took 0.47 s to read the index and 0.48 s for the
overlay, against 4.6 s for the language phases (one run, on a loaded machine).

### TypeScript

Measured with scip-typescript 0.6.2 on the repositories decision 0050 measured the TS plug-in on, against the same
TypeScript checker truth tables: a `ts.createProgram` walk resolving every call, `new` and JSX site, which
`eval/oracle/ts_calls_oracle.mjs` writes (`eval/oracle/ts_truth.py` describes the table). Like javac for Java, the
checker is the one scip-typescript runs, so this shows the index's answers reach the graph intact. Each package was
indexed in its own folder, with no dependencies installed:

```bash
node eval/oracle/ts_calls_oracle.mjs query --tsconfig packages/query-core/tsconfig.json \
  --tsconfig packages/react-query/tsconfig.json --typescript TS_DIR --out query.tsv
scip-typescript index --cwd query/packages/query-core --output query-core.scip
scip-typescript index --cwd query/packages/react-query --output react-query.scip
code-intel build --repo empty --frontend query --db plain/graph.db
code-intel build --repo empty --frontend query --db precise/graph.db --scip query-core.scip --scip react-query.scip
uv run python -m eval.oracle.ts_truth --graph precise --truth query.tsv --under packages/query-core/src --under packages/react-query/src
```

`TS_DIR` is the folder of the `typescript` 6.0.3 package. `empty` is an empty git repository: TypeScript is parsed
from the `--frontend` repository.

| function-to-function calls, recall / precision | tree-sitter alone | with `--scip` |
|---|---|---|
| TanStack query v5.62.0, query-core and react-query (445 calls) | 0.978 / 1.000 | 0.984 / 1.000 |
| held out: query's vue-query, solid-query, query-persist-client-core (174) | 0.966 / 1.000 | 0.966 / 1.000 |
| held out: jotai v2.10.0 (81) | 0.926 / 1.000 | 0.938 / 1.000 |
| zustand v5.0.3 (17) | 1.000 / 1.000 | 1.000 / 1.000 |

The TS plug-in already agrees with the checker almost everywhere (decision 0050), so the index mostly confirms: on
query-core it confirms 383 of 386 call sites and adds 3 edges, all in the truth (`uv run python eval/precise_mode.py
index --repo empty --frontend query --scip query-core.scip --out query-core.json`). The 7 calls still missed on query
are calls of function-valued class fields (`this.#cleanup?.()`, and a `fetch!:` field that retypes an inherited
method), which the table attributes to the class.

**Checked by reading the source:** all 4 added edges (3 on query, 1 on jotai) are right. Three are calls on callback
parameters, whose type only inference gives (`newObservers.map((observer) => observer.getCurrentResult())`); one is a
generic call, `isPromise<Value>(value)`.

**What it costs in the build:** 0.01 to 0.18 s per index for the overlay (the `index` command's `seconds`).

## Limits

- **Value flow:** a SCIP index records what each name resolves to, not where values go. In `h = f; h()` the index
  links `h` to the variable `h`, not to `f`. Of the PyCG micro-benchmark edges that even the union of both edge
  sets misses, more than half (436 of 787) are of this kind: assigned and returned functions, lambdas, and dicts and
  lists of functions.
- **Callees that are not graph nodes**, such as nested functions and lambdas, are counted in the overlay's stats
  (`unmapped_callee`) and get no edge. A Java class's implicit default constructor is counted apart
  (`implicit_constructor`).
- **Java test sources** are covered only when the index includes them: `scip-java index` run through the build tool
  indexes every source set it compiles.
- **Cost:** making the index takes seconds to minutes (scip-python: 7 to 17 s on click, rich and code-intel), outside
  the build. Reading it inside the build takes a fraction of a second (below).

Why an overlay, and not the index alone or a type checker inside the build:
[decision 0055](decisions/0055-precise-mode-scip-overlay.md). Why Java and TypeScript need rules of their own:
[decision 0056](decisions/0056-precise-mode-jvm-rules.md) and
[decision 0057](decisions/0057-precise-mode-typescript-rules.md).
