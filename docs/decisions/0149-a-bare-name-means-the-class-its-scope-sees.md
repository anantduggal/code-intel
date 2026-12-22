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
- Of two module-level imports that bind one name, the later statement wins. An import in a function changes nothing
  for the module.

## Alternatives

- **Order the old index by line.** Both builds then agree, on a wrong parent.
- **Drop ambiguous names.** No wrong edge, but the right one is lost, and node ids already hold the scope.

## Evidence

- Graded against Python, not against our graph: `code_intel/tests/python_scope_oracle.py` runs small files and reads each
  class's `__bases__`, and reads large ones with `ast`.
- A refresh after a one-function edit of Django's `query.py`: 90 wrong before, 0 after.
- Same-file parents that were wrong in a full build (`python eval/same_file_bases.py GRAPH.db REPO`): Django 5.1.4, 92 before and 0 after, of 1,920; cpython 3.13.1, 449
  before and 1 after, of about 4,070. The one left rebinds the name with an assignment (`G = Generic`), which the graph
  does not record.
- 20 consecutive Django commits, each refreshed and built clean: same nodes, edges, stored rows and top-10 searches.
- `test_class_scope.py`, and two new steps in the differential replay that fail on the old code.

## Consequences

- Graphs of format 7 are rebuilt once.
- A class redefined in one scope is still one node, so a base that means the earlier definition gets no edge.
