# 0066. TypeScript framework plug-ins read routes from the syntax tree

**Status:** Proposed (Express, NestJS and Next.js plug-ins, `pipeline/frameworks/ts_*.py`). Applies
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
4. **NestJS paths compose as global prefix + controller + method.** Each part is read from a literal, a constant
   or a string enum member, here or imported. A part that is present but unreadable is never taken as empty: an
   unreadable controller path marks the route `prefix_dynamic`, and an unreadable method path gives no route.
   `setGlobalPrefix` applies to the controllers under the same nearest `package.json`, minus its `exclude` list.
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

Measured on the branch that introduced this record, with `eval/score_routes.py` against hand-listed routes of
pinned public apps (`eval/labels/routes/`; each file's header names the app, its tag and how it was built).

| App | Routes | Before | After (precision / recall, strict) | Handler accuracy |
|---|---|---|---|---|
| expressjs/express v5.1.0 `examples/` | 61 | 0 | 1.00 / 1.00 | no named handlers |
| nestjs/nest v11.2.14 `sample/` | 52 | 0 | 1.00 / 1.00 | 1.00 |
| vercel/next-learn bb25584 | 35 | 0 | 1.00 / 1.00 | 1.00 |

- **Dead code** (TS/JS functions, methods and classes reported dead; no symbol went from alive to dead):

  | App | Before | After | Now alive as |
  |---|---|---|---|
  | Express `examples/` | 51 | 43 | 8 middleware and handlers (most handlers are inline functions, with no symbol) |
  | Nest `sample/` | 331 | 186 | 52 route handlers, 93 Nest-managed classes and the methods Nest calls |
  | immich v2.7.5 `server/` | 3,076 | 2,588 | 257 route handlers, 231 Nest-managed classes and methods |

  The dead count left on immich comes mostly from its imports, which the build does not resolve yet (see below).
- **next-learn before the walker fix:** a pnpm workspace that lists `.` (the root is itself a package) indexed no
  TS/JS file. 56 graph nodes became 535.
- **Labels the extractor corrected:** the Nest labels first missed `09-babel-example`, a JavaScript app.
- **A large real app (immich v2.7.5 `server/`, 567 `.ts` files):** 244 NestJS endpoints. 41 routes sit under
  controllers whose path is an enum imported through a tsconfig `paths` alias that the build's import resolver does
  not resolve yet; they are marked `prefix_dynamic` rather than given a wrong path. The `exclude` list is imported
  the same way, so its two routes keep the `/api` prefix they are excluded from. A test covers both with imports
  the resolver follows.
- **Cost:** on that app, replacing the Python node visit with queries took the framework endpoint pass from 0.275 s
  to 0.137 s, and the alive pass from 0.108 s to 0.008 s (best of 3 runs over the same built graph).

## Consequences

- TS/JS frameworks add parse time: each file that imports a supported framework is parsed again in the framework
  stage, once per build (trees are shared between the endpoint and alive stages). Sharing the indexer's trees would
  remove it.
- Route quality depends on the build's TS import resolution: a path constant behind an unresolved import gives
  `prefix_dynamic`, not a guess.
- NestJS `RouterModule` trees, versioning and a Next.js `basePath` are not read yet.
