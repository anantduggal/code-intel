# 0066. TypeScript framework plug-ins read routes from the syntax tree

**Status:** Proposed (Express, NestJS and Next.js plug-ins, `pipeline/frameworks/ts_*.py`). Extends
[0065](0065-framework-plugins.md) to TypeScript and JavaScript.

## Context

[0065](0065-framework-plugins.md) gave Python frameworks a plug-in each. TypeScript and JavaScript code had none:
- **Routes.** No `Endpoint` came from a TS/JS file, so frontend API calls had no backend route to meet when the
  backend is Node.
- **Dead code.** Express handlers, NestJS controller methods and Next.js page and route exports have no caller in
  the repository, so they were reported unused.

TS/JS differs from Python in four ways that shape the design:
- The graph's TS symbols carry no decorator metadata, and NestJS is decorators.
- Express-style routers are values passed between files: `app.use("/api/orders", orders)`, and installer functions
  called with the app (`require("./routes")(app)`).
- Next.js routes are files, not calls, and only inside a Next.js app.
- A repository often holds several apps, each with its own `package.json`: Nest's own samples, or a pnpm workspace.

## Decision

1. **Read the syntax tree, not graph metadata.** Plug-ins parse the files the build indexed with `--frontend`
   (`.ts` with the TypeScript grammar, the rest with TSX). They share one per-stage index (`TsIndex`) of imports,
   `require` bindings, exports, string constants and string enum members.
2. **Express-style routers are an object graph.** Router objects are found by their factory call
   (`express()`, `Router()`, `new Hono()`, `Fastify()`, koa-router) or a parameter typed as one. Mounts
   (`use`, `route`, `register`) are edges, installer calls pass an object into another file's function, and
   prefixes are composed breadth-first from objects nothing mounts. An unmounted router is not assumed to be at `/`:
   its routes are marked `prefix_dynamic`. Express-family packages count when imported by name or by a relative
   path that resolves into a package of that name, as a package's own examples do.
3. **Optional path parts give one route per shape:** Express 5 `{...}` groups and `:param?`, with and without the
   part, at most four shapes.
4. **NestJS paths compose as global prefix + controller + method.** Each part is put together of literals, constants
   and string enum members, here or imported, by the reader that the address of a request has, too
   (`pipeline/ts_texts.py`). A part that is present but unreadable is never taken as empty: an
   unreadable controller path marks the route `prefix_dynamic`, and an unreadable method path gives no route.
   What an app sets, `setGlobalPrefix`, `enableVersioning` and `RouterModule.register`, applies to the controllers
   of the modules that it imports, over any between (`ts_nest_apps.py`). It went by the nearest `package.json` first:
   in a repository with its controllers in `libs/` and its apps in `apps/` that was no app or the wrong one.
5. **Next.js routes come from file paths, inside a confirmed app.** A `pages/` or `app/` directory counts only
   when its app has a `next.config.*` or a `next` dependency.
6. **Whole-file searches use tree-sitter's query engine** (`tsast.walk` with the tree's language), not a
   Python visit of every node.

## Alternatives

- **Add decorators to TS symbol metadata in the indexer:** that is needed by more than NestJS, but it changes the
  shared TS parser and its stored graph. Reading the tree in the plug-in keeps this change inside
  `pipeline/frameworks/`, and it could switch to that metadata later.
- **Treat an unmounted router as mounted at `/`:** wrong whenever the mount is dynamic, and silently so.
  `prefix_dynamic` keeps the route and says what is unknown.
- **One global prefix per repository:** on a repository of several Nest apps, one app's prefix would have been
  applied to every app's controllers.
- **Run the app or the TypeScript compiler for exact routes:** both execute or type-check user code at build time
  and need its dependencies installed. They are scoring oracles, not build steps.

## Evidence

Measured with main at `b0d88ea` (before) and this branch at `3c1a569` (after). Every app is a pinned public clone
built as a TypeScript/JavaScript repository: `code-intel build --repo <clone> --frontend <clone> --db <out>/graph.db`.

