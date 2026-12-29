# Frameworks and API calls

## Framework plug-ins: endpoints and alive roots

A framework calls some of your code for you: route handlers, ORM hooks, CLI commands, test fixtures, migration
steps. Plain call graphs miss those calls, so the handlers look unused and the routes are missing. Framework
plug-ins (`pipeline/frameworks/`) add two kinds of facts to the graph:

- **Endpoints.** Each route becomes an `Endpoint` node (`endpoint:{METHOD}:{path}`) with a `ROUTES_TO` edge to its
  handler.
  - The path includes its full mount prefix (FastAPI `include_router`, Flask `register_blueprint`, Starlette
    `Mount`, Django `include()`), resolved from literals, f-strings and string constants, including a settings
    object's defaults.
  - Every parameter style is written as `{name}` (`<int:id>`, `:id`, `[id]`, `(?P<id>…)`), so frontend calls and
    backend routes can be matched; the declared form stays in `raw_path`.
  - An optional part of an Express-style path serves two shapes, with and without it: Express 5
    `/user/:id{/:op}` gives `/user/{id}/{op}` and `/user/{id}`, and `/search/:query?` gives `/search/{query}`
    and `/search`.
  - A Django `re_path` regex is read with Python's own regex parser. An optional group or an alternation serves
    more than one URL shape, so `^items/(?:(?P<page>\d+)/)?$` gives two Endpoints, `/items/{page}/` and
    `/items/` (at most four shapes per route). Varying parts that are not named groups become `{param}`. A
    regex Python cannot parse keeps a textual rewrite and is marked `regex: "unparsed"`.
  - A prefix that cannot be resolved statically is marked `prefix_dynamic`. In TypeScript a path that is computed in the middle is open in
    front, too, and has the end that is known: `/api/${process.env.VERSION}/orders` gives `/orders`. So is one that reads a key which some file of the
    application writes into, `SHOP.api = process.env.API`.
  - A route whose server tests alone load is marked `loaded_by_tests`, with the files that serve it: a test that makes its app or mounts its
    router, or a file that only tests are seen to load. A file that the application loads is no test, whatever its folder is called.
- **Alive roots.** These are the functions, methods and classes the framework calls. Each one is alive with an
  `alive_reason` that names the rule, for example `alive_framework: route GET /orders/{order_id}`.
- **Tests that reach handlers.** A test runs a route handler without calling it by name, so the stage adds the
  calls it makes another way, as `CALLS` edges from the test function or method:
  - A test-client request, `client.get("/orders/7")` (also `post`, `put`, `patch`, `delete`, `head`, `options`),
    reaches the handler of the route it fits (`resolution_tier: test_client`, the request in `request`). The
    client is a name that says client, or one bound to `TestClient(...)`, `AsyncClient(...)`, `Client(...)`,
    `APIClient(...)` or `app.test_client()`. The path may be a literal, a constant, `settings.API_PREFIX`, an
    f-string, a `+` of these or a local name; a part the test computes stands for one segment. A segment written
    as the route has it beats a parameter, so `/orders/recent` does not reach `/orders/{id}`. A route whose prefix
    could not be read (`prefix_dynamic`) is reached by the end of the path, below any full fit. When one path
    belongs to several apps, the app the test file imports wins. A path built from a route name counts too:
    `reverse("orders:detail")` (a Django route's `name=`, under its URLconf's `app_name`, kept on the Endpoint as
    `url_name` / `url_namespace`), `url_for("cart.remove")` and `app.url_path_for("read_item")`, looked up by the
    full name, then by its last part, which a handler's function name has. Only test files are read: in other
    code `client.get("/x")` is usually a call to another service.
  - A call past a function's decorators reaches the function (`resolution_tier: unwrap`): `checkout.__wrapped__`,
    `inspect.unwrap(checkout)`, a helper named for unwrapping or whose body reads `__wrapped__`
    (`_unwrap(checkout)(cart)`), and a module-level name bound to one of these.

  So `callers` of a handler and `tests-for` of it name these tests. Every build replaces both kinds of edge.

