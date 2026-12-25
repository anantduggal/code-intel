---
name: code-intel-call-sites
description: Finds every caller or use of a function, method or class (who calls X, all call sites, usages). Use before renaming X or changing its signature. Not for the names in an answer of `impact`, which has followed them as deep as asked.
---

# Every call site of a symbol: graph ∪ grep, reconciled

**Rule:** run `code-intel sites <X>`, and call the caller list complete only when it prints `Open: 0` or you have read and decided every open line.

Grep finds every line with the name but cannot tell `ctx.fail(` from `self.fail(`. The graph resolves calls through
`self`, `super()` and typed receivers, but it misses calls it cannot resolve (nested functions, dynamic dispatch,
untyped receivers, unindexed files). Neither list alone is the answer. `code-intel sites` joins them and puts every
hit in one class; your job is to decide only the lines it could not.

## Steps

1. **Pin the target.** `code-intel sites <name>` accepts `name`, `Class.method`, or `path:line` (the def holding that line).
   If it prints candidates (exit 2), rerun with `--pick N` or a `path:line` inside the def you mean. If the name has no graph node at all
   (unsupported language, a new file), run `code-intel sites --name <name>`: the word search still runs.
2. **Run it once:** `code-intel sites <target>` (add `--tests` when tests count, `--alias <other name>` for a
   re-export or an assignment alias that is not an `import … as`).
3. **Read only what is open.** The sections are:
   - `CALLS THE TARGET`: graph-confirmed. Do not re-read these, except a line marked `(uncertain)`: that call may reach the target
     or another definition (a method that a subclass overrides), so read what the receiver can be.
   - `CALLS ANOTHER SYMBOL WITH THIS NAME`: the graph resolved them elsewhere (it names where). Exclude them, unless a
     line's receiver plainly has the target's type.
   - `UNRESOLVED CALLS`, `OTHER CODE REFERENCES`, `STRING LITERALS THAT ARE EXACTLY THE NAME`, `GRAPH-ONLY`: open.
     Read 3-5 lines around each. The receiver's type, the object passed, or the `getattr` / registry decides.
   - `LOCAL NAMES`: a parameter or local variable that shares the name. Not a use; skip it.
   - `INSIDE ITSELF`: the header of its own method, a field of its own type. Not a use; edit it when the type is renamed.
   - Imports, definitions, prose in strings / comments, unindexed files: not calls. For a rename or removal they
     are sites to change too.
4. **Answer** with the enclosing defs (the `in …` column), innermost def first: a call inside a nested function
   belongs to the nested function (`outer.inner`), not to `outer`.

## Graph gap or real absence
- No callers, but the name is public or used by a framework (decorator, registry, entry point, template, config):
  not evidence of no use. The `--name` word search and the string-literal section decide.
- A hit `sites` marks `[the graph credits the outer def …]`: report the nested def it names.
- A staleness note (graph behind HEAD): files changed since the build may hold new calls; their hits are listed
  but their classes may be wrong, so read them.
- Real absence = no graph caller AND no unresolved, reference, string or graph-only line left.

## Do this (each fixes a measured loss)
- Call the list complete only on `Open: 0` or after deciding every open line; otherwise say it is a lower bound.
- Use `CALLS ANOTHER SYMBOL` to exclude a grep hit, unless its receiver plainly has the target's type.
- Credit a call inside a nested function to the nested def (`outer.inner`).

## Before you answer (gate)
- [ ] `sites` ran on the exact target (not a same-name symbol).
- [ ] Every open line was read and decided: added, or excluded with its reason.
- [ ] Each answer item is the def that contains the call line.
- [ ] Your answer says if anything stayed undecided, and why.
