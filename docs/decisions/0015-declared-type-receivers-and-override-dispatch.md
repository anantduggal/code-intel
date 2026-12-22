# 0015. Receivers typed from declared facts, and calls that dispatch to overrides

**Status:** Accepted (`59029d9`, `3bf21a9`). Extends [0003](0003-resolution-tiers-and-confidence.md).

## Context

[0003](0003-resolution-tiers-and-confidence.md) made every Python `CALLS` edge precise: Jedi agreed with all of the
edges it could judge. The cost was recall. A method call was resolved only on `self`/`cls`, or on a receiver
constructed in the same function. Two blind spots followed.

- **Receivers whose type the code declares were left out.**
  - Examples: `self.console.print()`, `x: Style`, `make().render()`, `self.items[0].total()`.
  - On the base commit (`d5d1d2c`), the graph had 0.551 of Jedi's (caller, callee) pairs on click and 0.487 on rich
    (`eval/jedi_recall.py`, the lenient rule of that time).
- **A call on a base-typed receiver never reached the overrides that run.** In-repo overrides with no caller at all:
  click 66 of 70, rich 36 of 48. Impact on an override was therefore empty, and dead code had to be told about them.

## Decision

- **Receiver types come only from facts the code states,** collected per def and per class
  (`pipeline/py_declared_types.py`):
  - parameter, return and attribute annotations (`Optional[T]`, `T | None` and string annotations included);
  - constructor and class-alias assignments;
  - `self.x = ...` in methods.

  A bounded resolver follows aliases, return annotations and base classes from those facts. The edge keeps the
  `receiver_method` tier (0.8).
- **A call on a declared receiver also reaches the overrides.** "Declared" here means `self`, `cls`, an annotation
  or an attribute type, but not an exact constructor (`x = T()`). Such a call also gets an edge to every in-repo
  override of the method in the classes below that type. The tier is `override_dispatch`, at confidence 0.6, and
  the edge carries `dispatch_of`, the method it overrides.
- **Dispatch is a whole-graph post-pass.** It deletes and re-derives every `override_dispatch` edge on each build,
  full or incremental, so an incremental build gives the same edges as a full one.
- **A `self.m()` that no base answers dispatches too** (2026-12-21). A template method (`Storage.save` calling
  `self._save`, which only subclasses define) reaches each subclass's `m`. When `m` is a class attribute that holds a
  class (`storage_class = FileStorage`), it reaches that class, and any other class a subclass sets there. There is no
  resolved edge to mark, so the File node keeps these calls (`open_self_calls`) for the post-pass.
  The classes that `m` may hold are searched in Python's order (C3); whether a base answers `m` at all is looked up
  breadth-first. A class that always sets `m` to something else hides its bases. One that sets it in a branch, a loop, a
  `try` or a method, only declares it (`m: type[T]`), or has a `del m` in its body does not, since a lost caller costs
  more here than an extra one.
  "`self`" is the method's first parameter, whatever its name, when the method only reads it, the class body
  does not bind the method again (`go = staticmethod(go)`), and no decorator but `property` and `classmethod` stands on
  it, in a file that can only mean the builtins by them. Otherwise there is no such link. Code outside the class body
  that replaces the method (a class decorator, `Parent.go = ...`) is not seen, as for any `self.m()`.
- **Exact receivers never dispatch,** and neither does a resolved call of a dunder method. A dunder method that no class
  or base has is reached in the subclasses where the code calls it by name (`self.__call__()`).

## Alternatives

- **Interprocedural value flow** (a PyCG-style assignment-graph fixpoint). It reaches about 0.94 recall on the
  PyCG micro-benchmark, but it is a whole-program analysis. It belongs to a separate precise mode, not to a build
  that must stay linear and incremental.
- **Jedi as a fallback resolver for what stays unresolved.** Jedi is the grader (`eval/jedi_calls.py`), and a grader
  must not be part of what it grades.
- **Pick one override per call site.** That would be wrong for every call site whose runtime type is the other
  subclass. Leaving overrides out was the status quo, and it hid real callers.
- **Give dispatch edges the `receiver_method` tier.** Jedi cannot see dispatch, so those edges would have read as
  disagreements, and consumers could not tell "calls this" from "may run this".

## Evidence

Measured on the branch before it merged; each commit named here is main's copy of the branch commit. Main at
`c0c14dd` builds the same nodes and edges as the branch's final measured graphs on click, rich and
code-intel (`python -m code_intel.graph_diff <measured graph> <main graph>`).

- **Call-site recall against Jedi** (`python eval/jedi_recall.py --db <graph.db> --src <repo>`, lenient rule), base
  `d5d1d2c` → declared types and dispatch (`3bf21a9`):

  | | Base | After |
  |---|---|---|
  | click | 0.551 | 0.924 |
  | rich | 0.487 | 0.913 |

- **Jedi precision of all CALLS edges** (`python eval/jedi_calls.py edges`): 1.000 on click, 0.999 on rich.
- **Dispatch edges by verdict** (dispatch is graded as its own DISPATCH verdict, `c605516`):
  - click: 67 edges; 53 DISPATCH, 0 DISAGREE, 14 unknown.
  - rich: 39 edges; 34 DISPATCH, 1 AGREE, 2 DISAGREE, 2 unknown. The two DISAGREE came from a subscripted generic
    base, `PromptBase[bool]`, fixed in `f626c50`.
  - At `118ed62`, with nested defs: click 67 edges, 53 DISPATCH, 0 DISAGREE; rich 41 edges, 36 DISPATCH, 0 DISAGREE.
- **code-intel, against the pyright oracle** (`eval/oracle`): depth-1 caller recall 0.935 → 0.985 (259 of 263), at
  precision 1.0.
- **PyCG micro-benchmark** (`python eval/pycg_micro.py`, in-program edges, 696 cases): P 0.886 / R 0.409 → P 0.883 /
  R 0.440 with declared types.
- **Dead code:** the labelled confirmed-dead precision stays 1.0 on click, rich and code-intel, with 0 true dead
  symbols lost (`python eval/score_labels.py`).

## Consequences

- **Impact and `callers` name more real callers,** and impact on an override is no longer empty. An
  `override_dispatch` edge is shown as "may dispatch", and `trace` says "may dispatch to this override",
  or "may build this class" for a class that an attribute holds.
- **Precision views must separate the dispatch tier.** Against Jedi it is graded as DISPATCH, never as
  disagreement.
- **Over-listing on purpose.** A call site whose runtime type is always one subclass also lists the other
  overrides, at 0.6.
- **Dead code reads a dispatch edge as rapid type analysis does.** An override reached by dispatch runs only on an
  instance of its class or of a subclass. So for dead code its users are those classes, not the calling site.
  Otherwise every override of a never-built subclass would stay alive, and everything only it calls.
- **Still unresolved:** unions, `isinstance` narrowing, bound-method aliases (`f = obj.m; f()`) and element types
  of containers. Each is a further rule with its own evidence.
