---
name: code-intel-change
description: Finds everything a cross-cutting change must touch - removing a feature flag, dropping a deprecated function, class or parameter, renaming or migrating an API, removing a dead feature or endpoint, a breaking dependency bump, or changing a config key or env var. Use it before making such a change or when asked to list its sites. Lists every code, test, config and doc site, plus the code the change leaves dead, so no call site is left behind.
---

# A change that must reach every site: enumerate, decide each, repeat until nothing new

**Rule:** run `code-intel sites` on every handle of the thing (symbol, aliases, string keys, wrappers), decide every hit, and repeat on the code the change makes dead until a round adds nothing.

A missed call site is a bug left in the code. Grep finds names but not aliases or calls it cannot tell apart; the
graph finds resolved calls but not strings, config or docs. Use both, decide every hit, and repeat for the code
the change makes dead.

## Steps

1. **Name every handle of the thing.** The symbol (`code-intel where <name>`), its aliases and re-exports, the
   string key a flag or setting is read by (`"dark_mode"`, `DARK_MODE`, `--dark-mode`), its env var, and the
   wrapper functions that read it (`is_enabled(...)`, `settings.X`).
2. **Enumerate each handle once:**
   - a code symbol: `code-intel sites <symbol> --tests` (calls, imports, references, strings, unindexed files);
   - a string key, env var or name in a language the graph does not index: `code-intel sites --name <key> --tests`.
3. **Decide every hit** as one action: delete the branch / replace the call (new name or signature) / update the
   import / update the test / update config or docs / leave (with the reason). For a flag, read each guarded
   `if` / `else`: the branch that no longer runs is deleted, and the other keeps its body.
4. **Repeat on what becomes dead** (the fixed point). For each function, class or constant used only by deleted
   code: `code-intel sites <it> --tests`. If nothing else uses it, it goes too. Stop when a round adds nothing.
5. **Answer** as a checklist grouped by file: `path:line` (`path:Qualified.name` for functions), the action, and
   the evidence (the `sites` class). Then the dead code removed in step 4, and the tests that cover the change
   (`code-intel impact <symbol>`, "Tests that reach it").

## Graph gap or real absence
- Dynamic reads (`getattr(settings, name)`, `os.environ[f"..."]`, templates, YAML): the string-literal and
  unindexed sections of `sites`. A key built by concatenation needs a Grep of its parts.
- A migrated API's new name already exists: run `sites` on it too, so you do not double-migrate.
- No graph node for the handle: `--name` mode still lists every hit.

## Before you answer (gate)
- [ ] `sites` ran on every handle (symbol, aliases, keys, wrappers).
- [ ] Every hit has an action or a stated reason to leave it.
- [ ] The dead-code round ran until it added nothing.
- [ ] Tests, config and docs sites are listed, not just code.
