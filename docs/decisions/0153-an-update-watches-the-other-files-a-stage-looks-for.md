# 0153. An update watches the other files a stage looks for

**Status:** Accepted (`pipeline/repo_files.py`, `pipeline/fingerprint.py`, `code_intel/freshness/refresh.py`). Completes
[0154](0154-an-update-compares-files-with-what-the-build-read.md).

## Context

Some files decide a graph without being source code: a script in `pyproject.toml` is an entry point, `AGENTS.md` names a
community, a `Dockerfile` starts a script, and `tsconfig.json`, `package.json`, `go.mod` and `Cargo.toml` decide what an
import means. An update looked only at source files. When one of these changed alone, it kept the old result.

## Decision

- **A stage asks for such a file through `pipeline/repo_files.py`**, which notes the *name* it looked for, found or not. The
  manifest keeps the names (`looked_for`) and, in `read_files`, the state of each file that has one.
- **An update compares every file of a noted name**, in any folder, so a new `setup.py` is seen too. Files git does not track
  count, ignored or not, since a stage reads them from disk. Joining or leaving git is a change too, with the same bytes: a
  `Cargo.toml` names a crate only while git holds it. Git lists an ignored folder as one entry, so `node_modules`
  costs nothing. What was looked for in vain in a folder without tracked files is recorded as missing: `extends` of
  `.svelte-kit/tsconfig.json`, which a tool writes later.
- **A file that a link or a `..` takes out of the repository is as good as absent**, for a project file as for source code:
  the module does not open it, and the build names it. An update sees such a link come and go. What the file behind it holds
  decides nothing, so no trace of it is kept, not even a digest.
- **A file that git ignores is not read, except project settings**: a generated `tsconfig.json` or a `pyproject.toml` that
  is not committed gives import paths, package names and the names of entry points, and nothing else of its text is kept.
  Source code is read only when git holds it, and an ignored `AGENTS.md` is not read, because its words are shown.
  One case is open: with `core.bare` set, git names the files of the top folder to a build of a folder below, and an
  ignored file of the same name there is opened.
- **Where links lead is found out once per build**: for all files git holds with one question, for another file when a
  stage comes to it.
- **What it does depends on who asked.** A name asked for only by stages that run over the whole graph (routes, communities,
  processes, dead code) runs those again. A name asked for to find where TypeScript imports lead (`tsconfig.json`,
  `package.json`) has all of them looked up again: the graph keeps where each led, and a file of which one leads elsewhere now
  is treated as changed. Of the settings of Python projects (`pyproject.toml`, `setup.py`) the graph takes three answers: the import
  names that they declare, the folders that they install from, and what pytest takes for a test. They are kept, and an edit that gives
  the same ones moves nothing.
  What the phases of a language ask for that an update does whole (`go.mod`, `Cargo.toml`, a C header) is noted for
  that language, and a change of it does all files of the language again. Any other name that decides links leads to a full
  build, because an update resolves only the changed files.
- **No list of names is kept by hand.** `test_repo_files.py` watches what a build of a repository in six languages asks the
  file system for, and fails when a stage reads a file that is not source code without that module, or lists folders
  unannounced. It sees what its sample repository makes a full build read, no more.

## Alternatives

- **Store each path looked for.** Packaging files are looked for in every folder with Python files, so the manifest would hold
  three entries per folder, nearly all of them for files that do not exist.
- **Run the whole-graph stages in every update.** It costs seconds on a large repository for a commit that changes a README,
  and does not repair links.

## Evidence

`test_update_sees_every_change.py`: seven of its cases change one such file and compare the update with a full build on every
stored column; all seven failed before. For the project files the test first checks that the change does move a link.
`test_update_sees_files_outside_git.py` does the same with files that git does not hold and with links that lead out of the
repository.
`test_update_sees_a_file_that_changes_during_a_build.py` changes a file while a build runs.

## Consequences

- A commit that touches a packaging file is a full build where it was an update, which could be wrong. In the last 1,000
  commits of click that is 50, of Django 10, of CPython 1. Most of them do not change what decides links (a version, a
  dependency), so comparing that instead of the file is the next step if it matters.
