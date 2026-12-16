---
name: code-intel-impact
description: Finds what breaks if a function, method or class changes - its callers one, two or three levels up (the blast radius) and the tests that reach it. Use it before editing a function, and whenever asked what a change could affect, what depends on X, or which tests to run for X. Takes the graph's levels, then checks each level against a word search so nothing the graph cannot resolve is lost.
---

# Impact of changing X: who is affected, level by level, and which tests to run

**Rule:** check every level with `code-intel sites`; `impact` alone is a lower bound.

The graph walks callers level by level in one call. But a caller it could not resolve is also missing from every
level above it, and a call inside a nested function is credited to the outer function. So: take the graph's levels,
then check each level with `code-intel sites`, which joins the graph with a word search.

## Steps

1. **Graph levels:** `code-intel impact <X> --depth 2` (use the depth the question asks for). Note each dependent's
   depth, and the "Tests that reach it" line. An ambiguous name lists candidates: rerun with `--pick N`.
2. **Level 1, checked:** `code-intel sites <X>`. Its graph-confirmed callers, plus every open line you read and
   decide (unresolved calls, references, strings, graph-only), are level 1. Where `sites` names a nested def
   (`outer.inner`), it replaces `outer`.
3. **Level 2, checked:** for EACH level-1 caller `C`, run `code-intel sites <C>`, all of them in one message (use `path:line` of one of its call lines from step 2 if the name is
   common; for a nested def `outer.inner` with no graph node, use `--name inner`). Its callers are level 2. Go one
   level further only if the question asks for depth 3.
4. **Tests to run:** the impact line "Tests that reach it", plus `--tests` hits from step 2. Run the narrowest first.
5. **Answer:** level 1 first, then level 2, each item as `path:Qualified.name` (the def that contains the call; a method defined more than once in its
   file, a Java overload or several Rust trait impls, adds its parameter types: `Counter.add(String)`).
   Leave out the target itself and anything the question excludes (tests, examples).

## Graph gap or real absence
- A level-1 caller found by `sites` but missing from `impact`: the graph missed it, so its own callers are missing
  from impact's level 2 too. Step 3 covers them.
- `impact` lists a function at level 2 that `sites` at step 3 does not confirm: keep it only if you read its call.
- A caller reached only through an untyped receiver (`self._adapter.init_db()`, `obj.run()`): `sites` lists it as
  an unresolved call. Read the attribute's assignment to decide.
- Zero callers at level 1 for a public name: not "nothing breaks". See the strings and references sections, and
  look for registration (decorators, entry points, URL routes, plug-in tables).

## Do this (each fixes a measured loss)
- Answer from `impact` plus the `sites` checks: `impact` alone is a lower bound wherever `sites` has open lines.
- Go to the depth the question asks for: two levels means level 2 as well.
- Credit a call inside a nested function to the nested def.

## Before you answer (gate)
- [ ] `sites` ran on X and on every level-1 caller.
- [ ] Every open line was decided.
- [ ] Each item is the innermost def containing a call, ranked by level.