- **Flask URL references.** A call to an imported Flask `url_for` with a literal endpoint name can appear under references in
  `callers` of the view. The call must be inside a view. Every known registration of that view must resolve the
  endpoint to the same target. An unread blueprint registration makes the reference possible. Hooks and standalone helpers
  are excluded. Blueprint views can use relative names like `.index`. Building a URL leaves the direct call count and `tests-for` unchanged.

Why it works this way, and what lost: [decision 0065](decisions/0065-framework-plugins.md).

Rules that match base classes and names run only when the repository uses the plug-in's packages. A base class
counts only when it resolves outside the repository, so a project's own `BaseCommand` is not taken for Django's.

| Plug-in | Routes | Alive |
|---|---|---|
| `fastapi` | `APIRouter` / `FastAPI` objects, found by their constructor or one import away. Verbs, `api_route`, `websocket`, prefixes across `include_router` | Route handlers, exception handlers, middleware |
| `flask` | `Flask` / `Blueprint` / `Quart` objects, `route` and verb shortcuts, `add_url_rule` with `MethodView.as_view`, `register_blueprint(url_prefix=)`, routes inside `create_app()` | Request hooks, `MethodView` methods, app factories |
| `starlette` | `Route` / `APIRoute` / `WebSocketRoute` objects in route lists, under the paths of the `Mount(...)` calls around them or naming their list (`Mount("/api", routes=API_ROUTES)`, one import away); a class endpoint serves each HTTP method it defines | Route handlers, class endpoints' methods |
| `django` | `urlpatterns` with `path` / `re_path` / `url`, and `include()` chains from `ROOT_URLCONF` (at most 8 mount points per URLconf, so include cycles stay bounded). Function views (`require_*`, `api_view` methods), class-based views (one route per verb the class defines or inherits from a base class in the repo), DRF routers (list/detail, `@action`, the `DefaultRouter` API root) | Models, managers, admin, forms, serializers, permissions, middleware, commands, migrations, app configs, template tags, dotted paths named in settings |
| `celery` | none | `@*.task`, `periodic_task`, dramatiq / rq / huey actors, signal receivers, `Task` subclasses |
| `cli` | none | Click / Typer commands and callbacks, `typer.run`, `fire.Fire`, argparse `set_defaults(func=)` |
| `pytest` | none | Fixtures, hook implementations, `test_*` functions, `Test*` classes, unittest `TestCase` methods |
| `temporal` | `Workflow` / `Activity` nodes | `@workflow.defn` / `@activity.defn` with their `run` / `signal` / `query` / `update` |
| `ray` | Ray Serve deployment nodes | `@serve.deployment`, `@ray.remote` |
| `alembic` | none | `upgrade` / `downgrade` in revision files, `env.py` hooks |
| `model-libraries` | none | Pydantic validators and serializers, SQLAlchemy `validates` / event listeners, Marshmallow hooks, Strawberry / Graphene resolvers |
| `mkdocs` | none | The `on_...` functions of the hook files that `hooks:` in the site's settings (`mkdocs.yml`) names |
| `python-core` | none | `@property`, signal handlers |
| `express` | Express, Hono, Koa Router and Fastify apps and routers, found by their factory call (`express()`, `Router()`, `new Hono()`, `Fastify()`) or a parameter typed as one. Verb calls, `route(path).get()` chains, Fastify's `route({ method, url, handler })`, also by the name of a constant, `use(prefix, router)` and `register(plugin, { prefix })` mounts across files, and installer functions (`require("./routes")(app)`). A call that gives its app back stands for it, `app.use(guard).get()`, `app.route("/a", a).route("/b", b)`, and Hono's `basePath(path)` sets its path before each route. A path is put together of constants as the address of a request is (see below), and a list of paths is each of them. A router that nothing visibly mounts, and what is mounted on an app that cannot be read or behind a path that cannot, is marked `prefix_dynamic` | Route handlers and the middleware passed to `use` and to routes, with Fastify's hooks of a route (`preHandler`, `onSend`, ...) |
| `nestjs` | `@Controller` classes and their `@Get` / `@Post` / ... / `@All` / `@Sse` methods. Paths are put together of literals, constants and string enum members, here or imported. An app is what `NestFactory.create` is given, with all the modules that this one imports, in whatever package they stand; a controller has a route in each app that reaches it, behind that app's `setGlobalPrefix` (without the paths that its `exclude` names), `enableVersioning` (the version of the method, the controller or the app, where its type is `URI`) and module path (`RouterModule.register`). One of these that cannot be read, or of which nobody can say what app it means, marks the routes `prefix_dynamic`. A controller that no app is seen to import has the address that all apps would give it, and that mark where they differ | Providers, controllers, modules, resolvers, gateways and filters; their decorated methods (schedules, events, message patterns, GraphQL fields) the lifecycle and interface methods Nest calls (`onModuleInit`, `canActivate`, ...), and their constructors, which Nest's injector calls |
| `nextjs` | Pages router (`pages/`, `pages/api/` serves any method) and app router (`page` serves GET, `route` serves the verbs it exports). Route groups, parallel-route slots, private folders and intercepting routes add no path. An app counts when its directory has a `next.config.*` or a `next` dependency | Page and route exports, `getServerSideProps` / `generateMetadata` and the other data and metadata exports, `middleware`, `instrumentation`, `"use server"` actions |
| `storybook` | none | Exports of the story files that `stories` in `.storybook/main.*` names, and of the settings files in `.storybook/` |
| `mdx` | none | What the `import` lines of an `.mdx` page, of an `.astro` file, and of a `.md` page of a Docusaurus site lead to, through aliases and re-exports |
| `settings` | none | Definitions whose path stands in a settings file, a launch script, a Dockerfile or a `setup.py`: `shop.cli:main`, `./src/agent.ts:graph`, and, as a whole value, `src/orders.create` or `shop.log.Formatter` |
| `config` | Route decorators from `.code-intel.toml` | Decorators and names from `.code-intel.toml` |

