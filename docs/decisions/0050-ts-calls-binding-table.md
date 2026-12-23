# 0050. TS/JS calls resolve through a per-file binding table and declared types, never by name or class hierarchy

**Status:** Accepted (TS call tracer, `pipeline/languages/ts_calls.py`). Extends [0003](0003-resolution-tiers-and-confidence.md).

## Context

TS/JS graphs had imports but almost no calls. Callers were linked at file level only, so `callers` and `impact`
on a TypeScript function came back empty. Checked against the TypeScript compiler's own call graph on TanStack
query v5.62.0:
- function→function recall was 0.022 (10/446);
- 76% of the functions the compiler says are called (138/182) had no caller in the graph.

TS code leans on re-exports (barrel `index.ts` files), aliased imports and methods called on typed receivers
(`this.cache.find(...)`). All three defeat both file-level linking and bare-name matching.

## Decision

- Each file gets a **binding table**: what every local name means at module level. That covers imports with their
  alias (default, `{a as b}`, `* as ns`, `require` destructuring) and local declarations.
  - Parameters, locals and nested declarations shadow module names, with hoisting.
  - A call resolves only through the table: `same_file` or `import_resolved` (1.0).
- Re-exports follow an **ES export table** with the spec's star rules. An explicit export beats `export *`, a name
  two stars both provide binds nothing, and `default` never comes through a star. A barrel then resolves to the
  real definition.
- Receivers get a type only from what the code **declares** ("type-flow-lite"), giving `receiver_method` (0.8):
  - annotations, parameter properties, `this.x = new C()`, `as` / `satisfies`;
  - return annotations, including `Promise<T>` through `await`;
  - Array / Set / Map element types through `for…of`, indexing and callbacks;
  - interface and type-literal shapes;
  - `extends` chains resolved in the declaring file.
- **No name tier, no class-hierarchy fan-out.** A call the table cannot bind gets no edge. A method call links to
  the method of the declared type (or its nearest base), not to every override.
- **Error tolerance per statement.** A tree-sitter ERROR node drops only its top-level statement. The File node is
  flagged `metadata.parse_error`.
- JSX tags (RENDERS) and hooks (USES_HOOK) resolve through the same table. Until December 2026 the parser linked them
  by bare name first, and only the wrong picks were dropped: a right one had no line and no tier.

## Alternatives

- **Name matching for TS (the `global_fuzzy` tier):** most shared names in a monorepo have several definitions.
  `useQueryClient` is defined in five framework adapters, and name matching linked a React file to the Svelte one.
  A wrong caller misleads `impact` more than a missing one (see [0003](0003-resolution-tiers-and-confidence.md)).
- **Class-hierarchy analysis (link a method call to every override):** measured on query-core + react-query, it
  raised recall a little and cut precision from 0.987 to 0.954. Override fan-out belongs to impact analysis,
  which can widen over overrides explicitly, not to `CALLS`.
- **Run the TypeScript compiler during the build:** full type inference, but it needs Node and the project's
  dependencies installed, it is slow on large monorepos, and the compiler is the grader (`eval/oracle/ts_truth.py`).
  A grader must stay independent of what it grades. It remains a possible opt-in tier.
- **Skip files with parse errors (the old rule):** tree-sitter-typescript 0.23.2 fails on valid TS. On zustand v5.0.3
  that hid 4 of 47 files, the whole core API.

## Evidence

- TanStack query v5.62.0, compiler oracle, src callers, call/new/jsx:
  - fn→fn recall 0.022 (10/446) → 0.978 (435/445);
  - precision 1.000 (10/10) → 1.000 (435/435);
  - called functions with no caller 0.758 → 0.005 (1/187).
- zustand v5.0.3: recall 0/19 → 17/17; definition recall 0.70 → 1.00.
- Held out (never looked at while the tracer was designed), same oracle and scorer:
  - TanStack query's vue-query, solid-query and query-persist-client-core packages: recall 0/178 → 0.966
    (168/174) at precision 1.000 (168/168);
  - jotai v2.10.0 (hooks, barrels, `.ts` import extensions): recall 0.099 (8/81) → 0.926 (75/81) at precision
    1.000 (75/75). Five of the six misses start in a nested function the graph does not index yet.
- Command: `python eval/oracle/ts_truth.py --graph <out> --truth <oracle.tsv> [--under <package>]`.
- Cost: 0.30 s CPU on query's 510 files (median of 5). The walk skips leaves and type syntax, and the tracer reuses
  the parser's trees and the resolver's tsconfigs.

## Consequences

- TS precision is trustworthy, and recall has known gaps:
  - functions passed as values (`arr.map(fn)`, `onClick={handler}`): including them, query recall is 0.899;
  - generic return types (`difference<T>()`);
  - calls through function-valued fields.
- TS dead code improves with the edges: dead methods on query fall from 223 to 105.
  - Newly indexed exported constants are package API with no in-repo reader. Until dead code treats package
    entry points as roots, they show up as dead.
- The TS plug-in is at L3: its symbols are not `calls_traced: false` (see
  [0006](0006-calls-traced-below-l3.md)).
