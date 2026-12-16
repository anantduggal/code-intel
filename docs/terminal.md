# Ask the graph from the terminal

The questions the MCP tools answer for an agent, as tables for a person: who calls this, what breaks if it changes,
where a name is defined, what is dead, and what a diff can break. The commands use the same traversal as the MCP tools,
so the terminal and an agent give the same answer for the same graph.

```bash
code-intel build                             # once; then code-intel build --incremental after changes
code-intel where format_price                # every definition of a name, with callers and dead/alive
code-intel callers Cart.add_item             # direct dependents, production code first
code-intel impact shop/cart.py:42 --depth 2  # dependents by tier, and the tests that reach the symbol
code-intel dead shop/ --possibly             # confirmed and suspected dead code under a path
code-intel diff-impact main...HEAD           # what this branch changes, and what to check before merging
```

Every command takes `--json` (for scripts and agents), `--db` (default `.code-intel/graph.db`) and `--repo`. Each
warns when the graph was built at a commit other than `HEAD`, because answers from an old graph can be wrong.

## Naming a symbol

Type a symbol the way you would say it:

| you type | it means |
|---|---|
| `add_item` | the definition named `add_item` |
| `Cart.add_item` or `shop.cart.Cart.add_item` | that method, by class or by full dotted path |
| `shop/cart.py:42` | the innermost function or class containing line 42 |
| `shop/cart.py` | the file |
| `shop/cart.py:Cart.add_item:Method` | a node id, used as is |

A name resolves when exactly one non-test definition has the highest kind (classes and functions before methods,
methods before constants). That is the rule the MCP tools use, so both pick the same symbol. Otherwise the command
lists the candidates and exits 2, and `--pick N` chooses one. It does not guess, because a wrong guess at a common
name such as `run` or `get` answers a different question with full confidence.

## Tiers

`impact` and `diff-impact` group dependents by how sure the graph is that a change reaches them. Each edge has a
confidence: how surely the build resolved its target (1.0 when certain, lower when the target was inferred), times a
weight for its type (calls, subclassing and implementations 1.0, imports 0.9, type uses 0.8, and 0.9 from a nested
def to the def that holds it, which returns or registers it). A dependent's
confidence is the product along its best path from what changed:

- **will break**: 0.7 or more, for example a direct, resolved call;
- **likely affected**: 0.3 to 0.7;
- **may need testing**: below 0.3, usually several weak hops away.

So a chain of certain calls stays **will break** at any depth the traversal reaches (`--depth`, default 3), while a
single uncertain hop can move even a direct caller down a tier.
[Concepts](concepts.md) explains the edges and resolution tiers behind these.

## `diff-impact`: what a diff can break

`diff-impact` reads the diff hunk by hunk. A symbol counts as changed only if a changed line falls inside it, and the
change is attributed to the innermost symbol: a method, not its class. A one-line fix in a module with 40 functions
reports one changed function, not 40. On click 8.3.2...8.3.3 (32 files changed), counting every symbol in a touched
file gives 468 changed symbols; hunks give 41.

It reports:

- the changed symbols (a symbol the diff adds is marked `added`);
- every dependent by tier;
- **callers outside the diff**: code that depends on the change but that the diff does not touch, which is the part
  a reviewer has not seen;
- definitions the diff deletes whose names other files still read;
- dead code the diff adds;
- hubs it touches (8+ callers), and whether any test reaches them;
- the tests to run.

```bash
code-intel diff-impact                       # working tree against HEAD
code-intel diff-impact main                  # working tree against main
code-intel diff-impact main...HEAD           # this branch since it left main, as a pull request shows it
code-intel diff-impact --json                # the same report as JSON (the `tests` key lists the tests to run)
```

Build the graph at the diff's new side (check it out, then `code-intel build --incremental`).
[Pull requests](pull-requests.md) covers the same report posted on GitHub and checked before a push.
