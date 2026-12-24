# 0057. Precise mode follows the TS graph's conventions, and places an index in the repository it was made in

**Status:** Accepted (TypeScript and JavaScript). Refines [0055](0055-precise-mode-scip-overlay.md) and
[0056](0056-precise-mode-jvm-rules.md).

The rule of one edge for each pair is gone since 2026-12-23: the TS plug-in writes one edge for each call, with the line and
column of the name that is called, and the overlay settles each call there. The other rules hold.

## Context

The TS plug-in parses only the `--frontend` repository, which the graph mounts at `frontend/`. scip-typescript
records paths relative to the folder it ran in, and a monorepo is indexed one package at a time. So no index document
matched a graph file, and precise mode did nothing for TypeScript.

With the paths lined up by hand, the overlay of 0055 and 0056 damaged the TS graph on TanStack query's query-core
(v5.62.0, scip-typescript 0.6.2), because the TS plug-in writes its graph differently from both the Python and the
Java plug-ins ([decision 0050](0050-ts-calls-binding-table.md)):
- **One edge per pair, across three edge types.** It writes one edge per (caller, callee) across `CALLS`, `RENDERS`
  (a JSX tag) and `USES_HOOK` (a hook; at that time from the parser, with no line). The edge sits where the first call's expression
  starts, which for a chained call is a line above the callee's name. So 41 of the 44 edges the overlay added repeated
  a pair the plug-in had already linked.
- **Constructors.** `new C()` links to the class. scip-typescript names C's constructor, when C declares one, so 8
  such calls found no node.
- **Components, hooks and arrow functions.** Components and hooks are their own node kinds. scip-typescript calls
  `const useCart = () => ..` a term, not a function, so on react-query only 12 call sites mapped.
- **Type arguments.** `Store` in `useStore<S extends Store<Cart>>(` was read as a call, since it is followed by `<..>(`
  (19 such names on zustand).

## Decision

- **Placement.** Every SCIP index records a folder (`project_root`). The overlay places an index in the repository
  the build mounts that holds the folder, the deepest one, with the folder's path inside it as a prefix: an index of
  `web/packages/core` built with `--frontend web` lands at `frontend/packages/core/`. The folder is a hint, not a
  fact: scip-java's aggregate step records the folder it ran in, whatever the paths are relative to. So the overlay
  also tries that repository's top and the root repository's top, and takes the place where the most documents are
  graph files, in that order on a tie. An index made on another machine is the root repository's, as before. The
  coverage line counts the files under the prefix and names where the index landed.
- **The TS rules are a row of the overlay's language table, for `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs` and `.cjs`:**
  - the call edge types are `CALLS`, `RENDERS` and `USES_HOOK`, and the plug-in writes one edge per pair, as Java's
    does: any call of the pair confirms its one edge, of whichever type, and an added pair gets one `CALLS` edge;
  - unlike Java's, there is no `sites` count, since the TS plug-in writes none;
  - a constructor's calls reach its class, and calls in its body belong to the graph's `C.constructor` node;
  - components and hooks are symbols, and terms (consts) are definitions that can map to them;
  - a type name is a call only after `new`.
- **Java's per-pair rule now comes from the same table.** Before, it keyed on an edge's `sites` key. Every CALLS edge
  of the Java plug-in carries one (15,161 on commons-lang, 7,583 on gson), so Java's results are unchanged.

## Alternatives

- **Index from the root repository, with paths rewritten by the user.** It pushes the mount, an internal layout, onto
  every user. The indexer already records where it ran.
- **Add `CALLS` edges where the plug-in wrote `RENDERS` or `USES_HOOK`.** Every hook call would have two edges, and
  `callers` would list each caller twice.
- **Send `new C()` to the constructor, as in Java.** The TS plug-in, the TS oracle's table and every reader of the
  graph send it to the class. Two conventions in one graph would split a class's callers.

## Evidence

TypeScript checker truth tables, the ones decision 0050 measured the plug-in with, on a build without and with
`--scip`. A table holds the checker's binding of every call, `new` and JSX site. `eval/oracle/ts_calls_oracle.mjs`
writes it, walking a `ts.createProgram` that resolves each site with `checker.getSymbolAtLocation`, following aliases
(TypeScript 6.0.3, Node 22). `eval/oracle/ts_truth.py` gives the table's columns. scip-typescript 0.6.2 indexed each
package in its own folder, with no dependencies installed. For TanStack query (the other repositories the same way):

```bash
node eval/oracle/ts_calls_oracle.mjs query --tsconfig packages/query-core/tsconfig.json \
  --tsconfig packages/react-query/tsconfig.json --typescript TS_DIR --out query.tsv
scip-typescript index --cwd query/packages/query-core --output query-core.scip
scip-typescript index --cwd query/packages/react-query --output react-query.scip
code-intel build --repo empty --frontend query --db plain/graph.db
code-intel build --repo empty --frontend query --db precise/graph.db --scip query-core.scip --scip react-query.scip
python -m eval.oracle.ts_truth --graph plain --truth query.tsv --under packages/query-core/src --under packages/react-query/src
python -m eval.oracle.ts_truth --graph precise --truth query.tsv --under packages/query-core/src --under packages/react-query/src
```

`TS_DIR` is the folder of the `typescript` 6.0.3 package. `empty` is an empty git repository: TypeScript is parsed
from the `--frontend` repository. Function-to-function calls, recall / precision:
- TanStack query v5.62.0, query-core and react-query src: 0.978 (435/445) / 1.000 → 0.984 (438/445) / 1.000;
- held out, query's vue-query, solid-query and query-persist-client-core: 0.966 (168/174) / 1.000, unchanged;
- held out, jotai v2.10.0: 0.926 (75/81) / 1.000 → 0.938 (76/81) / 1.000;
- zustand v5.0.3: 1.000 (17/17) / 1.000, unchanged.

Re-measured on d66eb46, which walks TypeScript test files too (8f484af), with the table written by the walker
above, TanStack query gives the same before → after row: 0.978 (435/445) / 1.000 → 0.984 (438/445) / 1.000.

The checker is the one scip-typescript runs, so this shows the index's answers reach the graph intact. On query-core
the index confirms 383 of 386 call sites and adds 3 edges; all 3 are in the truth (`python eval/precise_mode.py index
--repo empty --frontend query --scip query-core.scip --out query-core.json`). Pairs with more than one call edge: 35
before and after, all made by other stages. The 7 calls still missed on query are calls of function-valued class
fields, which the table attributes to the class.

## Consequences

- `--scip` works for TypeScript and JavaScript, per package of a monorepo, and the build says where each index landed.
- A monorepo indexed without its dependencies installed resolves each package's own calls only. The coverage line
  cannot tell, since every file has a document.
- TS precise edges are mostly confirmations: the TS plug-in's binding table already agrees with the checker on 98% of
  these calls. The index adds what only types tell. All 4 edges it added across these repositories were checked by
  reading the source, and all are right: calls on callback parameters (`observers.map((observer) =>
  observer.getCurrentResult())`, two more in the same method) and a generic call, `isPromise<Value>(value)`.
