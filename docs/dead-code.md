# Dead code

`dead_code` (MCP, opt-in: `CODE_INTEL_TOOLS=core,dead_code`) and `code-intel dead` (CLI) answer one question: **what
can I delete, and why is it safe?** Both read one data core. The PR comment flags the changed symbols that the graph
marks dead.

## What it lists
The default call lists two tiers ([ADR 0072](decisions/0072-dead-code-tiers.md)):
- **Confirmed dead:** nothing refers to the symbol, so it can be deleted on its own.
- **Unreachable:** only dead code refers to it, so it goes together with that code.

Each tier is grouped by file, with the densest files first. Each symbol comes with its line, its kind and the evidence
for the verdict:

```text
# Dead code (path `src/click/`): 3 confirmed in 1 files

## Confirmed dead (3)

### src/click/_winconsole.py (3)
- L60 `STDIN_FILENO` (Constant): 0 callers; 0 name reads outside its definition; not exported, not an entry point; no registry / framework decorator
```

The kinds are functions, methods, classes, constants, React components and hooks, and imports (`--kind component`).

A symbol is confirmed dead only when every gate came back empty:
- no call from live code;
- no string in live code that is its path (`"shop.cart.total"`), Python;
- no read of its name in live code outside its own definition, in Python, TypeScript and JavaScript: a function that
  is passed on, put in an object or written as a tag, and a member of that name of any object (`module.total`). A
  function's own variable of the same name is another thing. An export is used by the file that takes it:
  - by its name; the line `export { total }` alone uses nothing;
  - as the module's default, under any name;
  - with the whole module, when code does more with it than name one export after the other:
    `import * as schema from "./schema"` and `drizzle(db, { schema })`, `Object.values(await import("./x"))`;
  - by a path with a computed part, ``import(`./plugins/${name}.ts`)``, by `import.meta.glob` or `require.context`:
    each file that fits is used. Where an import leads to no file (`~/plugins/one`, an alias that only the bundler
    knows), what it takes of the file that it may mean is "possibly dead", and the reason names the import. A path that
    says too little, as in `import(file)` or ``import(`./${name}`)``, says nothing of a file;
  - by a package that gets its path: `new Umzug({ migrations: { glob: "migrations/*.ts" } })`,
    `new Worker(name, path.join(__dirname, "send.js"))`, also through a function of the project or in the settings that a
    file exports. What the package takes only the package knows, so all exports of one file are used, and all of a
    folder or a glob from which nothing else imports. In settings they are "possibly dead", as a tool may load the files
    (`schema: "./src/db.ts"`) or only read them (`files: ["src/legacy/*.ts"]`). Where something else does import from the
    folder, an export that nobody uses is "possibly dead" if the project shows that the package asks for it: by a part of
    the file's name (`**/*.entity.ts`), by an import of that package in the file, or by a name that the files have in
    common and the project itself takes from fewer than half of them (`default` in a folder of routes). All sources, which
    a tool only reads, as Tailwind does, change no verdict, and neither does an alias (`"@": "./src"`);
  To give a function, a component or a hook a member of its own (`Card.displayName = "Card"`) is no use;
  - by a configuration that names its path: a value of a JSON or YAML file (`"globalSetup": "./config/setup.ts"`,
    `<rootDir>` too) or a word of a command: a script in `package.json` (`kysely migrate --folder src/migrations`), `run:`
    of a workflow, `command:` of a container. A text of several words is a command where it has an option, `&&`, `||` or
    `cd`. Its paths count from the folder of the file, from the root, from where a `cd` in it goes, and from each folder
    that the file names (`working-directory: packages/api`, `build: ./api`). It is "possibly
    dead", as in the settings that a file exports, and the reason names the line. A key names nothing, and neither does a
    tsconfig, what stands under `files`, `include`, `exclude` or `ignore`, a file that a script runs (`node
    scripts/seed.mjs`), npm's own fields and lock files;
- no use of it in live code, in Go, Rust, C and C++: there each use is resolved to the definition that it means, so a
  name is not only compared;
- none of the liveness roots: exports and `__all__`, a library's public API, declared entry points, framework
  decorators, protocol and dunder methods, configured whitelists.

A symbol is **unreachable** when no live code reaches it but dead code refers to it, and its evidence names that
code. Three cases:
- its callers are all dead ("transitively dead");
- it sits in a dead cycle;
- its name is read only where it cannot run: "its name is read only inside dead code (render_legacy at
  shop/legacy.py:6)", or "its class SegmentSuite is dead, so it cannot run (its name is read at ...)".

Deleted alone, an unreachable symbol would leave a dangling name in that code. Delete the confirmed tier first, and
the next run lists what the deletion orphaned.

The evidence says which of the two proofs was made: "0 name reads outside its definition", or "0 uses outside its
definition (each use is resolved, not searched by its name)". Where neither was made, nothing is judged: Java and
Kotlin, whose entry points are not known yet, and a language plug-in from outside that does not say that it resolves
the uses ([ADR 0060](decisions/0060-plugin-dead-code-roots.md)).

