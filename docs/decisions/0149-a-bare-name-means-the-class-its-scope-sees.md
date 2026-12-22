# 0149. A bare name means the class its scope sees

**Status:** Accepted (`pipeline/class_scope.py`, `pipeline/type_names.py`, `pipeline/call_tracer.py`; graph format 8).
Refines [0041](0041-incremental-equals-full-on-every-stored-column.md) for files that define one class name twice.

## Context

Heritage and type analysis looked a class up by (file, name) and kept the last one read. A test file often defines
`Parent` in every test method, so each `Child(Parent)` was linked to the same `Parent`. Which one depended on the order of
the graph's nodes: source order in a full build, id order in a refresh. So both builds were wrong, in different ways, and
a one-function edit on Django rewrote about 29,800 edges as the communities followed the moved links.

Call tracing had the same shape twice. Its module-scope index also held classes written in class bodies (`Meta`, `Media`),
and it looked a nested class's base up at module scope. Two imports that bind one name were ordered by edge order.

## Decision

- `class_in_scope` answers by Python's rules: the scope the statement is in, each function around it, then the module. A
  class body is seen only by what is written directly in it. A base class is read as the statement runs, so a class
  defined further down does not count yet.
- Heritage, annotations and call tracing all use it. Call tracing asks it for base classes and for the type of a
  receiver: a parameter, a return, an attribute of the class body (`item: Item` in `Cart` is `Cart.Item`).
- A class in a class body stands for its bare name only when the file has no other class or function of that name.
- Of two module-level imports that bind one name, the later one wins when neither stands in a branch. An import in a
  function changes nothing for the module.
- An import in a branch (`if`, `try`, `with`, a loop) may not run, or not last, and the source does not tell. So when
  imports in branches compete for a name, each of them is possible: the ones found in the repository get a link, at 0.6,
  the confidence of an override that may run. A name that only one import binds keeps its certain link.
- What follows from such a name (base classes, annotations, receivers, a module that takes the name from this one) is
  worked out for each of its choices, and nothing reached through one is certain. A lookup is worked out once, on its own,
  and gives all it may find; what uses it goes through those answers, not through the choices behind them (`_Ways` in
  `pipeline/call_tracer.py`). So the work does not double with each name, and a link may stand for choices that never meet.
- A base that may be one of several classes makes unsure only what Python would look up after it: in `class K(Base, Opt)`
  what `Base` has stays certain, in `class K(Opt, Base)` it is possible. With such a base on the way the bases are searched
  in Python's order, else breadth-first as before.

## Alternatives

- **Order the old index by line.** Both builds then agree, on a wrong parent.
- **Work out which branch runs.** It takes what each `except` catches, whether a module and its names exist, and what is
  installed. Each version of the rule had another case where Python did something else.
- **Drop ambiguous names.** No wrong edge, but the right one is lost, and node ids already hold the scope.

- **Resolve once for every combination of choices.** No link that can't happen, but one class with 18 optional bases took
  half a minute.

## Evidence

- Graded against Python, not against our graph: `code_intel/tests/python_scope_oracle.py` runs small files and reads each
  class's `__bases__`, and reads large ones with `ast`.
- Same-file parents that were wrong in a full build (`python eval/same_file_bases.py GRAPH.db REPO`): Django 5.1.4, 92
  before and 0 after, of 1,920; cpython 3.13.1, 449 before and 1 after, of about 4,070. The one left rebinds the name
  with an assignment (`G = Generic`), which the graph does not record.
- 20 consecutive Django commits, each refreshed and built clean (`python -m eval.perf.replay_delta REPO OUT -n 20`):
  same nodes, edges, stored rows and top-10 searches.
- Which import binds a name, and which class a receiver has: `test_class_scope.py` runs each small module and asks
  Python. Of 600 generated modules with nested branches, whatever Python runs is among the links, and no certain link is
  to anything else.
- 180 generated sets of modules that take a class from each other, two to four of them through an `if` / `else`: every
  method that Python runs under some combination of the conditions is linked, and none of several is certain.
- `test_class_scope.py`, and two new steps in the differential replay that fail on the old code.

## Consequences

- Graphs of format 7 are rebuilt once.
- A function called only through such a name has callers at 0.6: it is not reported as dead, `context` marks each caller
  as uncertain, and `trace` prints the confidence.
- Not covered: a later import outside the branches settles the name for the whole module, also for a class statement above
  it; `from m import *` brings no link for a name that `m` binds in branches; a module that `m` imported under another
  name (`import x as y`) is missed when it is taken from `m`.
- A definition in a branch (`except ImportError: def run(): ...`) still wins over an import of the same name.
- A class redefined in one scope is still one node, so a base that means the earlier definition gets no edge.
