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
# 2. build with it
code-intel build --repo . --scip index.scip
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
| an edge from that site to another symbol of the same name: in Python inferred from a receiver's type (`receiver_method`), in other languages any | **replaced** | the plug-in's edge is removed |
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

Because the overlay runs right after the calls phase, before communities, processes and dead code, every one of
those, and `callers`, `impact` and `trace`, reads the precise edges.

## Coverage: check the line it prints

An index made in an incomplete environment does not fail. It just resolves less. click has its code under `src/`:
indexed without `src` on the import path, scip-python found 484 call edges; with it, 1,720. So the build reports, for
the languages of the index, how many of the graph's files have a document in it, and names some that do not.

- **No document matches a graph file:** the indexer ran somewhere other than the repository root, so its paths do
  not line up with the graph's. Run it from the root.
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
Only Python is graded so far (below); Java and TypeScript come next. Until a language is graded, treat its precise
edges as unmeasured: the mapping from index symbols to graph nodes (overloads, constructors) is checked per language.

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

## Limits

- **Value flow:** a SCIP index records what each name resolves to, not where values go. In `h = f; h()` the index
  links `h` to the variable `h`, not to `f`. Of the PyCG micro-benchmark edges that even the union of both edge
  sets misses, more than half (436 of 787) are of this kind: assigned and returned functions, lambdas, and dicts and
  lists of functions.
- **Callees that are not graph nodes**, such as nested functions and lambdas, are counted in the overlay's stats
  (`unmapped_callee`) and get no edge.
- **Cost:** making the index takes seconds to minutes (scip-python: 7 to 17 s on click, rich and code-intel), outside
  the build. Reading it inside the build takes a fraction of a second (below).

Why an overlay, and not the index alone or a type checker inside the build:
[decision 0055](decisions/0055-precise-mode-scip-overlay.md).
