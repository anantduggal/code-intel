# 0166. Dead is said only where no use can be hidden

**Status:** Accepted. Extends [0072](0072-dead-code-tiers.md) and [0073](0073-dead-code-library-api.md).

## Context

A symbol was dead when no use of it was seen. That is not the same as unused. In seven open Python projects 38 symbols
were called dead, 35 of them with confidence 1.0. Two readers went through each in the source and agreed: 8 are dead,
23 are in use, and 7 can be reached by code outside. In an eighth, pytest, it was 884 symbols.

The uses that were not seen have few causes: a decorator of a library takes the function (`@nox.session`), Python
itself calls a method on an object that it was given (`socket.SocketIO(tunnel)`), a tool loads a file by its path
(Sphinx's `docs/conf.py`), and a library that also has a command was taken for an application.

## Decision

One rule, for every language: a symbol is **dead** when nothing uses it and there can be no use that the repository
does not show. When there can be one, it is **suspected**, and `dead_reason` says which.

1. **What a library offers is alive** ([0073](0073-dead-code-library-api.md)). A project with a command is a library
   too when a package of it says which names it is imported for: `__all__`, or `from .app import Flask as Flask`. The
   public methods of a class that the library exports are part of it, inherited ones too, wherever the class stands. A
   folder in a package needs no `__init__.py`.
2. **What others can use is said by each language itself**, in `metadata["dead_code_root"]`
   ([0060](0060-plugin-dead-code-roots.md)), and is alive: Rust does so for the public API of a crate; the exported
   names of a Go package and what an entry of an npm package exports are to follow.
3. **For Python the uses are read** from the code that would hide them (`pipeline/unseen_uses.py`): the decorator, the
   call that an object of the class is handed to, the place of the file. The argument is followed to the class that it
   holds, and a call that leads into the repository hides nothing. Whether `socket` calls `_decref_socketios` stands in
   Python's own source, which is read for it.
   - A decorator hides no use only when it is known to do no more than wrap. Of Python's own those are listed by the Library
     Reference: the source of `operator.call` or `functools.partial` does not say by its form that they hand a def on.
   - One of the repository does so in one plain form: its body is a `return` of the def, or of an inner def that is bare or
     has `@functools.wraps(f)`, or it is a factory of such a one. It counts only where the file names it from the module that defines it.
     What another one does with the def, or a name that a third file passes on, is not followed: there are too many ways.
   - Who has a class has its members, inherited ones too, and who has a member may have come by its class.
4. **What only such a symbol uses** is suspected as well, and its reason names that symbol.
5. An import that nothing reads, marked `# noqa: F401`, is a use: others take the name from there. One without the mark
   is none, but the evidence names it, since the file no longer loads without the symbol.

## Alternatives

- **Every public name of an installed project can be reached.** True, and useless: 9 of 26 names in this repository
  that two readers had labelled dead are public. Whether a project offers its names is said by the project.
- **A list of known tools and decorators** (nox, Sphinx, asv). Each new tool would be called dead until someone adds
  it.
- **A file that nothing imports is loaded by its path.** It would hide the dead module of an application. So only a
  file apart from the code counts: neither its folder nor one above it is a package or is imported from, while others
  are.
- **Every name that stands in a string is used.** `row.get("total")` says nothing of a function `total`. A name that an
  object's own method is given is a link in the graph, and dead code follows it as any other.
- **Exported, but used by nothing here: suspected.** Tried for Go on 14 projects. It would suspect 764 names, among
  them public constructors of btree and the plug-in interface of caddy, and nothing in Go tells a library from a
  program.

## Consequences

- A symbol that was "dead" may be "suspected" now, which `code-intel dead` counts, and lists with `--possibly`.
- Dead code looks into the source of files that hold a candidate: a build of pytest takes 6.6 s of CPU instead of 6.0,
  one of rich as long as before (lab).
- A decorator, or a class, of a library that is not Python's own cannot be read yet. What it takes is suspected.
- So is an unused def under any other wrapper of the repository: one with a line of its own beside the inner def (a memo's
  `cache = {}`, a name for the log), a class, a context manager, one that works with and without arguments, or one that is
  imported through a package's `__init__`.

## Evidence

Lab, 23 December 2026, one build each.

- The seven projects (requests, httpx, jinja, flask, click, urllib3, rich) go from 38 dead symbols to 8, exactly those
  that both readers call dead; httpx from 27 suspected to 1. pytest goes from 884 dead to 37.
- All 34 hand-labelled dead symbols of click, rich and this repository (`eval/labels`) are still dead, and none that is
  labelled alive is.
- `eval/planted_dead.py` finds 21 of the 22 symbols that it plants, as before: 18 as dead, and 3 in a loose script as
  suspected.
- `code_intel/tests/test_dead_code_unseen_uses.py` holds each hidden use beside a case that looks like it and is dead.