- **Routes:** scored against hand-listed routes (`eval/labels/routes/`; each file's header names the app, its tag and
  how it was built). The scorer runs the plug-ins of the checkout it is run from over the built graph, so each side
  is scored from its own checkout (main's has no TS/JS plug-in and no `--frontend` option; leave it out there).

  ```bash
  python eval/score_routes.py --graph <out> --repo <clone> --frontend <clone> \
      --truth eval/labels/routes/<label file> --under <prefix>
  ```

  | App | Label file | `--under` | Routes | Before (recall) | After (precision / recall, strict) | Handler accuracy |
  |---|---|---|---|---|---|---|
  | expressjs/express v5.1.0 `examples/` | `express-examples.tsv` | `frontend/examples/` | 61 | 0 | 1.00 / 1.00 | no named handlers |
  | nestjs/nest v11.2.14 `sample/` | `nest-samples.tsv` | `frontend/sample/` | 52 | 0 | 1.00 / 1.00 | 1.00 |
  | vercel/next-learn bb25584 | `next-learn.tsv` | `frontend/` | 35 | 0 | 1.00 / 1.00 | 1.00 |

- **Dead code:** `code-intel dead <scope> --json --db <out>/graph.db --repo <clone>`, the confirmed count (test
  files excluded, the command's default). No symbol confirmed dead after was alive before.

  | App | Scope | Before | After |
  |---|---|---|---|
  | Express v5.1.0 examples | `frontend/examples` | 9 | 1 |
  | Nest v11.2.14 samples | `frontend/sample` | 297 | 42 |
  | immich v2.7.5 `server/` (sparse checkout) | `frontend/server` | 2,948 | 2,272 |

  What stays dead on immich comes mostly from its imports, which the build does not resolve yet (see below).
- **next-learn and the walker fix:** its pnpm workspace lists `.` (the root is itself a package), and the build
  indexed no TS/JS file: the build's node count goes from 56 to 563. Of the 31 symbols then reported dead, 19 are
  reached only through the app's `@/` tsconfig alias, which the import resolver does not follow in this layout (two
  of them are `ITEMS_PER_PAGE`, read only by such functions); 7 are really unused (the tutorial's starter app, whose
  calls sit in code the reader is told to uncomment later); 4 are components used only as JSX elements in their own
  file, a call-tracing gap. One is a framework root this plug-in misses: Next.js 16 renamed `middleware.ts` to
  `proxy.ts`, and the plug-in knows only the old name, so `proxy.ts`'s `config` export is reported dead.
- **Labels the extractor corrected:** the Nest labels first missed `09-babel-example`, a JavaScript app.
- **immich, a large real app:** the controllers whose path is an enum imported through a tsconfig `paths` alias
  that the import resolver does not resolve yet have their routes marked `prefix_dynamic`, not given a wrong path.
  The `exclude` list of `setGlobalPrefix` is imported the same way, so the routes it names keep the `/api` prefix.
  `test_nest_enum_paths_prefix_exclusions_and_unreadable_paths` covers both with imports the resolver follows.
- **Cost** (measured before the rebase onto `b0d88ea`; the plug-ins have since changed only by one debug log line on
  an error path): on immich, main `aa3a1d3` against `5154f11` (the constructor rule since adds one name check per
  method), `code-intel build ... --profile <out>/profile.json`, three runs per side, alternating, on a shared
  machine. The framework endpoint stage (`entry_points`) went from 0.018-0.026 s to 0.27-0.86 s, and the alive stage
  (`dead_code`) from 0.030-0.059 s to 0.18-0.28 s. The whole build took 3.2-5.1 s before and 3.8-5.2 s after, inside
  its run-to-run spread. The query engine (decision 6) was chosen because, during development, a Python visit of
  every node was the slowest part of both stages; that version is not in the history, so no number is given for it.

## Consequences

- TS/JS frameworks add parse time: each file that imports a supported framework is parsed again in the framework
  stage, once per build (trees are shared between the endpoint and alive stages). Sharing the indexer's trees would
  remove it.
- Route quality depends on the build's TS import resolution: a path constant behind an unresolved import gives
  `prefix_dynamic`, not a guess.
- A Next.js `basePath` is not read yet.