**Unused imports** (Python) are listed with kind `Import`. An import is unused when both hold:
- the file never reads the name it binds;
- no other module takes the name from this file: `from shop.cart import Money` is a re-export, and so is a `*` import
  of the file, or `import shop.cart` followed by `cart.Money`.

Not listed:
- imports that a comment for a linter keeps, on the line (`# noqa`, `# noqa: F401`, `# pylint: disable=unused-import`) or
  for the whole file or a part of it (`# ruff: noqa`, `# ruff: disable[F401]`, `# flake8: noqa`, `# pylint: skip-file`);
- an import of a module of the repository which does something as it runs: `from . import tasks`, whose functions stand
  under `@app.task`, or `import shop.models`, whose classes a base registers. Only defs, classes on bases that take no
  note of them, and plain values count as nothing done. It is listed where an import further up in the file, one that is
  read and always runs, has run the module already. One further down does not count: `import shop.env` may be there for
  what stands between them. An import of a name, `from shop.models import Order`, is listed when nobody reads the name,
  and its evidence says what else the import runs, with the line: `import shop.models` keeps that alone;
- `try` / `except ImportError` availability probes;
- `x as x` re-exports;
- `find as __getattr__` and `find as __dir__` at the top of a module: Python itself asks a module for these two names;
- `__future__` imports;
- imports in a package `__init__`, which re-exports for importers outside the repository.

A function's own unused import is listed even when the module imports the same name and reads it elsewhere.

**Possibly dead** symbols are counted but not listed by default. These are symbols whose only callers are tests, that
have a single low-confidence caller, that are deprecated, that only a load by an unknown path or a
package may mean (`perhaps_loaded`), that a file exports whose code no import names
(`file_not_imported`), or of which no import takes the default (`offered`), whose name stands in a page
of Vue, Svelte, Astro, MDX or HTML (`named_in_page`), that a Rust macro gets of which code-intel does not know what it does with them,
that a Rust call on a value of unknown type may mean (`unplaced_call`), or that may have a
use which the repository does not show
([ADR 0166](decisions/0166-dead-is-said-only-where-no-use-can-be-hidden.md)). The reason says which: "not seen in use, but handed to
@nox.session, whose code is not in this repository", "handed to @task (shop/jobs.py:12), which may do more than
wrap it". `include=["possibly_dead"]` (MCP) or `--possibly` (CLI)
lists them. The tier is hidden by default until it measures ≥ 0.60 precision on the deletion oracle
([ADR 0007](decisions/0007-dead-code-bars-and-the-deletion-oracle.md)).

**A file whose code no import in another TypeScript, JavaScript, Vue or Svelte file names** is loaded by something else, or by
nothing: a framework loads a route by its place (`load` of SvelteKit, `GET` of Astro, `loader` of React Router), a tool finds
a file by its name or its settings, a user has a package by its entry. Which of these it is, the code does not say, and no
list of frameworks is kept for it. So these are possibly dead:
- what such a file exports, a class with its methods but the private ones, and what it passes on with `export * from`;
- all exports of a file whose default export no such import takes, though one takes a name of it (`Layout` in
  `app/root.tsx`). An `import("./cart")` counts as one that takes it.

An `import type` and a test count for nothing here. The answer has one row for each such file with exports of which no use is
seen, and names them; `--possibly` lists them one by one. No other imports count: a file that a page of Astro or MDX alone
imports stands there too, one behind an alias that only a bundler knows (`$lib/session`), and one that
a computed path loads. An unused export of a file that such an import names is confirmed, if the file has no default export
or one takes that too. So is what a file does not export.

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
| `kind` | `--kind` | `function`, `method`, `class`, `constant`, `import` |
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
- Python definitions named by their path in a string (`BACKENDS = {"card": "shop.cards.charge"}`): a function, a class, a
  constant, or a method and its class;
- definitions of Python, TypeScript and JavaScript named by their path in a settings file (`handler: src/orders.create`,
  `uvicorn shop.web:create_app`): see `settings` in [frameworks](frameworks.md);
- names read inside f-string interpolations (`f"{PREFIX}-tag"`);
- handlers a framework calls (routes, hooks, tasks, Django conventions): see [frameworks](frameworks.md). Dead code
  adds pluggy markers bound to any name (`impl = pluggy.HookimplMarker("shop")`, then `@impl`);
- methods reached by `getattr` with a literal prefix: `getattr(self, "_handle_" + kind)` keeps the `_handle_*`
  methods of that class, its bases and its subclasses; on any other object, every `_handle_*`;
- methods that override a base class defined outside the repository, because the base's own code calls them
  (`forward` of a torch `nn.Module` subclass, `handle_error` of an `HTTPServer` subclass). A stdlib or builtin base
  is read from the interpreter, so only real overrides count. A third-party base cannot be listed where the graph is
  built, so every method of a class built on one stays alive, with the base named in the reason.
  In TypeScript and JavaScript every such base is one that cannot be listed: a class of a package (`componentDidCatch` of
  a `React.Component`), of Node (`_transform` of a `Transform`) or of the browser (`connectedCallback` of an `HTMLElement`),
  a type of a package that the class `implements`, and what cannot be followed (`extends mixin(Base)`). Private methods, which
  no base can call, are judged like any other.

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
