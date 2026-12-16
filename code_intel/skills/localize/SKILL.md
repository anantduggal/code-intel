---
name: code-intel-localize
description: Finds where a fix belongs - given an issue, bug report, stack trace, failing test or feature request, ranks the existing functions and methods whose code must change. Use it whenever asked which code to change for an issue. Searches the issue's anchors first (names, messages, paths, frames), follows the code graph one or two hops to where the behaviour is produced, and confirms by reading.
---

# Localize an issue: anchors, then the graph, then read

**Rule:** rank a function only after reading its body and seeing that changing it changes the reported behaviour.

The issue names things (a class, an error message, a setting, a file, a stack frame). Those are anchors, and
grep or `where` finds them exactly. The fix is often not at the anchor but one or two calls away: where the
behaviour the issue describes is produced. The graph walks those hops; reading confirms them.

## Steps

1. **Anchors.** From the issue, list: identifiers (code font, `CamelCase`, `snake_case`, dotted paths), quoted
   error text, file paths and line numbers, stack frames (innermost first), and the behaviour in 3-6 words.
2. **Find each anchor**, one call per kind:
   - an identifier: `code-intel where <name>` (every definition, its caller count);
   - error text, a setting, a string: Grep the literal (the graph adds nothing for text);
   - a stack frame or `path:line`: read that function;
   - if the `search` tool is available, call it with the issue's title and its key sentence.
3. **Follow the behaviour, 1-2 hops.** For the 2-4 best anchor defs:
   - an entry point or API (what the user calls): read its body and follow the call that produces the behaviour
     (`code-intel impact <def> --depth 1`, "Calls into");
   - a low-level helper: who uses it the way the issue describes (`code-intel sites <def>`);
   - never stop at a call site: open the function it calls before ranking the caller.
4. **Confirm by reading** each candidate's body: would changing THIS code change the behaviour the issue reports?
5. **Rank up to 10**, as `path:Qualified.name` (`Class.method`, Go `Type.Method`, Rust `Type.method`, a constructor
   `Class.__init__` or Java `Class.Class`). A method defined more than once in its file (a Java overload, several
   Rust trait impls such as `from`) adds its parameter types: `Counter.add(String)`, `Packet.from(Header)`. First the
   def whose body must change; then every other def the fix also touches (an override, a sibling method doing the
   same thing, the caller passing the wrong value): fixes often touch several. Existing code only: a function the
   fix would add does not count.

## Graph gap or real absence
- `where` finds no definition: the name may be dynamic (a setting, a string key), in an unindexed language, or not
  exist. Grep it before concluding.
- The anchor is in a test or a doc: follow it to the code it exercises or documents.
- A method that overrides (or is overridden by) the anchor can be where the behaviour lives: check the class's
  parents and subclasses (`code-intel sites <Class>` lists them).

## Before you answer (gate)
- [ ] Every identifier the issue names was located (or shown not to exist).
- [ ] Top 1 was read and explains the reported behaviour.
- [ ] Each candidate is a def that exists at this commit, written as `path:Qualified.name` (types if overloaded).
