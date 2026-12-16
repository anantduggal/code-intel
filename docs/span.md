# Span names → code: `span`

Traces name spans, not functions. `code-intel span NAME` maps a span name to the symbol that emits it, along with
that symbol's callers and the tests that reach it. The name can come from a failing end-to-end test trace or a slow
production trace. Triage then goes trace → node → impact in one call.

```console
$ code-intel span orders.place --db .code-intel/graph.db
# span: "orders.place"
1 site emits it; 114 ms.

1. OrderService.place [Method] shop/orders.py:8
   span at shop/orders.py:7 (otel)
   callers 1: checkout [shop/orders.py:22]; 3 dependents within 3 hops
   tests that reach it: tests/test_orders.py
   id: `shop/orders.py:OrderService.place:Method`
```

## What it reads

| Form | Languages |
|------|-----------|
| OpenTelemetry `start_as_current_span` / `start_span`, decorators included | Python |
| OpenTelemetry `startActiveSpan` / `startSpan` | TypeScript, JavaScript |
| `tracer.Start(ctx, "x")` | Go (`.go` files only) |
| Effect `Effect.fn("x")`, `Effect.withSpan`, `withSpan` / `useSpan` / `makeSpan(Scoped)` | TypeScript |
| `tracer.trace` / `tracer.wrap` | Python, TypeScript, JavaScript |
| `logfire.span` / `logfire.instrument` | Python |
| `start_span` / `start_transaction(name=...)` | Python |

- **Dynamic names.** f-strings and template literals become patterns, so `code-intel span orders.ship.ups` finds
  `f"orders.ship.{carrier}"`. Names built with string concatenation or `fmt.Sprintf` are not read.
- **Lookup.** `orders.*` globs. With no name, span lists every span name. A near miss gets suggestions.
- **Attribution.** A span set by a decorator belongs to the function it decorates. Otherwise it belongs to the
  innermost graph symbol around the line, or to the file when no symbol encloses it.
- **Effect.** For `Effect.fn`, span also gives the const or property the traced function is bound to. The
  TypeScript graph has no node for `const f = Effect.fn("x")(...)` yet, so the bound name is the useful one.

```console
$ code-intel span "Users.*" --sites 10 --db .code-intel/graph.db
$ code-intel span --db .code-intel/graph.db --repo .
$ code-intel span orders.place --json --db .code-intel/graph.db
```

The answer is capped at 1,500 tokens by default (`--budget`). It drops whole sites, never half of one.

## How it works

- **No build stage.** The span index is read from source on first use: span lists the graph's files and scans those
  that contain a span hint (a regex pass). The source roots come from the build's `search_manifest.json`, or from
  `--repo`.
- **It follows the working tree.** Every call re-checks each file's size and mtime, and re-reads only the files that
  changed.
- **Why query time and not build time:** a build stage would add build time to every build, and would go stale
  between builds.
- **Impact.** The callers, dependents and tests come from the same breadth-first search as `impact`, 3 hops deep.

## Measured

- **Span recall, on the Effect v4 docs examples** (MIT, 136 TypeScript files). Oracle:
  `grep -rnoE 'Effect\.(fn|withSpan)\("[^"]+"'`.
  - All 52 literal span names in the TypeScript sources are indexed, with no false sites.
  - 43 of the 52 sites also report their bound name.
- **Latency:**
  - Lookup p50 9 ms, p95 20 ms.
  - A cold index takes 81 ms; a warm refresh takes 1.6 ms.
- **Repos with no spans:** on click and rich, the cold index takes 67 / 103 ms and finds 0 sites.

A one-shot CLI call pays the cold index each time, about 0.1 s on these repos. In the MCP server the index stays
warm, so a lookup takes the latency above.

## Turn it on in the MCP server

`span` is an opt-in tool, like [`trace`](trace.md). You can turn it on by name, with the group `advanced`, or
with `all`:

```console
$ CODE_INTEL_TOOLS=core,span code-intel serve --db .code-intel/graph.db
```

Or set it in `.code-intel.toml` at the repository root:

```toml
[mcp]
tools = ["trace", "span"]   # or ["advanced"]
```

The MCP tool takes `name`, `max_sites` and `token_budget`.
