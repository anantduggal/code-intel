# 0165. A type checker says which definition a name leads to

**Status:** Accepted. Off by default: `CODE_INTEL_CHECKER=1` asks the checkers while they are measured.

## Context

The call tracers find the definition behind a name by rules written by hand: imports, the type a parameter declares, what a
constructor returns. Each rule that is missing is a missing link, and there is always one more. Every language has a program
that knows the answer, because it has to: its type checker.

## Decision

**The checker says one thing: this name, at this place, leads to that definition.** Whether the place is a call, a read or a
value handed over, who the caller is, and which symbol a definition is, the tracer knows from the syntax tree, as before. So a
language hands over places and not links (`pipeline/checker.py`):

| The checker says | The tracer makes |
|---|---|
| one definition | a certain link |
| several, or one beside something outside the repository | a possible link (0.6) to each |
| a definition outside | no link, and no guess |
| nothing, or a definition the graph has no symbol for | what its own rules say |

**Never the project's own program or settings.** The checker is the one installed with code-intel, in a pinned version. It gets
the files, the folders to import from and settings of ours. A project's settings can name an interpreter or a plug-in, which the
checker would start: that is code of the project, and a build runs none.

**An update equals a full build.** A change in one file can move what a name in another file leads to, although nothing in that
file changed. So the graph keeps two digests for each file: of what it declares, inferred types included, and of where its names
lead. When the first is as it was, no other file can see the change. Else every file that imports it, at any depth, is asked too.

**A stored graph knows which checkers it asked.** Another one, or another version, builds everything once. If a checker gives no
answer in an update, no file keeps a link that only the checker had given.

**Without the program the graph is what it was.**

**Python asks [pyrefly](https://pyrefly.org)** (MIT). It installs from PyPI without Node, needs no network, and reads a project in
one run. Two of its reports are read: the SCIP index, where each name leads, and the call report, what each call can run. Both are
needed: of a value that can be of two classes the index names only the first. `skip-interpreter-query` keeps it from starting Python.

## Alternatives

- **More rules of our own.** Each covers one more way to write a program, and none knows what it misses.
- **A language server, asked name by name.** Each question is a request and an answer; a build has hundreds of thousands.
- **Definitions without places.** Two calls on one line, one of them outside the repository, could not be told apart.
- **The project's own checker.** Another version says other things, and its settings can start programs of the project.

## Evidence

A trial before this change: 11,856 calls inside nine open Python projects (FastAPI, Flask, Click, Jinja, HTTPX, Requests, Rich,
pytest, urllib3), judged by pyright. Our rules linked 92.6 % of them to the right definition, pyrefly's index 96.6 %, one of the two
98.5 %. Of the places that only pyrefly named, a blind reading of 37 found none wrong; with that many read, about one in twelve could
still be. LangChain, 2,693 files: the index took 7.2 and 7.5 s and 0.8 GB; the files asked in groups of 64 gave the same answer at all
59,449 places. A project whose settings and `bin/python` leave a trace when they run left none
(`test_nothing_of_the_project_is_run_or_read_as_settings`).

## Consequences

- A build with the checker on asks it once, an update for the edited files and those that can see the change.
- The call report writes the checker's own library types to disk on each run: about a second of work, whatever the size of the
  project. So it stays off until an update no longer pays for that.
- The reports have no promised form. The version is pinned, and the tests hold each part of the form that is read.
- The other languages follow in the same form, each with its own checker.
