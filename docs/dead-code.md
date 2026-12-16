# Dead code

`dead_code` (MCP, opt-in: `CODE_INTEL_TOOLS=core,dead_code`) and `code-intel dead` (CLI) answer one question: **what
can I delete, and why is it safe?** Both read one data core, and so does the PR comment's "dead code this diff adds".

## What it lists
The default call lists the **confirmed-dead** symbols. They are grouped by file, with the densest files first. Each
symbol comes with its line, its kind and the evidence for the verdict:

```text
# Dead code (path `src/click/`): 3 confirmed in 1 files

## Confirmed dead (3)

### src/click/_winconsole.py (3)
- L60 `STDIN_FILENO` (Constant): 0 callers; 0 name reads outside its definition; not exported, not an entry point; no registry / framework decorator
```

A symbol is confirmed dead only when every gate came back empty:
- no call from live code;
- no read of its name in live code outside its own definition;
- none of the liveness roots: exports and `__all__`, a library's public API, declared entry points, framework
  decorators, protocol and dunder methods, configured whitelists.

A symbol whose only callers are themselves dead is "transitively dead", and its evidence names those callers. When
a name read was found but did not count, the evidence says why: "its class SegmentSuite is dead, so it cannot run",
or "its name is read only inside dead code (render_legacy at shop/legacy.py:6)". For a language whose name reads are
not collected yet, it says so instead of claiming zero reads.

**Possibly dead** symbols are counted but not listed by default. These are symbols whose only callers are tests, that
have a single low-confidence caller, or that are deprecated. `include=["possibly_dead"]` (MCP) or `--possibly` (CLI)
lists them. The tier is hidden by default until it measures ≥ 0.60 precision on the deletion oracle
([ADR 0007](decisions/0007-dead-code-bars-and-the-deletion-oracle.md)).

**A name the call graph could not resolve keeps the symbol alive.** If `foo` is read outside its own definition (as
a value, an attribute, a `getattr` string or an `__all__` entry), code-intel cannot prove that `foo` is dead, so it
does not list it. The read is stored on the node as `dead_gap`, as a call-graph gap to fix. A read inside a function
that is itself dead does not count: a dead module's helper, used only by its dead neighbour, is still listed. Reads
in module-level and class-level code always count, because that code runs at import (`HANDLERS = {"x": handler}`).

## Filters
| MCP argument | CLI | meaning |
|---|---|---|
| `path` | `PATH` | file or folder prefix |
| `language` | `--language` | `python`, `typescript`, `javascript`, `go`, `rust`, `java` |
| `kind` | `--kind` | `function`, `method`, `class`, `constant` |
| `limit` | `--limit` | most symbols listed (default 30 in MCP); the rest are counted |
| `include_tests` | `--tests` | also list dead symbols in test files |
| `scope` | — | **deprecated** alias: `be` = python, `fe` = typescript/javascript |

An unknown argument (`paths=`), include tag, language or kind is an error (`isError`, status `bad_input`) that names
the bad value. Before this change it was dropped silently, and the call answered as if the argument had not been
passed.

## Code reached without a call

Some live code is reached by no call and no plain read of its name. code-intel keeps these alive:
- functions registered by an in-repo decorator that stores what it decorates (`REGISTRY[name] = fn`,
  `HOOKS.append(fn)`);
- names read inside f-string interpolations (`f"{PREFIX}-tag"`);
- handlers a framework calls (routes, hooks, tasks, Django conventions): see [frameworks](frameworks.md). Dead code
  adds pluggy markers bound to any name (`impl = pluggy.HookimplMarker("shop")`, then `@impl`);
- methods reached by `getattr` with a literal prefix: `getattr(self, "_handle_" + kind)` keeps the `_handle_*`
  methods of that class, its bases and its subclasses; on any other object, every `_handle_*`.

Anything else (plug-ins loaded by path, third-party hook decorators, names used from templates) can be declared in
`.code-intel.toml`:

```toml
[dead_code]
roots = ["app/plugins/*.py:*", "export_*"]   # name, qualified name, or path:qualname globs
alive_decorators = ["@hookimpl", "@app.task"]
```

`[tool.code-intel.dead-code]` in `pyproject.toml` (`ignore-names`, `ignore-decorators`) and vulture's
`[tool.vulture]` settings are read too.

## How good is it?
It is measured by independent oracles under `eval/dead/` (see its README), never by code-intel's own graph:
- **Deletion oracle (precision):** delete the symbol in a temp worktree, then compile, run pyflakes, import every
  affected module and run the tests, and classify every other occurrence of the name.
- **Planted dead code (recall):** 11 shapes, plus alive "trap" controls.
- **Git-history cases (recall):** functions that maintainers removed after their callers were already gone.

The baseline table against vulture is in `eval/dead/README.md`.
