# 0019. Classes defined in defs are their own symbols

**Status:** Accepted. Extends [0016](0016-nested-defs-are-their-own-symbols.md), which left these classes for later.

## Context

[0016](0016-nested-defs-are-their-own-symbols.md) made a def nested in a def its own node. A class defined inside a
def stayed unextracted, so every call in its body and methods was credited to the def.

- **Missed callers.** Four of the 12 callers that click and rich still missed against the compiler oracle came from
  this:
  - click: `HelpFormatter.write_heading` called through `super()` in a test-local `CustomFormatter.write_heading`;
    `style` called from that method and from a test-local `CLIError.format_message`.
  - rich: `Console.end_capture` called from `test_render_ascii` on an instance of its local `AsciiConsole(Console)`.
- **Wrong caller.** `callers style` named the test function instead of the method that makes the call.
- **Incremental noise.** The name cascade compares the stored graph's definition names with a regex over the edited
  source. The regex matches `class` at any indent, so a class in a def looked newly added on every edit of its file.

How common, by an `ast` count:

| Repo | Classes in defs | Their methods | Calls in them |
|---|---|---|---|
| click | 34 | 22 | 19 |
| rich | 49 | 39 | 10 |
| code-intel | 0 | 0 | 0 |

## Decision

- **Nodes and edges.**
  - A class defined in a def or method is a `Class` node named `<owner>.<name>` (`test_render_ascii.AsciiConsole`).
  - It has Method nodes and nested classes, as a module class has.
  - It carries `metadata.nested_in` = the owner, and a `DEFINES` edge runs from the owner to it.
- **Calls.**
  - Each method is its own scope with the class as `self`, so `self.m()`, `super().m()` and override dispatch work
    as for a module class.
  - A method sees the def's names as a closure does. Python gives it no view of its class body's names.
  - The class body's own statements, and its members' decorators and default values, are the class's calls, as a
    module class body's are. The class's own decorators and bases run in the def.
  - In the def, `Foo()` calls the class (`same_file`, 1.0). An instance (`x = Foo()`, `x = Foo.make()`) types its
    receiver, through the scope hint `local_class`. A module-level name never binds to the class.
- **Consumers.** 0016's rules for nested defs now cover nested classes too.
  - Impact, its hubs and `trace` follow `DEFINES` from a Function or Method to a Class, as to a Function (0.9).
  - Dead code counts the owner as a user of its nested classes.
  - Every bare-name resolver ranks a class inside a def or class after module-level definitions and methods.
- **Rebuild trigger.** `pipeline.GRAPH_FORMAT` goes to 4.

## Alternatives

- **Keep crediting the def:** the four misses above, and a wrong caller in `callers` and impact.
- **Type `self` and `super()` inside the def, but keep crediting the def:** the caller stays wrong, so each oracle
  pair stays missed and adds a pair the oracle lacks.
- **Make a class depend on its methods in impact, so a nested class's method reaches the def through the class:** a
  rule that sees only node kinds cannot tell a class in a def from a module class. For a module class it would add
  every user of the class to every method's impact. See Consequences.

## Evidence

Graphs at the parent `977962e` → this change. Mac runs, UNAUDITED.

- **Compiler oracle**, depth-1 callers, the 150 targets per repo of the graph-recall-dev oracle rows. Pb leaves out
  `override_dispatch` predictions.

  | Repo | Recall | Pb (pairs the oracle lacks) |
  |---|---|---|
  | click | 0.9745 → 0.9855 (268 → 271 of 275) | 0.9640 → 0.9679 (10 → 9) |
  | rich | 0.9886 → 0.9909 (433 → 434 of 438) | 0.9272 → 0.9274 (34 → 34) |
  | code-intel | graph identical | graph identical |

- **CALLS.**
  - click: 1,736 → 1,777 pairs, 42 added, 1 moved.
  - rich: 3,704 → 3,756 pairs, 55 added, 3 moved.
  - Each moved pair now comes from the nested method that makes the call.
- **Dead code.** The new nodes are all classified alive (click 56, rich 88), and no existing symbol changes status.
- **Depth-3 impact** over the same targets:
  - Dependents: click 2,554 → 2,570, rich 2,539 → 2,541.
  - Test files reached: click 230 → 237, rich 344 → 344, none lost.
  - Dependents lost: 2 on click (`style` → `test_context_formatter_class`) and 5 on rich (`Console.capture` →
    `install` and its 4 dependents). Each call now sits in a nested class's method that nothing calls directly.
- **Cost.**
  - Full build user time, median of 3 interleaved runs: rich 4.47 → 3.94 s, click 2.58 → 2.42 s (noise).
  - Edge and type-source cascade, summed over every one-file edit: click 232 → 239 files, rich 689 → 689.
  - Name-cascade files re-done for names that did not change: click 131 → 87, rich 3,659 → 3,507.

## Consequences

- **More symbols.** click gains 35 nodes and rich 58. Search and `context` can return them, and a bare-name lookup
  ranks them last.
- **Impact through a nested class's method stops at the method unless something calls it.** The owner is reached
  when the def calls the method on an instance (`x.m()`). It is not reached when the class is only passed or
  registered (`formatter_class = CustomFormatter`).
- **Classes in classes rank lower too.** `Outer.Inner` now ranks after module-level definitions in a bare-name
  lookup. Python never binds it by its bare name outside `Outer` either.
- **Incremental builds after an upgrade.** As with 0016, the format bump covers only the no-op case.
