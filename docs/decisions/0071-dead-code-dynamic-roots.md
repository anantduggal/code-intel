# 0071. Code reached without a call: which dynamic patterns keep a symbol alive

**Status:** Accepted. Extends [0070](0070-dead-code-oracle-design.md).

## Context

Dead code is decided from the call graph plus the names read in the source. Some live code is reached by neither:
- a function is registered by a decorator and then called by iterating the registry;
- a constant is read only inside an f-string;
- a method is reached by `getattr` with a computed name.

main confirmed each of these dead. Running code-intel on code-intel found the first two (`@register_invariant`, and
`SENTINEL_PREFIX`, read only by a module-level f-string). The planted oracle has 3 alive controls of each shape, and
main confirmed all 9 dead on click, rich and code-intel.

The opposite mistake is just as easy: keep everything a pattern might reach, and recall collapses. Each rule below
therefore needs evidence in the code itself, and a truly unused neighbour must stay dead (each test checks one).

## Decision

1. **Registering decorators.** A function is alive when its decorator is an in-repo function, or a decorator
   factory, whose body stores one of its parameters in a container: `REGISTRY[name] = fn`, `HOOKS.append(fn)`,
   `.add`, `.register`, `.setdefault`, `.update`, or `setattr(ns, name, fn)`. A decorator that only wraps
   (`functools.wraps`) registers nothing. Matching is by the decorator's bare name, which errs toward alive.
2. **F-string reads.** The names in an f-string's `{interpolations}` are reads, nested format specs included. The
   literal text of a string is not.
3. **getattr by prefix.** `getattr(x, "_handle_" + kind)`, `getattr(x, f"visit_{node.kind}")` and
   `hasattr(x, "clean_%s" % name)` are stored as a read of the prefix. The prefix must be an identifier of at
   least 2 characters, or of 1 on `self` (amended 2026-12-16: `getattr(self, "_" + self.style)` dispatches to that
   class family's `_*` methods, and nothing wider). What the read reaches depends on the object:
   - on `self`, `cls`, `self.__class__` or `type(self)` inside a class: methods with that prefix in the reader's
     class, its in-repo bases and its in-repo subclasses (a base that dispatches to its subclasses' handlers);
   - on any other object: every symbol with that prefix.
   The read is recorded as the symbol's `dead_gap`. `setattr` with a prefix creates names and reads none.
   Amended 2026-12-16: a computed name with no literal prefix, on `self`, inside a class, whose result is called at
   once (`getattr(self, piece)()`, Django's `Formatter.format`) or assigned to a local that the same function calls
   (`handler = getattr(self, method, ...)`, then `handler(...)`, Django's `View.dispatch`) is the empty prefix. It
   reaches any method of the reader's class family. Uncalled (`getattr(self, cache_attr)`) it reads data; outside a
   class it reads nothing.
4. All three go through the same name-read rule as plain reads, so a read inside dead code still does not count.
5. **Third-party registries** are the framework plug-ins' job (`pipeline/frameworks`, ADR 0065): routes, request
   hooks, tasks, pytest and pluggy hooks, Django's conventions. Dead code adds one rule they do not have: `@x` is a
   registration when a module-level `x = HookimplMarker(...)` or `HookspecMarker(...)` exists anywhere in the repo,
   because pluggy's marker is named by the project (`impl`, `hookimpl`, anything).
6. **Attribute reads through an outside module** (amended 2026-12-16). `os.path.join(...)` and
   `whisper.tokenizer.get_tokenizer(...)` read the standard library's `join` and a package's `get_tokenizer`, never a
   repository symbol of that name, so they are not name reads. The root must be bound in the file only by plain
   `import a[.b] [as n]` statements, of modules whose top-level name is not the repository's, and never bound
   another way there. The repository's names are those its paths claim (as `pipeline/py_imports.py` matches
   modules) and those its packaging declares (`package_dir={"shop": "src"}`, the distribution name, `packages`,
   Poetry, Flit and Hatch equivalents; a malformed file declares nothing and fails nothing). A repository whose root
   is itself a package is imported by a name its paths cannot tell, so there no read is dropped. Only a module's
   member counts as outside, at most two attributes from the name (`os.path.join`): `flask.g.store.load()` reads an
   attribute of an object, which may be the repository's. A `from` import keeps its reads: `from django.conf import
   settings; settings.DEBUG` reads a repository setting. A read of the name of a repository function or class with a
   registering decorator (any decorator but `property`, `staticmethod`, `functools.cache` and the like) is kept too:
   `@torch.library.custom_op("ns::gelu")` makes `gelu` callable as `torch.ops.ns.gelu`. Code:
   `pipeline/module_roots.py`, `pipeline/package_names.py`.

## Alternatives

- **Every decorated function is alive** (vulture's default for unknown decorators). Every `@functools.cache` or
  `@property` helper would then hide its deadness. Inspecting the decorator's body costs one parse per file that
  defines a used decorator.
- **getattr with a computed name keeps everything alive.** This is safe, but on Django it would empty the confirmed
  tier. The literal prefix bounds the reach.
- **A prefix reaches every same-prefix symbol in the repo, whatever the object.** The first version did this. On
  Django (git-history parent 7e8cf74d), `setattr(cls, 'get_%s_display' % name, ...)` kept 79 unrelated `get_*`
  methods alive, and `getattr(self, '_get_%s_permissions' % x)` in one backend kept 29 `_get_*` methods of other
  classes alive.
- **Any computed getattr on self reaches the class family.** Django has 22 `getattr(self, name)` calls outside its
  tests. Most read data (`getattr(self, cache_attr)` in related fields, `getattr(self, field_name)` in `Model`), and
  counting them would keep every method of `Model`'s subclasses alive. Calling the result at once is what makes it a
  method dispatch.
- **Ask users to whitelist these.** That stays available (`[dead_code] roots`), but the default has to be right on
  code nobody configured.
- **Third-party decorator patterns in dead code itself.** An earlier version of this branch had its own table
  (routes on any object, Flask hooks, Celery, Django template tags). The framework plug-ins landed on main with the
  same coverage, so the table was dropped to keep one place that knows what a framework calls.

## Evidence

- Tests: `code_intel/tests/test_dead_code_dynamic_roots.py`. Each pattern is alive, and its unused neighbour is dead.
  The framework test's five handlers are covered by the plug-ins; the pluggy marker bound to another name is not,
  and stays dead without rule 5.
- Planted alive controls (`python -m eval.dead.planted run --repo click|rich|code-intel`): see
  `eval/dead/README.md` for the confirmed-tier counts before and after.

## Consequences

- `name_reads` on File nodes gains f-string reads and `prefix*` keys. `pr/diff.py` looks names up exactly, so the
  star keys never match a removed symbol. The extra f-string reads make "removed but still used" findings more
  complete.
- An attribute read through an outside module no longer keeps a repository symbol of that name alive. Such a read
  sometimes kept alive code that was alive for another reason, by luck: Django's `DateFormat.I` was "read" only by
  `re.I`. That is why rule 3's computed dispatch on self landed with rule 6.
- Dispatch through a dict of strings (`HANDLERS = {"refund": "_handle_refund"}` with `getattr(self, HANDLERS[k])`)
  is not covered: the string is read as a value, not as a getattr argument.
