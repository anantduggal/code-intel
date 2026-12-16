---
name: code-intel-call-sites
description: Find every caller or use of a function, method or class - "who calls X", "where is X used", all call sites, usages or references, and before renaming X, changing its signature or removing a parameter. Joins the code graph with a word search, so same-name methods are told apart and nothing is silently missed. Not for literal text (an error message, a config key): plain Grep does that.
---

# Every call site of a symbol: graph ∪ grep, reconciled

Grep finds every line with the name but cannot tell `ctx.fail(` from `self.fail(`. The graph resolves calls through
`self`, `super()` and typed receivers, but it misses calls it cannot resolve (nested functions, dynamic dispatch,
untyped receivers, unindexed files). Neither list alone is the answer. `code-intel sites` joins them and puts every
hit in one class; your job is to decide only the lines it could not.

## Steps

1. **Pin the target.** `code-intel sites <name>` accepts `name`, `Class.method`, `path:name` or `file:line`.
   If it prints candidates (exit 2), rerun with `--pick N` or a `path:name`. If the name has no graph node at all
   (unsupported language, a new file), run `code-intel sites --name <name>`: the word search still runs.
2. **Run it once:** `code-intel sites <target>` (add `--tests` when tests count, `--alias <other name>` for a
   re-export or an assignment alias that is not an `import … as`).
3. **Read only what is open.** The sections are:
   - `CALLS THE TARGET`: graph-confirmed. Do not re-read these.
   - `CALLS ANOTHER SYMBOL WITH THIS NAME`: the graph resolved them elsewhere (it names where). Exclude them, unless a
     line's receiver plainly has the target's type.
   - `UNRESOLVED CALLS`, `OTHER CODE REFERENCES`, `STRING LITERALS THAT ARE EXACTLY THE NAME`, `GRAPH-ONLY`: open.
     Read 3-5 lines around each. The receiver's type, the object passed, or the `getattr` / registry decides.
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

## Not allowed (these caused the measured losses)
- "The graph listed N callers, so that is all of them." Only `Open: 0` says that.
- "Grep found the name in file F, so F's function calls X." `CALLS ANOTHER SYMBOL` says otherwise.
- Answering with the outer def when the call sits in a nested function.

## Before you answer (gate)
- [ ] `sites` ran on the exact target (not a same-name symbol).
- [ ] Every open line was read and decided: added, or excluded with its reason.
- [ ] Each answer item is the def that contains the call line.
- [ ] Your answer says if anything stayed undecided, and why.