You can configure your own conventions in `.code-intel.toml`. With no config the `config` plug-in adds nothing.

```toml
[frameworks]
disabled = ["ray"]                 # or: enabled = ["fastapi", "pytest"]

[dead_code]
alive_decorators = ["@pipeline_step", "@jobs.*"]   # fnmatch on the decorator name
alive_patterns = ["handle_*", "on_*_event"]          # fnmatch on a function / method / class name

[[entry_points.decorators]]       # a homegrown route decorator
decorator = "@api_endpoint"
method = "POST"                   # or: method_kw = "method"
path_arg = 0                      # or: path_kw = "path"
```

The `pyproject.toml` [dead-code allowlist](configuration.md#dead-code-allowlist) works alongside these.

TypeScript and JavaScript plug-ins read the files a build indexes with `--frontend`. Not read yet: a
Next.js `basePath`, and routes whose paths are built at run time (a loop over
controller objects, for example).

Routes are scored against hand-listed routes of public apps at pinned tags with `eval/score_routes.py`, using the
truth files in `eval/labels/routes/` (each file's header names the app, its tag and how it was built):

```bash
code-intel build --repo <clone> --db <out>/graph.db
python eval/score_routes.py --graph <out> --repo <clone> --truth eval/labels/routes/<app>.tsv [--under backend/]
```

A TypeScript or JavaScript app:

```bash
code-intel build --repo <clone> --frontend <clone> --db <out>/graph.db
python eval/score_routes.py --graph <out> --repo <clone> --frontend <clone> --truth eval/labels/routes/<app>.tsv \
    --under frontend/
```

Each plug-in's time is logged under `pipeline.frameworks.stage`. A failing plug-in is logged and skipped; it never
fails the build. To write a plug-in, subclass `BaseFrameworkPlugin` (`pipeline/frameworks/base.py`) and register
it in `_builtins()` (`pipeline/frameworks/__init__.py`), or ship it under the `code_intel.frameworks` entry-point
group (see `CONTRIBUTING.md`).

Every update looks for routes in every file, since a prefix set in one moves the routes of another. So a plug-in for Python
reads a file through `ctx.note(path, reader)`: the reader gets that one file (`pipeline/frameworks/pynotes.py`) and returns plain
data, which is kept until the file changes. What needs another file is worked out from these notes each time. A reader that reads something
else than before finds its old notes in the graphs that are there: give it another name, or build once in full.

## API calls across the stack

A request that TypeScript or JavaScript code sends is linked to the route it reaches, in any project layout. The function
that sends it `CALLS` the route's handler, so `callers`, `impact` and `trace` of the handler lead to the frontend.

**What is a request** is decided by where the function comes from, not by its name:

- the platform: `fetch`, `XMLHttpRequest`, `EventSource`, and `request` of node's `http` and `https`;
- packages known as clients, through their import: axios, ky, got, ofetch, undici, node-fetch, cross-fetch, superagent and
  `@microsoft/fetch-event-source` (`pipeline/languages/http_clients.py`, each with its documentation).

**The address** is put together from literals, templates, `+`, constants of the file or of another, and the base address a
client was made with (`axios.create({ baseURL })`). The link has confidence 0.95 when all of it is written out and 0.85 with a
computed part in a parameter's place. It is 0.6, for up to three routes, when something was not read: the beginning of the
address (`${process.env.API_URL}/users`), a service on this machine (`http://localhost:8000/users`), options that
may hold a base address (`axios.get("/users", config)` with a `config` from outside), the method, a computed part on fixed text
(`/jobs/${action}` on `/jobs/stop`), or the route's own prefix. An address on another host gives no link.
**Who answers.** The application, however exact the path of another server is: before a server that tests alone load
(`src/mocks/server.ts`), and before one that stands in a test. A test asks first what it loads itself, then the application, and never the
server of another test. The link is possible (0.6) where only a test serves the request, and where the application has no more than a route
for all that is left (`/:page/:id`) and another server a more exact one. An app that nobody but its own tests load, as `app/main.py` in FastAPI's
guide, keeps its links as they are.
Where several apps of the repository have the same route, the handler in the request's own package (the nearest `package.json`)
is the one; if none or several are, or the beginning of the address was not read, each is possible, for up to three.
What an object says for a key (options in a variable, a config of a client, constants with paths) is certain only while no place of
its file that names the object can change that key: by its variable, or by `this` in a function that is written in it, put on it or
exported beside it. Such a place reads: member access, a condition, a copy (`{ ...init }`), an export, a known client, a function of
the object itself, or one of the platform such as `fetch`, `JSON.stringify` and `console.log`. Or it writes a key: after
`init.method = "POST"` the method is unsure, after `init.body = text` it is not. Or the object goes on, to another name, into a list
or to a function (`prepare(init)`), and all its keys are unsure. The request is possible then: it is linked to the route that the code
says, and when the method is unsure to those of the other methods on that path, if there are at most three in all. What is done to an
object through `module.exports`, or by another file that imports it, is not looked at.

Where a file sets the base address after the client was made (`axios.defaults.baseURL = "/api"`), every call through that client
that has no base address of its own is linked as possible. What a test file sets counts for tests.
Each request is also an `APICall` node with a `CALLS_ENDPOINT` link to the route; `api_surface` lists them.

A package that is given an address but is not in that list is named by `api_surface`, in one line for all of them, with its
number of calls and a file to look at. An address is a text that begins with `/` or `http`, written in the call or in a
constant of a file, not in a variable inside the function. Routers (`push("/login")`) are named there too.

**Through functions of the project:** `get("/orders")`, where `get` hands its parameter on until a `fetch(url)` sends it, is a request of this
call, and the function around the call `CALLS` the handler. What a function does decides, not its name (`pipeline/languages/ts_sends.py`): a
parameter, or a key of one (`request({ url, method })`), goes into the address or the method, through functions that hand it on or make a text
of it (`urlOf(path)`), a method of a class with `this.base`, or a hook that gives the function back. Where the function in the middle says the
route itself (``load = (id) => fetch(`/orders/${id}`)``), the request is its own and not the caller's. The rules above say how sure the link is. It
is possible only, and for one route alone, when a function does something else to the text (`path.replace(…)`) or can send to several addresses.
Such an `APICall` names the function that was called in `through`. Its parts are noted in the files and put together in every update, so
an edit of `get` changes the requests of all its callers.

**Not found yet:** an address that a `let`, `new URL(…)` or `new Request(…)` holds; a function of the project that a package calls with the
address (`useSWR("/orders", get)`); the
rewrites of a dev proxy; clients without an address in the code (tRPC, GraphQL). An endpoint
whose parameter takes several segments (`{path:path}`, `[...slug]`) is found with one segment only.
