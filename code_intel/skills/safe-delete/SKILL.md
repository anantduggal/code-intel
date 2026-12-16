---
name: code-intel-safe-delete
description: Decides whether a function, method, class or module is dead (unused) and safe to delete, or which of a set of candidates are. Use it before deleting code and whenever asked if something is unused. Combines the graph's dead-code verdict with a reconciled search for every use, including dynamic ones (getattr, registries, entry points, templates, config), and the tests that reach it.
---

# Is X dead? Three checks must agree before "safe to delete"

**Rule:** say `dead` only when the graph verdict, `code-intel sites` and the dynamic-use checks all agree.

"No callers in the graph" is not "unused": a decorator registration, an entry point, a `getattr`, a template or a
config file can call it. A symbol is dead only when the graph, the word search and the dynamic-use checks agree.

## Steps

1. **Graph verdict:** `code-intel dead <path>` for a file or folder (add `--possibly` to see suspects), or
   `code-intel where <name>` for one symbol (it shows the dead-code status and its reason).
2. **Every use, reconciled:** `code-intel sites <X> --tests`. Dead needs: no `CALLS THE TARGET` and no
   `DECORATES` outside tests, and every open line (unresolved, reference, string literal, graph-only) decided as
   not a use of X.
3. **Dynamic and external uses:** the `sites` sections for string literals and unindexed files (entry points in
   `pyproject.toml` / `setup.cfg`, plug-in tables, URL routes, templates, settings, `__all__`). A public name in a
   library's API is alive for its users even with no internal caller: say so.
4. **Tests:** `code-intel impact <X>` ("Tests that reach it"). Used only by tests = test-only: deleting it means
   deleting those tests.
5. **Verdict per symbol:** `dead` (all checks agree), `test-only`, `alive` (with the line that uses it), or
   `unsure` (with what would decide it). If you may edit and run code, confirm a `dead` verdict by deleting it and
   running the tests that import its module.

## Do this
- Treat the graph's `dead` as a candidate: steps 2 and 3 decide.
- Check registrations and string uses before calling a name unused: they do not look like calls.

## Before you answer (gate)
- [ ] All three checks ran for each candidate.
- [ ] Each verdict cites its evidence (`path:line` of a use, or the checks that found none).
