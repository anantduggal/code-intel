# 0065. Framework plug-ins state what a framework calls on the code's behalf

**Status:** Accepted (framework plug-in registry, `pipeline/frameworks/`; `6e3004d` to `e5710c8`). Extends
[0012](0012-dead-code-roots-before-dead-code.md): framework plug-ins are how a language's framework roots get
modelled.

## Context

A framework calls code that nothing in the repository calls: route handlers, ORM hooks, CLI commands, fixtures,
migration steps. Two consumers need to know which code that is:
- the graph needs the routes (`Endpoint` nodes) to answer "what serves `GET /orders/{id}`" and, later, to link
  frontend API calls to backend handlers;
- dead code needs the framework-called symbols as roots, or it reports them as unused.

Before this change, both were hard-coded:
- **Routes.** Only FastAPI decorators were seen, and only on an object literally named `router` or `app`, with the
  prefix declared in the same file.
- **Alive roots.** One regex list in `constants.py` (`FRAMEWORK_ALIVE_PATTERNS`). It matched decorator text only,
  so it could not see Django's `urlpatterns`, base classes or settings strings, and it mixed one organisation's
  conventions in with public frameworks.

On three public apps scored with `eval/score_routes.py`, the old code found none of the served routes.

## Decision

1. **One plug-in per framework**, behind a small contract (`pipeline/frameworks/base.py`):
   - `endpoints(ctx)` yields routes as method, path and handler;
   - `alive(ctx)` yields roots, plus declarative rules (decorators, out-of-repo base classes with the methods the
     framework calls, function names, file globs).

   Built-ins are registered in `pipeline/frameworks/__init__.py`. Others ship under the `code_intel.frameworks`
   entry-point group.
2. **Nothing organisation-specific is built in.** A team's conventions go in `.code-intel.toml`
   (`[dead_code] alive_decorators/alive_patterns`, `[[entry_points.decorators]]`), read by one config plug-in.
3. **Extraction is static.** Router objects are found by their constructor, following one import. Prefixes are
   resolved from literals, f-strings, string constants and settings defaults. Mount chains (`include_router`,
   `register_blueprint`, `include()`) are composed across files. A prefix that stays unresolved is kept and marked
   `prefix_dynamic`.
4. **Base-class rules count only bases that resolve outside the repository**, following in-repo bases. Base-class
   and name rules run only when the repository uses the plug-in's package.
5. **One canonical path form:** every parameter style becomes `{name}`, and the declared form stays in `raw_path`.
6. **Expansion is bounded.** Django include chains are expanded breadth-first from `ROOT_URLCONF` and the URLconfs
   nobody includes, keeping at most 8 mount points per URLconf, so include cycles terminate.
7. **A plug-in failure is logged, never fatal.** Each plug-in's time is logged. File bytes and trees are shared
   between the endpoint and alive stages of one build, then released.

## Alternatives

- **Extend the regex list:** decorator text cannot express data flow (router objects, prefixes, includes) or base
  classes, and it would stay Python-only.
- **Import the app and read its route table** (`app.routes`, `url_map`, `get_resolver()`): exact, but it executes
  user code at build time and needs the app's dependencies installed and configured. It is the right oracle for
  scoring, not a build step.
- **Tree-sitter queries only:** queries find decorators and calls, but composing prefixes across files needs import
  resolution and constant folding, which the plug-ins share through `PyIndex`.
- **Match base classes by simple name:** a repository's own `BaseCommand` would be taken for Django's. click is the
  measured case.

## Evidence

Measured on the branch that introduced this record.

- **Routes:** `eval/score_routes.py` against hand-listed routes of pinned public apps (`eval/labels/routes/`). Rows
  are method and canonical path, and each handler was checked against source.

  | App | Routes | Before | After (precision / recall, strict) |
  |---|---|---|---|
  | full-stack-fastapi-template 0.12.0 | 23 | 0 | 1.00 / 1.00 |
  | flask 3.1.3 `examples/` | 20 | 0 | 1.00 / 1.00 |
  | encode/rest-framework-tutorial f6a1ab5 | 12 | 0 | 0.83 / 0.83 (1.00 / 1.00 when `ANY` matches any method) |

  Before, the FastAPI template's 23 handlers were found at the unprefixed path (`/items/`, not `/api/v1/items/`).
- **Dead code:** on the Flask 3.1.3 examples, dead goes from 3 to 0 and possibly dead from 3 to 1. All 5 flips are
  route handlers or request hooks. Measured with the code just before (`f9f7803`) and with `e5710c8`:
  `code-intel build --repo <flask clone> --db <out>/graph.db`, then
  `code-intel dead examples --possibly --json --db <out>/graph.db --repo <flask clone>`.
- **No change on repos without web frameworks:** `python -m code_intel.graph_diff MAIN BRANCH --attrs` on click 8.1.8
  and rich 13.9.4 shows no difference.
- **Base classes by simple name:** a repository's own `BaseCommand` and its subclasses (click has both) would be
  taken for Django management commands whenever the repository also uses Django.
  `test_a_base_class_named_like_djangos_counts_only_when_it_is_djangos` pins that only a base resolving to Django's
  counts.
- **Unbounded include expansion:** on Django 5.1.4 it gave 43,526 routes and stalled process detection. The bound
  gives 947; see `test_django_include_cycle_is_bounded`.

## Consequences

- Adding a framework means adding one module. It must be scored with `eval/score_routes.py` and its per-build cost
  measured.
- More endpoints reach every consumer of `Endpoint` nodes. Two consumers that scanned all edges per endpoint
  (process detection and the router-mount check) were rewritten to index edges once. A new consumer must not
  scale with endpoints × edges.
- An incremental build re-extracts only the changed files' routes. A prefix edited in another file stays stale for
  unchanged files until the next full build.
