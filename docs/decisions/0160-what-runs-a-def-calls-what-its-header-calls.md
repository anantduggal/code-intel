# 0160. What runs a def calls what its header calls

**Status:** Accepted. Extends [0016](0016-nested-defs-are-their-own-symbols.md).

## Context

`def read(db=Depends(get_db))` and `def read(q: Annotated[int, Query()])` call and name code outside the body. For a
def at module level or in a class nothing recorded them, so a change to `get_db` listed no user in a FastAPI project.
Python makes these calls once, as the `def` statement runs (from Python 3.14 on, those in an annotation when somebody asks
for the annotations, PEP 649). No call of `read` makes them. Still, `read` is what it is
because of them: a change to `Depends` or `get_db` changes `read`.

FastAPI recommends to write the annotation once, `SessionDep = Annotated[Session, Depends(get_db)]`, and to name it in
each route, often from another file. Then the header of `read` holds nothing but a name.

## Decision

- **The scope that runs the statement calls what stands in a header or a decorator**: the module, the class body or the
  function around it. This holds for default values, annotations, the return annotation and a class's bases.
- **The def or class has a reference to each thing so called**, with `built_by` in its metadata. It is no call, so
  `callers` lists it apart, and `impact` follows it like any other use.
- **A function that is only handed over there** (`get_db`) is used by the def itself.
- **A type alias in an annotation stands for its value.** It is found as any imported name is, through re-exports and in
  the value of another alias. A text in `Literal[...]` is a value and one behind the first argument of `Annotated[...]` is
  metadata: neither names a type. The def refers to what the value calls and is handed; the calls stay the alias's module's.
- **The names in a header are the enclosing scope's**, not the parameters'. In a class body, a name bound further up hides
  the module's.
- **With `from __future__ import annotations` nothing calls what an annotation holds**, as Python does not evaluate it.
  The reference stays.

## Alternatives

- **The module's call alone.** True at run time, but a dependent then reads "main.py", not which of its 40 routes uses
  `get_db`, and no test of a route leads there.
- **The def's call alone.** It names the route, but says that `read` calls `Depends` each time, which it never does.
- **A rule for FastAPI's `Depends`.** Any function can be handed over in this way; Python's own evaluation order covers all.

## Consequences

- One statement gives two links of different kinds. A count of callers holds only the call.
- A function that is decorated depends on its decorator, so `impact` on a decorator names what it decorates.

## Evidence

`test_calls_def_headers.py` fails without the change.
