# Concepts

## The graph

`code-intel build` turns a repository into a directed graph: **nodes** for code entities and **edges** for the
relationships between them. The graph is stored in a SQLite file next to a
BM25 index and a symbol index, all under `.code-intel/`.

Every node has an id of the form `path:qualified.name:Kind`, for example `src/click/core.py:Context.invoke:Method`.

| Node kind | What it is |
|---|---|
| `File`, `Folder` | the repository tree (tracked files only) |
| `Function`, `Method`, `Class`, `Constant` | definitions, in every language a plug-in covers |
| `Field` | what a class keeps under a name: declared in its body, or first set by `self.x = ...` in a method. In TypeScript and JavaScript also a member of an interface, of an object type, of an enum or of a validator's object (`z.object({...})`), with its written `type` and `default`. Python: whose field `order.total` is, the types in the code say, or a type checker where one is asked (`CODE_INTEL_CHECKER`, [configuration](configuration.md)) |
| `Variable` | a name that a statement at the top of a Python file sets and that is not written in capitals: `router = APIRouter()`, also in an `if`, a `for`, a `with` or by `:=`. Like a field it is there for who reads and who sets it: found by its name, `router` or `shop/users.py:router`, and in no search, group or list of dead code |
| `Interface`, `TypeAlias`, `Enum` | type definitions |
| `Component`, `Hook` | React components and hooks (TS/TSX) |
| `ExternalModule` | a package imported from outside the repository |
| `Endpoint`, `Workflow`, `Activity` | entry points found by framework rules (HTTP routes, workflow engines) |
| `APICall` | a frontend call to a backend endpoint |
| `Community` | a cluster of symbols that call each other (Leiden) |
| `Process` | an execution flow from an entry point |

| Edge type | Meaning |
|---|---|
| `CONTAINS`, `DEFINES` | folder → file → symbol; class → method; def → a def nested in it (`outer.inner`) |
| `IMPORTS` | file → file or external module |
| `CALLS` | caller → callee, with a resolution tier and the call line |
| `EXTENDS`, `IMPLEMENTS` | subclass → base (of a class with several in Python, TypeScript, C++ and Rust, `metadata.nth_base` counts them in their order, from 1 at the second); class → protocol or interface |
| `USES_TYPE` | symbol → type used in its annotations |
| `READS`, `WRITES` | who takes the value of a field or of a `Variable`, and who sets one, a constant of Python or a package variable of Go, with every line and the value as written. `callers`, `impact` and `context` of a field and the [explorer](explorer.md) show them; search and dead code leave them and `Field` out |
| `ROUTES_TO` | endpoint → handler |
| `MEMBER_OF`, `STEP_IN_PROCESS` | symbol → community; symbol → process |
| `COUPLED_WITH` | files that change together in git history |
| `CALLS_ENDPOINT`, `RENDERS`, `USES_HOOK` | API calls and React structure |

### Python files a grammar cannot read

CPython decides what is Python. The tree-sitter grammar the build parses with lags the language in places: it rejects
a starred bracketed item in a bare tuple (`return 1, *[x for x in y]`), which CPython accepts, and its error recovery
then swallows the statements after the error. When tree-sitter rejects a file that CPython parses, the build edits
the source until tree-sitter reads it, one statement at a time and the least edit first, keeping every line and column:

1. the `*` of each starred expression in the statement becomes a space, so every name and call in it stays;
2. else a `for`, `while` or `with` header becomes `if 0:`, so its body stays;
3. else the statement becomes `0` padded with spaces, so the code around it stays.

The File node lists each edit in `metadata.parse_gaps` as `[first line, last line, how]`, where `how` is
`unstarred`, `header` or `blanked`. A file CPython rejects too is not Python and stays out of the graph;
`code-intel review` names it with CPython's own error.

## How far to trust a call edge: resolution tiers

Each `CALLS` edge records how it was resolved (`resolution_tier`) and a confidence:

| Tier | Confidence | How |
|---|---:|---|
| `same_file` | 1.0 | a plain call to a definition in the same file |
| `import_resolved` | 1.0 | a call through an import the resolver followed to its definition |
| `receiver_method` | 0.8 | a method call on `self`/`cls`, or on a receiver whose type the code declares: an annotation, `x = T(...)`, a return annotation (`make().m()`), a typed attribute (`self.console.print()`), a test's parameter by the pytest fixture of its name |
| `override_dispatch` | 0.6 | the same call also reaching each in-repo override of the method in a subclass of the declared type; and `self.m()` where no base has `m`, reaching each subclass's `m`, or the class that the attribute `m` holds (`storage_class = FileStorage`) |
| `fixture` | 1.0; 0.6 for one of several that `request.getfixturevalue(name)` can name | a test, or a pytest fixture, to each fixture that pytest runs for it: a parameter of its name, `@pytest.mark.usefixtures`, `request.getfixturevalue`, or `autouse=True` |
| `used_on_value` | 0.6 | a call on a value that nothing gives a type (`def pay(cart): cart.total()`), to each class that has everything the code uses on it, unless a type of Python fits as well ([decision 0168](decisions/0168-a-value-without-a-type-is-each-class-that-has-what-is-used.md)) |
| `global_fuzzy` | 0.5 | a last-resort match on the name alone |

A call the resolver cannot place is left out rather than guessed. `eval/jedi_calls.py` grades every edge
against Jedi, a static resolver; [Benchmarks](benchmarks.md) has the current precision.

Why the tracer leaves a call out rather than guess: [decision 0003](decisions/0003-resolution-tiers-and-confidence.md).

## Layers

The build runs in stages (`code-intel build --verbose` prints them):

1. **Structure**: walk tracked files, parse each one with tree-sitter, resolve imports and calls.
2. **Semantics**: entry points, heritage (`EXTENDS`/`IMPLEMENTS`), type use, API calls.
3. **Graph-global analysis**: communities, processes, dead code and coupling. These read the whole graph, so an
   incremental build reruns them after every change of a source file.
4. **Indexes**: the database load, the BM25 and symbol indexes, and optional embeddings.

Why per-file facts and whole-graph analysis have different update rules: [decision 0004](decisions/0004-layer-1-and-layer-2.md).

## Dead code

Every symbol gets a `dead_status`:
- `alive`, with the reason: a live caller, a framework decorator, the public API, a protocol method, a test;
- `dead`: nothing live reaches it;
- `suspected`: only a weak signal keeps it, or it may have a use that the repository does not show, such as a decorator of a library;
- `deprecated`.

`dead_reason` says why. The `dead_code` tool and the generated docs show both.

How dead code is graded: [decision 0007](decisions/0007-dead-code-bars-and-the-deletion-oracle.md). Why symbols of a language whose calls are not traced yet are never called dead: [decision 0006](decisions/0006-calls-traced-below-l3.md).

## Freshness

The build writes a manifest of file hashes and the commit it saw. `--incremental` compares the tree with it, then
re-parses changed files and the files that depend on them. It falls back to a full build when too much changed
or the manifest no longer matches. MCP tools report when the graph is behind `HEAD`.

The same input always gives the same answer, byte for byte: [decision 0008](decisions/0008-deterministic-outputs.md).

## Scope

Tools accept `scope`: `be` (the main repository, every language in it) or `fe` (a frontend repository given with the
deprecated `--frontend`, mounted under `frontend/`).
