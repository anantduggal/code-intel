# Call paths: `trace`

How does A reach B? `code-intel trace A B` lists the call paths between two symbols, shortest first. For every hop
it gives the definition (`path:line`) and the line of the call that leads to it.

```console
$ git clone https://github.com/pallets/click && code-intel build --repo click --db click/.code-intel/graph.db
$ code-intel trace Command.main Context.invoke --db click/.code-intel/graph.db
Source `Command.main` not found; using `BaseCommand.main` (the only method named main).
2 paths, shortest 3 hops (over CALLS, up to 6 hops; 73 ms).

1. 3 hops, confidence 0.38
  BaseCommand.main     src/click/core.py:1010
  → BaseCommand.invoke src/click/core.py:953  (called at src/click/core.py:1078, conf 0.80)
  → Command.invoke     src/click/core.py:1423  (override of BaseCommand.invoke: dynamic dispatch)
  → Context.invoke     src/click/core.py:732  (called at src/click/core.py:1434, conf 0.80)
```

## What it answers

- **Names as you would type them.** You can give `checkout`, `Cart.total`, `shop/cart.py:checkout`, a file path or a
  node id.
  - When a name matches several symbols, the answer lists the candidates.
  - A dotted name whose method name is unique resolves to that method, with a note. In the example above,
    `Command.main` resolves to `BaseCommand.main`.
  - Other near misses get suggestions. trace never guesses.
- **A class or file stands for its members**, so `trace Cart checkout` works.
- **Constructors and overrides.** A call to a class goes through its `__init__` / `constructor`. A method can also
  step to the same-named method of a subclass. These hops carry the label `override`, confidence 0.6.
  - Why: the graph resolves `self.invoke()` to the base class method, but at run time the call reaches the override.
    Without this hop, `BaseCommand.main` would not reach `Context.invoke` on click.
  - These hops are added at query time, so the graph's edges stay as they are.
- **No path?** trace says whether B reaches A instead, and how many hops it searched.
- **Other edge types:** `--edges CALLS --edges IMPORTS` (or any dependency edge type) answers "how does A depend
  on B".

```console
$ code-intel trace OrderService.place write_log --max-hops 8 --paths 3 --db .code-intel/graph.db
$ code-intel trace shop/cart.py checkout --json --db .code-intel/graph.db
```

The answer is capped at 1,500 tokens by default (`--budget`). It drops whole paths, never half of one, and says how
many it dropped.

## How it works

1. **Resolve both ends** (see above).
2. **Bidirectional breadth-first search.** It runs one batched Cypher query per level, and always grows the smaller
   frontier. A hub at either end therefore costs one level, not the whole graph. The search stops at the shortest
   path length plus 2 hops, or at `--max-hops`.
3. **List the paths best-first** over the edges the search saw: fewest hops first, then highest confidence (the
   product of the edge confidences). Every path within the bound lies in those edges, so the listing is exact.

Rejected alternatives:
- Unidirectional BFS is exact too, but explodes from a hub source.
- k-shortest paths (Yen) needs the whole subgraph loaded.

## Measured

- **Oracle:** an independent full BFS over the same edges, on the graphs of pallets/click and Textualize/rich.
- **Sample:** 200 random reachable pairs (≤ 6 hops) and 50 unreachable pairs per repo.
- **Exactness:** 400/400 reachable pairs came back at the true shortest hop count, with every hop a real edge.
  100/100 unreachable pairs returned no path.
- **Latency per trace:** p50 25 / 30 ms and p95 40 / 44 ms (click / rich), on a busy machine (load 20-30).

## Turn it on in the MCP server

`trace` is an opt-in tool, so the default five-tool surface (and its token cost) is unchanged. You can turn it on by
name, with the group `advanced`, or with `all`:

```console
$ CODE_INTEL_TOOLS=core,trace code-intel serve --db .code-intel/graph.db
$ CODE_INTEL_TOOLS=core,advanced code-intel serve --db .code-intel/graph.db
```

Or set it in `.code-intel.toml` at the repository root:

```toml
[mcp]
tools = ["trace"]        # or ["advanced"]
```

The MCP tool takes `source`, `target`, `max_hops`, `max_paths`, `edges` and `token_budget`, and gives the same
answer as the CLI.
